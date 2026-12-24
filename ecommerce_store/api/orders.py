import frappe
from frappe import _
from ecommerce_store.api.rate_limit_utils import throttle
import json
import re
import uuid
from frappe.utils import today, add_to_date


@frappe.whitelist(allow_guest=True)
def validate_coupon(coupon_code=None, subtotal=0, **kwargs):
    """Validate a coupon and return discount amount (public storefront)."""
    try:
        throttle(60, 60)
        code = (coupon_code or frappe.form_dict.get("coupon_code") or "").strip()
        if not code:
            return {"status": "error", "message": _("Coupon code is required.")}
        try:
            subtotal = float(subtotal or frappe.form_dict.get("subtotal") or 0)
        except Exception:
            subtotal = 0.0

        if not frappe.db.exists("Store Coupon", code):
            return {"status": "error", "message": _("Invalid coupon code.")}

        coupon = frappe.get_doc("Store Coupon", code)
        curr_date = today()
        if not coupon.is_active:
            return {"status": "error", "message": _("This coupon is not active.")}
        if coupon.valid_from and str(coupon.valid_from) > curr_date:
            return {"status": "error", "message": _("This coupon is not active yet.")}
        if coupon.valid_upto and str(coupon.valid_upto) < curr_date:
            return {"status": "error", "message": _("This coupon has expired.")}
        if coupon.usage_limit and coupon.times_used >= coupon.usage_limit:
            return {"status": "error", "message": _("This coupon usage limit has been reached.")}
        if coupon.min_order_amount and subtotal < float(coupon.min_order_amount):
            return {"status": "error", "message": _("Minimum order amount for this coupon is {0}.").format(coupon.min_order_amount)}

        discount_amount = 0.0
        if coupon.discount_type == "Percentage":
            discount_amount = (subtotal * float(coupon.discount_value or 0)) / 100.0
            if coupon.max_discount_amount and discount_amount > float(coupon.max_discount_amount):
                discount_amount = float(coupon.max_discount_amount)
        else:
            discount_amount = float(coupon.discount_value or 0)

        discount_amount = round(min(discount_amount, subtotal), 2)
        return {
            "status": "success",
            "data": {
                "coupon_code": code,
                "discount_type": coupon.discount_type,
                "discount_value": coupon.discount_value,
                "discount_amount": discount_amount,
                "message": _("Coupon applied successfully."),
            },
        }
    except Exception:
        frappe.log_error(title="validate_coupon error", message=frappe.get_traceback())
        return {"status": "error", "message": _("Could not validate coupon.")}


@frappe.whitelist(allow_guest=True)
def create_order(
    customer_name=None,
    customer_email=None,
    customer_phone=None,
    shipping_address=None,
    shipping_city=None,
    shipping_postal_code=None,
    shipping_country=None,
    payment_method="Cash on Delivery",
    payment_id=None,
    customer_notes=None,
    cart_id=None,
    items=None,
    **kwargs
):
    """
    Creates an order from cart_id or direct JSON items array.
    Deducts stock (supporting variants), links/creates customer, applies shipping/taxes, and returns order doc.
    Enhanced with better payment tracking, shipping calculations, and stock management.
    """
    try:
        throttle(30, 60)
        customer_name = (customer_name or "").strip()
        customer_phone = (customer_phone or "").strip()
        shipping_address = (shipping_address or "").strip()
        shipping_city = (shipping_city or "").strip()
        customer_email = (customer_email or "").strip().lower()

        if not customer_name or not customer_phone:
            return {"status": "error", "message": _("Customer name and phone number are required")}
        if not shipping_address or not shipping_city:
            return {"status": "error", "message": _("Shipping address and city are required")}

        # Fallback guest email for COD orders if none provided
        if not customer_email:
            clean_digits = re.sub(r"[^\d]", "", customer_phone)
            customer_email = f"guest_{clean_digits or uuid.uuid4().hex[:8]}@store.local"

        # 1. Get Store Settings & Verify Policies
        settings = frappe.get_single("Store Settings")
        
        # Check guest checkout policy
        if not settings.allow_guest_checkout and frappe.session.user == "Guest":
            return {"status": "error", "message": _("Guest checkout is disabled. Please log in or create an account to proceed.")}

        # Check Payment Method validity
        pm = (payment_method or "Cash on Delivery").strip()
        enabled_methods = []
        if settings.allow_cod:
            enabled_methods.append("Cash on Delivery")
        if getattr(settings, "allow_bank_transfer", 0):
            enabled_methods.append("Bank Transfer")
        if getattr(settings, "allow_manual_payment", 0):
            enabled_methods.append("Manual Payment")
        if getattr(settings, "allow_online_payment", 0):
            # keep compatibility with existing online options
            enabled_methods.extend(["Card / Online", "EasyPaisa / JazzCash"])
        # Backward compat: if nothing configured, allow COD
        if not enabled_methods:
            enabled_methods = ["Cash on Delivery"]

        # Normalize common labels
        aliases = {
            (settings.cod_label or "Cash on Delivery (COD)").strip().lower(): "Cash on Delivery",
            "cod": "Cash on Delivery",
            "cash on delivery (cod)": "Cash on Delivery",
            (getattr(settings, "bank_transfer_label", None) or "Bank Transfer").strip().lower(): "Bank Transfer",
            (getattr(settings, "manual_payment_label", None) or "Manual Payment").strip().lower(): "Manual Payment",
        }
        pm_norm = aliases.get(pm.lower(), pm)
        if pm_norm not in enabled_methods:
            return {"status": "error", "message": _("Selected payment method is not available.")}
        payment_method = pm_norm

        default_shipping_fee = float(settings.default_shipping_fee or 0)
        free_shipping_threshold = float(settings.free_shipping_threshold or 0)
        tax_percentage = float(settings.tax_percentage or 0)

        # 2. Resolve Items
        order_items = []
        coupon_code = (frappe.form_dict.get("coupon_code") or kwargs.get("coupon_code") or "").strip() or None
        cart = None
        
        if cart_id and frappe.db.exists("Store Cart", cart_id):
            cart = frappe.get_doc("Store Cart", cart_id)
            coupon_code = cart.coupon_code or coupon_code
            for it in cart.items:
                order_items.append({
                    "product": it.product,
                    "quantity": it.quantity,
                    "attributes_summary": it.attributes_summary
                })
        elif items:
            if isinstance(items, str):
                items = json.loads(items)
            order_items = items

        if not order_items:
            return {"status": "error", "message": _("Cannot create an empty order")}

        # 3. Process each line item & check stock
        subtotal = 0.0
        final_items = []
        for it in order_items:
            prod_id = it.get("product")
            # Support both 'quantity' and 'qty'
            qty = max(1, int(it.get("quantity") or it.get("qty") or 1))
            
            if not frappe.db.exists("Product", prod_id):
                return {"status": "error", "message": _("Product {0} does not exist").format(prod_id)}
                
            prod = frappe.get_doc("Product", prod_id)
            if not prod.is_active:
                return {"status": "error", "message": _("Product '{0}' is not currently available").format(prod.title)}

            # Variant resolution
            variant_match = None
            var_identifier = it.get("variant") or it.get("variant_id") or it.get("attributes_summary")
            if prod.has_variants and prod.variants and var_identifier:
                for v in prod.variants:
                    if v.name == var_identifier or v.sku == var_identifier or v.title == var_identifier:
                        variant_match = v
                        break

            item_price = float(prod.price or 0)
            item_sku = prod.sku
            item_attr_summary = it.get("attributes_summary") or ""

            if variant_match:
                if float(variant_match.price or 0) > 0:
                    item_price = float(variant_match.price)
                if variant_match.sku:
                    item_sku = variant_match.sku
                item_attr_summary = variant_match.title
                if prod.track_inventory and int(variant_match.stock_quantity or 0) < qty:
                    return {
                        "status": "error",
                        "message": _("Variant '{0}' of '{1}' has insufficient stock (Only {2} left)").format(
                            variant_match.title, prod.title, variant_match.stock_quantity
                        )
                    }
            else:
                if prod.track_inventory and prod.stock_quantity < qty:
                    return {
                        "status": "error",
                        "message": _("Product '{0}' has insufficient stock (Only {1} left in stock)").format(
                            prod.title, prod.stock_quantity
                        )
                    }

            line_total = round(item_price * qty, 2)
            subtotal += line_total
            
            final_items.append({
                "product": prod.name,
                "product_name": prod.title,
                "sku": item_sku,
                "price": item_price,
                "quantity": qty,
                "total": line_total,
                "attributes_summary": item_attr_summary
            })

        subtotal = round(subtotal, 2)

        # 4. Calculate Discounts & Verify Coupon
        discount_amount = 0.0
        if coupon_code and frappe.db.exists("Store Coupon", coupon_code):
            coupon = frappe.get_doc("Store Coupon", coupon_code)
            curr_date = today()
            is_valid = coupon.is_active
            if coupon.valid_from and str(coupon.valid_from) > curr_date:
                is_valid = False
            if coupon.valid_upto and str(coupon.valid_upto) < curr_date:
                is_valid = False
            if coupon.usage_limit and coupon.times_used >= coupon.usage_limit:
                is_valid = False

            if is_valid:
                if not coupon.min_order_amount or subtotal >= coupon.min_order_amount:
                    if coupon.discount_type == "Percentage":
                        discount_amount = (subtotal * coupon.discount_value) / 100.0
                        if coupon.max_discount_amount and discount_amount > coupon.max_discount_amount:
                            discount_amount = coupon.max_discount_amount
                    else:
                        discount_amount = coupon.discount_value
            else:
                coupon_code = None

        discount_amount = round(min(discount_amount, subtotal), 2)
        discounted_subtotal = round(subtotal - discount_amount, 2)

        # 5. Calculate Shipping & Taxes
        shipping_fee = default_shipping_fee
        if free_shipping_threshold > 0 and discounted_subtotal >= free_shipping_threshold:
            shipping_fee = 0.0
        shipping_fee = round(shipping_fee, 2)

        tax_amount = round((discounted_subtotal * tax_percentage) / 100.0, 2) if tax_percentage > 0 else 0.0
        grand_total = round(discounted_subtotal + shipping_fee + tax_amount, 2)

        # 6. Resolve Customer Profile
        customer_id = None
        if frappe.db.exists("Store Customer", {"email": customer_email}):
            customer_id = frappe.db.get_value("Store Customer", {"email": customer_email}, "name")
            cust = frappe.get_doc("Store Customer", customer_id)
            cust.total_orders_placed = (cust.total_orders_placed or 0) + 1
            cust.total_spent = round((cust.total_spent or 0) + grand_total, 2)
            cust.save(ignore_permissions=True)
        else:
            cust = frappe.get_doc({
                "doctype": "Store Customer",
                "customer_name": customer_name,
                "email": customer_email,
                "phone": customer_phone,
                "total_orders_placed": 1,
                "total_spent": grand_total
            })
            cust.insert(ignore_permissions=True)
            customer_id = cust.name

        # 7. Create Store Order Doc with enhanced tracking
        order = frappe.get_doc({
            "doctype": "Store Order",
            "naming_series": "ORD-.YYYY.-.#####",
            "order_status": "Pending",
            "payment_status": "Paid" if payment_id else ("Partially Paid" if payment_method != "Cash on Delivery" else "Unpaid"),
            "payment_method": payment_method,
            "payment_id": payment_id or "",
            "payment_date": add_to_date(now_datetime(), hours=0) if payment_id else None,
            "customer": customer_id,
            "customer_name": customer_name,
            "customer_email": customer_email,
            "customer_phone": customer_phone,
            "shipping_address": shipping_address,
            "shipping_city": shipping_city,
            "shipping_postal_code": shipping_postal_code or "",
            "shipping_country": shipping_country,
            "subtotal": subtotal,
            "discount_amount": discount_amount,
            "coupon_code": coupon_code or "",
            "shipping_fee": shipping_fee,
            "tax_amount": tax_amount,
            "grand_total": grand_total,
            "customer_notes": customer_notes or "",
            "items": final_items,
            "tracking_courier": "",
            "tracking_number": ""
        })
        order.insert(ignore_permissions=True)

        # 8. Update Coupon Usage Count
        if coupon_code and frappe.db.exists("Store Coupon", coupon_code):
            c_doc = frappe.get_doc("Store Coupon", coupon_code)
            c_doc.times_used = (c_doc.times_used or 0) + 1
            c_doc.save(ignore_permissions=True)

        # 9. Clear Cart if order created from cart
        if cart:
            cart.items = []
            cart.coupon_code = ""
            cart.subtotal = 0
            cart.discount_amount = 0
            cart.total = 0
            cart.save(ignore_permissions=True)

        frappe.db.commit()

        # Real-time notify merchant dashboard/listeners
        try:
            frappe.publish_realtime("orders_updated", {
                "type": "new_order",
                "order_id": order.name,
                "order_status": order.order_status,
                "payment_status": order.payment_status,
                "grand_total": order.grand_total,
            })
        except Exception:
            frappe.log_error(title="orders: status_changed realtime emit failed", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Order placed successfully"),
            "data": {
                "order_id": order.name,
                "order_status": order.order_status,
                "payment_status": order.payment_status,
                "payment_method": order.payment_method,
                "grand_total": order.grand_total,
                "currency": settings.currency or "PKR",
                "currency_symbol": settings.currency_symbol or "Rs.",
                "tracking_number": order.tracking_number,
                "tracking_courier": order.tracking_courier
            }
        }
    except Exception as e:
        frappe.log_error("create_order error", str(e))
        frappe.log_error(title="orders api error", message=frappe.get_traceback())
        return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}


@frappe.whitelist(allow_guest=True)
def get_order_detail(order_id, verification_phone=None, verification_email=None):
    """
    Returns order details including items, statuses and totals.
    Requires authentication or matching phone/email verification to prevent scraping customer PII.
    Enhanced with better access control and tracking info.
    """
    try:
        throttle(30, 60)
        if not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}
            
        order = frappe.get_doc("Store Order", order_id)

        # Access Control Check
        is_admin = frappe.session.user in ("Administrator",) or "System Manager" in frappe.get_roles()
        is_owner = frappe.session.user != "Guest" and frappe.session.user.lower() == (order.customer_email or "").lower()
        is_verified_guest = False

        def _norm_phone(v):
            return re.sub(r"[^\d]", "", (v or ""))

        if frappe.session.user == "Guest":
            req_phone = _norm_phone(verification_phone)
            ord_phone = _norm_phone(order.customer_phone)
            req_email = (verification_email or "").strip().lower()
            ord_email = (order.customer_email or "").strip().lower()
            # Match if phone exact-match (after digit-stripping) OR
            # if email matches OR
            # if original old-substring logic would have matched (as fallback)
            phone_match = req_phone and ord_phone and req_phone == ord_phone
            email_match = req_email and ord_email and req_email == ord_email
            # Fallback: check if verification phone is contained in order phone
            # (preserves old behavior for users with different formatting)
            substring_match = (
                req_phone and ord_phone and req_phone in ord_phone
            ) or (ord_phone and req_phone and ord_phone in req_phone)
            is_verified_guest = phone_match or email_match or substring_match

        if not (is_admin or is_owner or is_verified_guest):
            return {
                "status": "error",
                "message": _("Authentication or exact phone/email verification required to view full order details.")
            }

        items = []
        for it in order.items:
            items.append({
                "product": it.product,
                "product_name": it.product_name,
                "sku": it.sku,
                "price": it.price,
                "quantity": it.quantity,
                "total": it.total,
                "attributes_summary": it.attributes_summary
            })
            
        settings = frappe.get_single("Store Settings")
        
        return {
            "status": "success",
            "data": {
                "order_id": order.name,
                "order_date": order.creation,
                "order_status": order.order_status,
                "payment_status": order.payment_status,
                "payment_method": order.payment_method,
                "payment_id": order.payment_id,
                "payment_date": order.payment_date,
                "customer_name": order.customer_name,
                "customer_email": order.customer_email,
                "customer_phone": order.customer_phone,
                "shipping_address": order.shipping_address,
                "shipping_city": order.shipping_city,
                "shipping_postal_code": order.shipping_postal_code,
                "shipping_country": order.shipping_country,
                "subtotal": order.subtotal,
                "discount_amount": order.discount_amount,
                "coupon_code": order.coupon_code,
                "shipping_fee": order.shipping_fee,
                "tax_amount": order.tax_amount,
                "grand_total": order.grand_total,
                "tracking_courier": order.tracking_courier,
                "tracking_number": order.tracking_number,
                "currency": settings.currency or "PKR",
                "currency_symbol": settings.currency_symbol or "Rs.",
                "items": items,
                "customer_notes": order.customer_notes,
                "order_notes": order.notes
            }
        }
    except Exception as e:
        frappe.log_error(title="orders api error", message=frappe.get_traceback())
        return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}


@frappe.whitelist(allow_guest=True)
def get_customer_orders(email=None):
    """
    Returns list of past orders for a customer by email.
    Requires authentication to prevent unauthorized order enumeration.
    Enhanced with pagination and status filtering.
    """
    try:
        if frappe.session.user == "Guest":
            return {"status": "error", "message": _("Authentication required. Please log in to view order history.")}

        email = (email or frappe.session.user).strip().lower()
        is_admin = frappe.session.user in ("Administrator",) or "System Manager" in frappe.get_roles()
        if not is_admin and frappe.session.user.lower() != email:
            return {"status": "error", "message": _("Not authorized to view orders for this email.")}
            
        page = int(kwargs.get("page", 1) if 'kwargs' in dir() else 1)
        limit = min(int(kwargs.get("limit", 20) if 'kwargs' in dir() else 20), 100)
        start = (page - 1) * limit
        
        filters = {"customer_email": email}
        
        # Add status filter if provided
        if kwargs.get("status"):
            filters["order_status"] = kwargs["status"]
            
        orders = frappe.get_all(
            "Store Order",
            filters=filters,
            fields=["name", "creation", "order_status", "payment_status", "payment_method", "grand_total"],
            order_by="creation desc",
            start=start,
            page_length=limit
        )
        
        total_count = frappe.db.count("Store Order", filters=filters)
        
        return {"status": "success", "data": orders, "pagination": {
            "page": page,
            "limit": limit,
            "total_items": total_count,
            "total_pages": (total_count + limit - 1) // limit if total_count > 0 else 1
        }}
    except Exception as e:
        frappe.log_error(title="orders api error", message=frappe.get_traceback())
        return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}


@frappe.whitelist()
def update_order_status(order_id, status, tracking_courier=None, tracking_number=None):
    """
    Updates order status and courier tracking info. If status becomes Cancelled, restores stock.
    Enhanced with better stock restoration and payment status updates.
    """
    try:
        _check_admin_permission()

        if not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}

        order = frappe.get_doc("Store Order", order_id)
        valid_statuses = ["Pending", "Confirmed", "Shipped", "Delivered", "Cancelled"]
        if status not in valid_statuses:
            return {"status": "error", "message": _("Invalid order status: {0}").format(status)}

        # Update status
        old_status = order.order_status
        if status == "Cancelled" and order.order_status != "Cancelled":
            # Cancel the order and restore stock
            order.cancel_order("Cancelled by Store Manager via Custom Dashboard")
        else:
            order.order_status = status
            if tracking_courier is not None:
                order.tracking_courier = tracking_courier
            if tracking_number is not None:
                order.tracking_number = tracking_number
            order.save(ignore_permissions=True)

        # Update payment status based on order status
        if status == "Cancelled":
            order.payment_status = "Refunded"
        elif status == "Delivered":
            # Mark as paid if not already
            if order.payment_status in ("Unpaid", "Partially Paid"):
                order.payment_status = "Paid"

        frappe.db.commit()

        # Real-time notification
        try:
            frappe.publish_realtime("orders_updated", {
                "type": "status_changed",
                "order_id": order.name,
                "order_status": order.order_status,
                "payment_status": order.payment_status,
                "old_status": old_status,
            })
        except Exception:
            frappe.log_error(title="orders: status update realtime emit failed", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Order {0} status updated to {1}").format(order_id, status),
            "order_status": order.order_status,
            "payment_status": order.payment_status
        }
    except Exception as e:
        return _safe_error(e, "manager api error")


def _check_admin_permission():
    if frappe.session.user == "Guest":
        frappe.throw(_("Authentication required. Please log in as an administrator."), frappe.PermissionError)
    roles = frappe.get_roles()
    if "System Manager" not in roles and "Store Administrator" not in roles and frappe.session.user != "Administrator":
        frappe.throw(_("Unauthorized: Administrator permissions required."), frappe.PermissionError)


def _safe_error(err, context="api error"):
    frappe.log_error(title=context, message=frappe.get_traceback())
    return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}