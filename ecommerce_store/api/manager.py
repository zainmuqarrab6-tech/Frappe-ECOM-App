import frappe
from frappe import _
from ecommerce_store.api.rate_limit_utils import throttle
from frappe.sessions import get_csrf_token as frappe_get_csrf_token, get_expiry_in_seconds
from frappe.utils.password import update_password

GENERIC_ERROR = _("An unexpected error occurred. Please try again.")


def _check_admin_permission():
    """
    Security gatekeeper: Ensures caller is authenticated as Administrator or System Manager.
    """
    if frappe.session.user == "Guest":
        frappe.throw(_("Authentication required. Please log in as an administrator."), frappe.PermissionError)
    roles = frappe.get_roles()
    if "System Manager" not in roles and "Store Administrator" not in roles and frappe.session.user != "Administrator":
        frappe.throw(_("Unauthorized: Administrator permissions required."), frappe.PermissionError)


def _safe_error(err, context="api error"):
    frappe.log_error(title=context, message=frappe.get_traceback())
    return {"status": "error", "message": GENERIC_ERROR}

def _log_activity(action, reference_doctype=None, reference_name=None, details=None):
    try:
        frappe.get_doc({
            "doctype": "Store Activity Log",
            "action": action,
            "reference_doctype": reference_doctype,
            "reference_name": reference_name,
            "details": details,
            "user": frappe.session.user,
        }).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(title="manager: log_activity failed", message=frappe.get_traceback())



def _is_allowed_frontend_url(url):
    """Allow only configured or local development frontend origins."""
    if not url or not isinstance(url, str):
        return False
    url = url.strip().rstrip("/")
    allowed = {
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
    }
    configured = frappe.conf.get("allowed_frontend_origins") or frappe.conf.get("frontend_url")
    if isinstance(configured, str):
        allowed.add(configured.strip().rstrip("/"))
    elif isinstance(configured, (list, tuple, set)):
        allowed.update([str(v).strip().rstrip("/") for v in configured if v])
    return url in allowed


def _ensure_admin_verification_table():
    frappe.db.commit()
    frappe.db.sql("""
        CREATE TABLE IF NOT EXISTS `tabAdmin Verification` (
            `email` VARCHAR(140) PRIMARY KEY,
            `token` VARCHAR(255) NOT NULL,
            `full_name` VARCHAR(140),
            `created_at` DATETIME,
            `expires_at` DATETIME,
            `verified` INT(1) DEFAULT 0
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """)
    # Backward-compatible migration for existing installations.
    try:
        cols = [r.get("Field") for r in frappe.db.sql("SHOW COLUMNS FROM `tabAdmin Verification`", as_dict=True)]
        if "expires_at" not in cols:
            frappe.db.sql("ALTER TABLE `tabAdmin Verification` ADD COLUMN `expires_at` DATETIME NULL")
    except Exception:
        frappe.log_error(title="admin verification schema migration", message=frappe.get_traceback())

@frappe.whitelist(allow_guest=True)
def admin_login(usr, pwd):
    """
    Authenticates store manager with username/email and password.
    Returns session details and confirms Administrator / System Manager role.
    """
    try:
        throttle(20, 60)
        login_manager = frappe.auth.LoginManager()
        login_manager.authenticate(user=usr, pwd=pwd)
        login_manager.post_login()

        # Clear any stale cookie deletions queued when an expired/cross-site
        # `sid` cookie arrived with this login request.
        if getattr(frappe.local, "cookie_manager", None):
            frappe.local.cookie_manager.to_delete.clear()
        if isinstance(getattr(frappe.local, "response", None), dict):
            frappe.local.response.pop("session_expired", None)

        # The SPA runs behind the same-origin /api proxy, so it cannot read the
        # CSRF token from Desk HTML. Mirror it in a readable cookie; the client
        # sends it back in X-Frappe-CSRF-Token for unsafe requests.
        try:
            frappe.local.cookie_manager.set_cookie(
                "csrf_token",
                frappe_get_csrf_token(),
                max_age=get_expiry_in_seconds(),
                httponly=False,
                samesite="Lax",
            )
        except Exception:
            frappe.log_error(title="could not set csrf cookie", message=frappe.get_traceback())

        user = frappe.session.user
        roles = frappe.get_roles(user)
        is_manager = "System Manager" in roles or "Store Administrator" in roles or user == "Administrator"

        if not is_manager:
            return {
                "status": "error",
                "message": _("Access denied: This account does not have store manager privileges.")
            }

        # Session-only auth: the HttpOnly `sid` cookie is the credential.
        # No API key/secret is generated or returned to the browser.
        return {
            "status": "success",
            "message": _("Welcome back! Manager authenticated."),
            "data": {
                "user": user,
                "full_name": frappe.db.get_value("User", user, "full_name") or user,
                "role": "Store Administrator",
            }
        }
    except frappe.AuthenticationError:
        return {"status": "error", "message": _("Incorrect username or password.")}
    except Exception as e:
        # Show meaningful security/rate-limit messages instead of a generic error.
        security_exc = tuple(
            t for t in (
                getattr(frappe, "TooManyRequestsError", None),
                getattr(frappe, "RateLimitExceededError", None),
                getattr(frappe, "SecurityException", None),
            ) if isinstance(t, type)
        )
        if security_exc and isinstance(e, security_exc):
            frappe.log_error(title="manager api rate/security", message=frappe.get_traceback())
            return {"status": "error", "message": e.args[0] if e.args else _("Too many requests. Please try again later.")}
        return _safe_error(e, "manager api error")


@frappe.whitelist(allow_guest=True, methods=["GET"])
def get_csrf_token():
    """
    Give the SPA the CSRF token tied to the current site session.

    The token is already stored in the session; this endpoint only reads it.
    It is not an auth token and cannot be used without the session cookie.
    """
    token = frappe_get_csrf_token()
    if getattr(frappe.local, "cookie_manager", None):
        frappe.local.cookie_manager.set_cookie(
            "csrf_token",
            token,
            max_age=get_expiry_in_seconds(),
            httponly=False,
            samesite="Lax",
        )
    return {"status": "success", "csrf_token": token}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def logout():
    """
    Revoke the caller's own session server-side, then clear cookies.

    Only the current session is deleted. Revoking every session of the user
    here meant a logout (or an automatic logout after a 401) in one browser
    killed the same account's sessions on every other device, which then hit
    401, logged out in turn, and kept knocking each other out.
    """
    try:
        frappe.local.login_manager.logout()
        frappe.db.commit()
        return {"status": "success", "message": _("Logged out successfully.")}
    except Exception:
        return _safe_error(None, "manager logout error")


@frappe.whitelist()
def setup_hostinger_email(pwd=None):
    """
    Configures Hostinger SMTP Email Account for store notifications.
    Restricted to administrators only.
    """
    try:
        _check_admin_permission()
        if not pwd:
            return {"status": "error", "message": _("SMTP password is required.")}

        store_name = frappe.db.get_single_value("Store Settings", "store_name") or "Store"
        store_email = frappe.db.get_single_value("Store Settings", "store_email") or ""
        account_name = f"{store_name} Mail"

        # Check if already exists
        if frappe.db.exists("Email Account", account_name):
            doc = frappe.get_doc("Email Account", account_name)
        elif store_email and frappe.db.exists("Email Account", {"email_id": store_email}):
            doc = frappe.get_doc("Email Account", {"email_id": store_email})
        else:
            doc = frappe.new_doc("Email Account")
            doc.email_account_name = account_name

        if store_email:
            doc.email_id = store_email
        doc.smtp_server = frappe.conf.get("smtp_server") or doc.smtp_server or ""
        doc.smtp_port = int(frappe.conf.get("smtp_port") or doc.smtp_port or 465)
        doc.use_ssl = 1 if frappe.conf.get("smtp_use_ssl", True) else 0
        doc.use_tls = 1 if frappe.conf.get("smtp_use_tls", False) else 0
        doc.enable_outgoing = 1
        doc.default_outgoing = 1
        doc.always_use_account_email_id_as_sender = 1
        doc.password = pwd
        doc.enable_incoming = 0
        doc.save(ignore_permissions=True)

        # Update Store Settings
        settings = frappe.get_doc("Store Settings")
        settings.store_name = settings.store_name or "Store"
        settings.store_email = settings.store_email or ""
        settings.save(ignore_permissions=True)

        frappe.db.commit()

        return {
            "status": "success",
            "message": _("SMTP Email Account configured successfully.")
        }
    except Exception:
        return _safe_error(None, "setup_hostinger_email error")

@frappe.whitelist()
def get_admin_stats():
    """
    Calculates key store metrics for the white-label Admin Dashboard.
    """
    try:
        _check_admin_permission()

        # Total Sales & Orders (excluding cancelled)
        total_sales = frappe.db.sql("""
            SELECT COALESCE(SUM(grand_total), 0) FROM `tabStore Order`
            WHERE order_status NOT IN ('Cancelled')
        """)[0][0] or 0.0

        total_orders = frappe.db.count("Store Order")
        pending_orders = frappe.db.count("Store Order", {"order_status": "Pending"})
        confirmed_orders = frappe.db.count("Store Order", {"order_status": "Confirmed"})
        shipped_orders = frappe.db.count("Store Order", {"order_status": "Shipped"})
        delivered_orders = frappe.db.count("Store Order", {"order_status": "Delivered"})

        # Products & Inventory
        total_products = frappe.db.count("Product")
        active_products = frappe.db.count("Product", {"is_active": 1})
        low_stock_products = frappe.db.count("Product", {
            "is_active": 1,
            "track_inventory": 1,
            "stock_quantity": ["<=", 5]
        })

        # Customers & Reviews
        total_customers = frappe.db.count("Store Customer")
        total_reviews = frappe.db.count("Product Review")
        pending_reviews = frappe.db.count("Product Review", {"status": "Pending"})

        # Recent Orders (Latest 6)
        recent_orders = frappe.get_all(
            "Store Order",
            fields=["name", "customer_name", "customer_phone", "grand_total", "order_status", "creation"],
            order_by="creation desc",
            limit=6
        )

        return {
            "status": "success",
            "data": {
                "total_sales": float(total_sales),
                "total_orders": int(total_orders),
                "pending_orders": int(pending_orders),
                "confirmed_orders": int(confirmed_orders),
                "shipped_orders": int(shipped_orders),
                "delivered_orders": int(delivered_orders),
                "total_products": int(total_products),
                "active_products": int(active_products),
                "low_stock_products": int(low_stock_products),
                "total_customers": int(total_customers),
                "total_reviews": int(total_reviews),
                "pending_reviews": int(pending_reviews),
                "recent_orders": recent_orders
            }
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def get_admin_order_detail(order_id):
    """Return one order with items for admin."""
    try:
        _check_admin_permission()
        if not order_id or not frappe.db.exists('Store Order', order_id):
            return {'status':'error','message':_('Order not found')}
        o = frappe.get_doc('Store Order', order_id)
        items = []
        for it in (o.items or []):
            items.append({
                'product': getattr(it,'product',None),
                'product_title': getattr(it,'product_title',None) or getattr(it,'item_name',None) or getattr(it,'product',None),
                'quantity': getattr(it,'quantity',0),
                'rate': getattr(it,'rate',0),
                'amount': getattr(it,'amount',0),
                'variant_title': getattr(it,'variant_title','') if hasattr(it,'variant_title') else '',
            })
        return {'status':'success','data': {
            'name': o.name,
            'order_status': o.order_status,
            'payment_status': getattr(o,'payment_status',''),
            'payment_method': getattr(o,'payment_method',''),
            'customer_name': o.customer_name,
            'customer_email': getattr(o,'customer_email',''),
            'customer_phone': getattr(o,'customer_phone',''),
            'shipping_address': getattr(o,'shipping_address',''),
            'shipping_city': getattr(o,'shipping_city',''),
            'shipping_state': getattr(o,'shipping_state',''),
            'shipping_postal_code': getattr(o,'shipping_postal_code',''),
            'shipping_country': getattr(o,'shipping_country',''),
            'tracking_courier': getattr(o,'tracking_courier',''),
            'tracking_number': getattr(o,'tracking_number',''),
            'tracking_url': getattr(o,'tracking_url',''),
            'tags': getattr(o,'tags',''),
            'sales_channel': getattr(o,'sales_channel','Online Store'),
            'risk_level': getattr(o,'risk_level','Low'),
            'internal_notes': getattr(o,'internal_notes',''),
            'customer_notes': getattr(o,'customer_notes',''),
            'subtotal': getattr(o,'subtotal',0),
            'shipping_amount': getattr(o,'shipping_amount',0),
            'discount_amount': getattr(o,'discount_amount',0),
            'grand_total': getattr(o,'grand_total',0),
            'creation': str(o.creation),
            'items': items,
        }}
    except Exception as e:
        return _safe_error(e, 'manager api error')

@frappe.whitelist()
def get_admin_orders(status=None, search=None, page=1, limit=20):
    """
    Returns full order records with line items for store management.
    """
    try:
        _check_admin_permission()

        page = int(page)
        limit = min(int(limit), 100)
        start = (page - 1) * limit

        filters = {}
        if status and status != "all":
            filters["order_status"] = status

        or_filters = []
        if search:
            pattern = f"%{search.strip()}%"
            or_filters = [
                ["name", "like", pattern],
                ["customer_name", "like", pattern],
                ["customer_phone", "like", pattern],
                ["customer_email", "like", pattern]
            ]

        orders = frappe.get_all(
            "Store Order",
            filters=filters,
            or_filters=or_filters if or_filters else None,
            fields=[
                "name", "creation", "order_status", "payment_status", "payment_method",
                "customer_name", "customer_phone", "customer_email",
                "shipping_address", "shipping_city", "subtotal", "shipping_fee",
                "discount_amount", "grand_total", "tracking_courier", "tracking_number"
            ],
            order_by="creation desc",
            start=start,
            page_length=limit
        )

        # Attach line items for each order
        for o in orders:
            items = frappe.get_all(
                "Store Order Item",
                filters={"parent": o["name"]},
                fields=["product", "product_name", "sku", "price", "quantity", "total", "attributes_summary"]
            )
            o["items"] = items

        total_count = frappe.db.count("Store Order", filters=filters)

        return {
            "status": "success",
            "data": orders,
            "total_count": total_count,
            "page": page,
            "limit": limit
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def update_order_status(order_id, status, tracking_courier=None, tracking_number=None, note=None):
    """
    Updates order status and courier tracking info. Logs status history.
    Terminal statuses (Cancelled/Returned/RTO) restore stock automatically.
    """
    try:
        throttle(limit=120, seconds=60)
        _check_admin_permission()

        if not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}

        order = frappe.get_doc("Store Order", order_id)
        valid_statuses = ["Pending", "Confirmed", "Processing", "Packed", "Shipped", "Delivered", "Cancelled", "Returned", "RTO"]
        if status not in valid_statuses:
            return {"status": "error", "message": _("Invalid order status: {0}").format(status)}

        current = order.order_status or "Pending"
        allowed = {
            "Pending": ["Confirmed", "Processing", "Packed", "Cancelled"],
            "Confirmed": ["Processing", "Packed", "Cancelled"],
            "Processing": ["Packed", "Shipped", "Cancelled"],
            "Packed": ["Shipped", "Cancelled"],
            "Shipped": ["Delivered", "Returned", "RTO"],
            "Delivered": ["Returned"],
            "Cancelled": [],
            "Returned": [],
            "RTO": [],
        }
        if status != current and status not in allowed.get(current, []):
            return {"status": "error", "message": _(f"Cannot change order from {current} to {status}")}

        if status == "Cancelled" and order.order_status != "Cancelled":
            order._status_note = note or "Cancelled by Store Manager"
            order.cancel_order(note or "Cancelled by Store Manager via Dashboard")
        else:
            order._status_note = note or ""
            if status in ("Returned", "RTO") and order.order_status not in ("Returned", "RTO", "Cancelled"):
                order._cancellation_reason = note or f"Order marked as {status}"
            order.order_status = status
            if tracking_courier is not None:
                order.tracking_courier = tracking_courier
            if tracking_number is not None:
                order.tracking_number = tracking_number
            order.save(ignore_permissions=True)

        frappe.db.commit()

        try:
            frappe.publish_realtime("orders_updated", {
                "type": "status_changed",
                "order_id": order.name,
                "order_status": order.order_status,
            })
        except Exception:
            frappe.log_error(title="manager: orders_updated realtime emit failed", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Order {0} status updated to {1}").format(order_id, status),
            "order_status": order.order_status
        }
    except Exception as e:
        return _safe_error(e, "manager api error")



@frappe.whitelist()
def get_order_status_log(order_id):
    # Return status audit trail for an order.
    try:
        _check_admin_permission()
        if not order_id or not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}
        rows = frappe.get_all(
            "Store Order Status Log",
            filters={"parent": order_id, "parenttype": "Store Order"},
            fields=["status", "previous_status", "changed_by", "changed_at", "note"],
            order_by="idx asc",
        )
        return {"status": "success", "data": rows}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist()
def get_order_print_data(order_id):
    # Return order + store data for invoice/packing slip printing.
    try:
        _check_admin_permission()
        if not order_id or not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}
        order = frappe.get_doc("Store Order", order_id)
        settings = {}
        try:
            s = frappe.get_single("Store Settings")
            settings = {
                "store_name": getattr(s, "store_name", "") or "",
                "store_email": getattr(s, "store_email", "") or "",
                "store_phone": getattr(s, "store_phone", "") or "",
                "store_address": getattr(s, "store_address", "") or "",
                "currency_symbol": getattr(s, "currency_symbol", "Rs") or "Rs",
            }
        except Exception:
            settings = {"store_name": "Store", "currency_symbol": "Rs"}
        return {"status": "success", "data": {"order": order.as_dict(), "store": settings}}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist()
def print_order_slip(order_id, slip_type="invoice"):
    # Simple printable invoice/packing slip HTML (Phase 1).
    try:
        _check_admin_permission()
        if not order_id or not frappe.db.exists("Store Order", order_id):
            frappe.throw(_("Order not found"))
        order = frappe.get_doc("Store Order", order_id)
        s = frappe.get_single("Store Settings")
        currency = frappe.utils.escape_html(getattr(s, "currency_symbol", "Rs") or "Rs")
        store_name = frappe.utils.escape_html(getattr(s, "store_name", "Store") or "Store")
        title = "Packing Slip" if slip_type == "packing" else "Invoice"
        rows = ""
        for it in (order.items or []):
            name = frappe.utils.escape_html(it.product_name or it.product or "")
            qty = int(it.quantity or 0)
            price = float(it.price or 0)
            total = float(it.total or 0)
            rows += f"<tr><td>{name}</td><td style='text-align:center'>{qty}</td><td style='text-align:right'>{currency} {price:,.2f}</td><td style='text-align:right'>{currency} {total:,.2f}</td></tr>"
        html = f"""<!doctype html><html><head><meta charset='utf-8'><title>{title} {frappe.utils.escape_html(order.name)}</title>
        <style>body{{font-family:Arial,sans-serif;margin:24px;color:#111}} table{{width:100%;border-collapse:collapse}} th,td{{padding:8px;border-bottom:1px solid #ddd;font-size:13px}} th{{text-align:left;background:#f8f8f8}} .muted{{color:#555;font-size:12px}} .total{{font-size:16px;font-weight:700}}</style></head>
        <body>
        <h2 style='margin:0'>{store_name}</h2><div class='muted'>{title}</div>
        <hr/>
        <p><b>Order:</b> {frappe.utils.escape_html(order.name)}<br/>
        <b>Date:</b> {frappe.utils.escape_html(str(order.order_date or order.creation or ''))}<br/>
        <b>Status:</b> {frappe.utils.escape_html(order.order_status or '')} / {frappe.utils.escape_html(order.payment_status or '')}<br/>
        <b>Courier:</b> {frappe.utils.escape_html(order.tracking_courier or '-')} {frappe.utils.escape_html(order.tracking_number or '')}</p>
        <p><b>Customer:</b> {frappe.utils.escape_html(order.customer_name or '')} ({frappe.utils.escape_html(order.customer_phone or '')})<br/>
        <b>Address:</b> {frappe.utils.escape_html(order.shipping_address or '')}, {frappe.utils.escape_html(order.shipping_city or '')}</p>
        <table><thead><tr><th>Item</th><th style='text-align:center'>Qty</th><th style='text-align:right'>Price</th><th style='text-align:right'>Total</th></tr></thead><tbody>{rows}</tbody></table>
        <p style='text-align:right'>Subtotal: {currency} {float(order.subtotal or 0):,.2f}<br/>Shipping: {currency} {float(order.shipping_fee or 0):,.2f}<br/>Discount: {currency} {float(order.discount_amount or 0):,.2f}<br/>Tax: {currency} {float(order.tax_amount or 0):,.2f}<br/><span class='total'>Grand Total: {currency} {float(order.grand_total or 0):,.2f}</span></p>
        <script>window.print()</script>
        </body></html>"""
        frappe.local.response["type"] = "html"
        frappe.local.response["html"] = html
        return html
    except Exception:
        frappe.log_error(frappe.get_traceback(), "print_order_slip failed")
        frappe.throw(_("Could not generate print slip"))

@frappe.whitelist(methods=["POST"])
def update_order_details(order_id, customer_name=None, customer_phone=None, customer_email=None, shipping_address=None, shipping_city=None, shipping_state=None, shipping_postal_code=None, shipping_country=None, customer_notes=None, tracking_courier=None, tracking_number=None, tracking_url=None, tags=None, sales_channel=None, risk_level=None, internal_notes=None):
    """Update order customer, shipping, tags, channel, risk, and staff note fields (admin)."""
    try:
        _check_admin_permission()
        if not order_id or not frappe.db.exists('Store Order', order_id):
            return {'status':'error','message':_('Order not found')}
        o = frappe.get_doc('Store Order', order_id)
        mapping = {
            'customer_name': customer_name,
            'customer_phone': customer_phone,
            'customer_email': customer_email,
            'shipping_address': shipping_address,
            'shipping_city': shipping_city,
            'shipping_state': shipping_state,
            'shipping_postal_code': shipping_postal_code,
            'shipping_country': shipping_country,
            'customer_notes': customer_notes,
            'tracking_courier': tracking_courier,
            'tracking_number': tracking_number,
            'tracking_url': tracking_url,
            'tags': tags,
            'sales_channel': sales_channel,
            'risk_level': risk_level,
            'internal_notes': internal_notes,
        }
        for k,v in mapping.items():
            if v is not None and hasattr(o, k):
                setattr(o, k, v)
        o.flags.ignore_permissions = True
        o.save()
        frappe.db.commit()
        return {'status':'success','message':_('Order updated')}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

@frappe.whitelist()
def delete_order(order_id):
    """
    Permanently deletes an order (admin only), similar to Frappe desk delete.
    """
    try:
        _check_admin_permission()
        if not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}
        frappe.delete_doc("Store Order", order_id, ignore_permissions=True, force=1)
        frappe.db.commit()
        try:
            frappe.publish_realtime("orders_updated", {"type": "deleted", "order_id": order_id})
        except Exception:
            frappe.log_error(title="manager: order deleted realtime emit failed", message=frappe.get_traceback())
        return {"status": "success", "message": _("Order {0} deleted").format(order_id)}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist()
def update_order_payment_status(order_id, payment_status, payment_method=None, payment_reference=None, payment_received_via=None, refund_account=None, refund_reference=None, refund_note=None):
    """Updates payment status and payment/refund details for an order."""
    try:
        _check_admin_permission()
        if not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}
        valid = ["Unpaid", "Pending", "Paid", "Failed", "Refunded"]
        if payment_status not in valid:
            return {"status": "error", "message": _("Invalid payment status: {0}").format(payment_status)}
        doc = frappe.get_doc("Store Order", order_id)
        doc.payment_status = payment_status
        if payment_method is not None and hasattr(doc, 'payment_method'): doc.payment_method = payment_method
        if payment_reference is not None and hasattr(doc, 'payment_reference'): doc.payment_reference = payment_reference
        if payment_received_via is not None and hasattr(doc, 'payment_received_via'): doc.payment_received_via = payment_received_via
        if refund_account is not None and hasattr(doc, 'refund_account'): doc.refund_account = refund_account
        if refund_reference is not None and hasattr(doc, 'refund_reference'): doc.refund_reference = refund_reference
        if refund_note is not None and hasattr(doc, 'refund_note'): doc.refund_note = refund_note
        doc.flags.ignore_permissions = True
        doc.save()
        _log_activity('Order Payment Updated', 'Store Order', order_id, f'payment_status={payment_status} method={payment_method or doc.payment_method or ""}')
        frappe.db.commit()
        try:
            frappe.publish_realtime("orders_updated", {"type": "payment_updated", "order_id": order_id, "payment_status": payment_status})
        except Exception:
            frappe.log_error(title="manager: payment_updated realtime emit failed", message=frappe.get_traceback())
        return {"status": "success", "message": _("Payment status updated"), "payment_status": payment_status}
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def get_admin_products(search=None, category=None, page=1, limit=50):
    """
    Returns full product list including inactive products for management.
    """
    try:
        _check_admin_permission()

        page = int(page)
        limit = min(int(limit), 100)
        start = (page - 1) * limit

        filters = {}
        if category and category != "all":
            filters["category"] = category

        or_filters = []
        if search:
            pattern = f"%{search.strip()}%"
            or_filters = [
                ["title", "like", pattern],
                ["sku", "like", pattern],
                ["name", "like", pattern]
            ]

        products = frappe.get_all(
            "Product",
            filters=filters,
            or_filters=or_filters if or_filters else None,
            fields=[
                "name", "title", "route_slug", "price", "compare_at_price",
                "cost_price", "profit", "margin_percent", "charge_taxes",
                "stock_quantity", "track_inventory", "continue_selling_out_of_stock",
                "is_in_stock", "category", "brand", "product_type", "tags",
                "status", "is_active", "is_featured", "primary_image", "sku",
                "barcode", "is_physical_product", "weight", "weight_unit",
                "short_description", "description", "seo_meta_title",
                "seo_meta_description", "creation"
            ],
            order_by="creation desc",
            start=start,
            page_length=limit
        )

        # Attach gallery images for each product
        if products:
            prod_names = [p["name"] for p in products]
            gallery_rows = frappe.get_all(
                "Product Image Item",
                filters={"parent": ["in", prod_names], "parenttype": "Product"},
                fields=["parent", "image", "alt_text", "is_primary"],
                order_by="idx asc",
            )
            gallery_map = {}
            for g in gallery_rows:
                gallery_map.setdefault(g["parent"], []).append({
                    "image": g["image"],
                    "alt_text": g.get("alt_text") or "",
                    "is_primary": int(g.get("is_primary") or 0),
                })
            for p in products:
                p["images"] = gallery_map.get(p["name"], [])

        total_count = frappe.db.count("Product", filters=filters)

        return {
            "status": "success",
            "data": products,
            "total_count": total_count,
            "page": page,
            "limit": limit
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def upload_product_image():
    """
    Uploads a product image file from the Merchant Portal and returns its file URL.
    """
    try:
        _check_admin_permission()
        uploaded = frappe.request.files.get("file") if frappe.request and frappe.request.files else None
        if not uploaded:
            return {"status": "error", "message": _("No image file provided")}

        from frappe.utils.file_manager import save_file
        import os as _os
        filename = uploaded.filename or "product-image.png"
        ext = _os.path.splitext(filename)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp"):
            return {"status": "error", "message": _("Only image files (PNG, JPG, GIF, WEBP) can be uploaded.")}
        content = uploaded.read()
        file_doc = save_file(filename, content, None, None, is_private=0)
        frappe.db.commit()
        saved_name = _os.path.basename(file_doc.file_url or filename)
        media_url = f"/api/method/ecommerce_store.api.products.get_media?site={frappe.local.site}&file={saved_name}"
        return {
            "status": "success",
            "data": {"file_url": media_url, "file_name": file_doc.file_name}
        }
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist()
def save_product(product_id=None, title=None, price=None, compare_at_price=None,
                 cost_price=None, charge_taxes=1, stock_quantity=None, track_inventory=1,
                 continue_selling_out_of_stock=0, category=None, brand=None, product_type=None,
                 tags=None, short_description=None, description=None, primary_image=None,
                 images=None, sku=None, barcode=None, is_physical_product=1, weight=None,
                 weight_unit="kg", route_slug=None, seo_meta_title=None, seo_meta_description=None,
                 status=None, is_active=1, is_featured=0, **kwargs):
    """
    Creates a new product or updates an existing product with full Shopify-style attributes.
    """
    try:
        import json as _json
        _check_admin_permission()

        if not title:
            return {"status": "error", "message": _("Product title is required")}

        price = float(price or 0)
        stock_quantity = int(stock_quantity or 0)
        compare_at_price = float(compare_at_price) if compare_at_price else 0.0
        cost_price = float(cost_price) if cost_price else 0.0
        weight = float(weight) if weight else 0.0
        category = (category or "").strip() or None
        if category == "electronics" and not frappe.db.exists("Product Category", category):
            category = None

        brand_clean = (brand or "").strip() or None
        if brand_clean and not frappe.db.exists("Product Brand", brand_clean):
            import re as _re
            brand_slug = _re.sub(r"[^a-z0-9]+", "-", brand_clean.lower()).strip("-") or "brand"
            existing_by_name = frappe.db.get_value("Product Brand", {"brand_name": brand_clean}, "name")
            if frappe.db.exists("Product Brand", brand_slug):
                brand_clean = brand_slug
            elif existing_by_name:
                brand_clean = existing_by_name
            else:
                bdoc = frappe.get_doc({
                    "doctype": "Product Brand",
                    "brand_name": brand_clean,
                    "route_slug": brand_slug,
                    "is_active": 1,
                })
                bdoc.insert(ignore_permissions=True)
                brand_clean = bdoc.name

        if isinstance(images, str):
            try:
                images = _json.loads(images)
            except Exception:
                images = []
        gallery_list = []
        if isinstance(images, list):
            for idx, item in enumerate(images):
                if isinstance(item, str) and item.strip():
                    gallery_list.append({"image": item.strip(), "alt_text": "", "is_primary": 1 if idx == 0 else 0})
                elif isinstance(item, dict) and (item.get("image") or "").strip():
                    gallery_list.append({
                        "image": item["image"].strip(),
                        "alt_text": (item.get("alt_text") or "").strip(),
                        "is_primary": 1 if item.get("is_primary") else 0,
                    })

        primary_img = (primary_image or "").strip()
        if not primary_img and gallery_list:
            prim = next((g for g in gallery_list if g.get("is_primary")), gallery_list[0])
            primary_img = prim["image"]

        resolved_status = status if status in ("Active", "Draft", "Archived") else ("Active" if int(is_active) else "Draft")
        resolved_active = 1 if resolved_status == "Active" else 0
        route_clean = (route_slug or "").strip() or None

        if product_id and frappe.db.exists("Product", product_id):
            prod = frappe.get_doc("Product", product_id)
            prod.title = title
            prod.price = price
            prod.compare_at_price = compare_at_price
            prod.cost_price = cost_price
            prod.charge_taxes = int(charge_taxes)
            prod.stock_quantity = stock_quantity
            prod.track_inventory = int(track_inventory)
            prod.continue_selling_out_of_stock = int(continue_selling_out_of_stock)
            prod.category = category
            prod.brand = brand_clean
            prod.product_type = (product_type or "").strip()
            prod.tags = (tags or "").strip()
            prod.short_description = short_description or ""
            prod.description = description or ""
            prod.primary_image = primary_img
            prod.sku = (sku or "").strip()
            prod.barcode = (barcode or "").strip()
            prod.is_physical_product = int(is_physical_product)
            prod.weight = weight
            prod.weight_unit = weight_unit or "kg"
            if route_clean:
                prod.route_slug = route_clean
            if seo_meta_title is not None:
                prod.seo_meta_title = seo_meta_title
            if seo_meta_description is not None:
                prod.seo_meta_description = seo_meta_description
            prod.status = resolved_status
            prod.is_active = resolved_active
            prod.is_featured = int(is_featured)
            if isinstance(images, list):
                prod.set("images", gallery_list)
            prod.save(ignore_permissions=True)
            action = "updated"
        else:
            doc_dict = {
                "doctype": "Product",
                "naming_series": "PROD-.#####",
                "title": title,
                "price": price,
                "compare_at_price": compare_at_price,
                "cost_price": cost_price,
                "charge_taxes": int(charge_taxes),
                "stock_quantity": stock_quantity,
                "track_inventory": int(track_inventory),
                "continue_selling_out_of_stock": int(continue_selling_out_of_stock),
                "is_in_stock": 1 if (stock_quantity > 0 or int(continue_selling_out_of_stock)) else 0,
                "category": category,
                "brand": brand_clean,
                "product_type": (product_type or "").strip(),
                "tags": (tags or "").strip(),
                "short_description": short_description or "",
                "description": description or "",
                "primary_image": primary_img,
                "sku": (sku or "").strip(),
                "barcode": (barcode or "").strip(),
                "is_physical_product": int(is_physical_product),
                "weight": weight,
                "weight_unit": weight_unit or "kg",
                "seo_meta_title": seo_meta_title or "",
                "seo_meta_description": seo_meta_description or "",
                "status": resolved_status,
                "is_active": resolved_active,
                "is_featured": int(is_featured),
                "images": gallery_list,
            }
            if route_clean:
                doc_dict["route_slug"] = route_clean
            prod = frappe.get_doc(doc_dict)
            prod.insert(ignore_permissions=True)
            action = "created"

        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "product"})
        except Exception:
            frappe.log_error(title="manager: catalog_updated (product) realtime emit failed", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Product '{0}' {1} successfully").format(prod.title, action),
            "data": {
                "id": prod.name,
                "title": prod.title,
                "price": prod.price,
                "stock_quantity": prod.stock_quantity,
                "is_active": prod.is_active
            }
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def delete_product(product_id):
    """
    Deletes a product by ID.
    """
    try:
        _check_admin_permission()

        if not frappe.db.exists("Product", product_id):
            return {"status": "error", "message": _("Product not found")}

        title = frappe.db.get_value("Product", product_id, "title") or product_id
        frappe.delete_doc("Product", product_id, ignore_permissions=True)
        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "product"})
        except Exception:
            frappe.log_error(title="manager: catalog_updated (product delete) realtime emit failed", message=frappe.get_traceback())

        return {"status": "success", "message": _("Product '{0}' deleted successfully").format(title)}
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def update_product_stock(product_id, stock_quantity):
    """
    Quick inline stock updater for the admin dashboard.
    """
    try:
        _check_admin_permission()

        if not frappe.db.exists("Product", product_id):
            return {"status": "error", "message": _("Product not found")}

        prod = frappe.get_doc("Product", product_id)
        new_qty = max(0, int(stock_quantity))
        old_qty = prod.stock_quantity
        prod.stock_quantity = new_qty
        prod.is_in_stock = 1 if new_qty > 0 else 0
        prod.save(ignore_permissions=True)

        prod.add_comment("Info", _("Stock adjusted via Manager Dashboard: {0} -> {1}").format(old_qty, new_qty))
        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "stock"})
        except Exception:
            frappe.log_error(title="manager: catalog_updated (stock) realtime emit failed", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Stock updated"),
            "stock_quantity": prod.stock_quantity
        }
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist()
def get_inventory_overview(search=None, low_stock_only=0):
    """Returns inventory view for admin (stock levels + low stock)."""
    try:
        _check_admin_permission()
        filters = {}
        or_filters = []
        if search:
            pattern = f"%{str(search).strip()}%"
            or_filters = [["title", "like", pattern], ["sku", "like", pattern], ["name", "like", pattern]]
        products = frappe.get_all(
            "Product",
            filters=filters,
            or_filters=or_filters if or_filters else None,
            fields=["name", "title", "sku", "stock_quantity", "track_inventory", "is_in_stock", "low_stock_threshold", "status", "primary_image"],
            order_by="stock_quantity asc, modified desc",
            limit_page_length=500,
        )
        out = []
        low_count = 0
        out_count = 0
        for p in products:
            qty = int(p.get("stock_quantity") or 0)
            threshold = int(p.get("low_stock_threshold") or 5)
            is_low = qty <= threshold
            is_out = qty <= 0
            if is_out:
                out_count += 1
            if is_low:
                low_count += 1
            row = {**p, "stock_quantity": qty, "low_stock_threshold": threshold, "is_low_stock": 1 if is_low else 0, "is_out_of_stock": 1 if is_out else 0}
            if int(low_stock_only or 0) and not is_low:
                continue
            out.append(row)
        return {"status": "success", "data": out, "summary": {"total": len(products), "low_stock": low_count, "out_of_stock": out_count}}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist()
def get_stock_adjustments(limit=50):
    """List recent stock adjustments."""
    try:
        _check_admin_permission()
        rows = frappe.get_all(
            "Stock Adjustment",
            fields=["name", "adjustment_date", "reason", "reference_note", "docstatus", "modified"],
            order_by="modified desc",
            limit_page_length=min(int(limit or 50), 100),
        )
        return {"status": "success", "data": rows}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist(methods=["POST"])
def create_stock_adjustment(items=None, reason=None, reference_note=None, notes=None, submit=1):
    """Create (and optionally submit) a stock adjustment."""
    try:
        _check_admin_permission()
        import json as _json
        if isinstance(items, str):
            try:
                items = _json.loads(items)
            except Exception:
                items = []
        if not isinstance(items, list) or not items:
            return {"status": "error", "message": _("Please add at least one product to adjust.")}

        doc = frappe.get_doc({
            "doctype": "Stock Adjustment",
            "adjustment_date": frappe.utils.today(),
            "reason": reason or "Inventory Count Correction",
            "reference_note": reference_note or "",
            "notes": notes or "",
            "items": [
                {
                    "product": it.get("product"),
                    "action_type": it.get("action_type") or "Set Exact Stock",
                    "quantity": int(it.get("quantity") or 0),
                }
                for it in items if it.get("product")
            ],
        })
        doc.insert(ignore_permissions=True)
        if int(submit or 0):
            doc.submit()
        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "stock"})
        except Exception:
            frappe.log_error(title="manager: catalog_updated (stock adjustment) realtime emit failed", message=frappe.get_traceback())
        return {"status": "success", "message": _("Stock adjustment saved"), "name": doc.name}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, "manager api error")

# ==========================================
# CATEGORIES MANAGEMENT
# ==========================================

@frappe.whitelist()
def get_admin_categories():
    """
    Returns all product categories with associated product count and status.
    """
    try:
        _check_admin_permission()

        categories = frappe.get_all(
            "Product Category",
            fields=[
                "name", "category_name", "route_slug", "parent_category",
                "category_image", "is_active", "is_featured", "sort_order",
                "collection_type", "product_sort", "description",
                "meta_title", "meta_description"
            ],
            order_by="sort_order asc, category_name asc"
        )

        for cat in categories:
            cat["product_count"] = frappe.db.count("Product", {"category": cat["route_slug"]})

        return {"status": "success", "data": categories}
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def save_category(category_name, route_slug=None, description=None, category_image=None,
                  is_active=1, sort_order=0, parent_category=None, is_featured=0,
                  collection_type="Manual", product_sort="Manual",
                  meta_title=None, meta_description=None):
    """
    Creates or updates a Shopify-style product category / collection.
    """
    try:
        _check_admin_permission()

        category_name = (category_name or "").strip()
        if not category_name:
            return {"status": "error", "message": _("Category name is required")}

        if not route_slug:
            route_slug = frappe.scrub(category_name).replace("_", "-")
        else:
            route_slug = frappe.scrub(route_slug).replace("_", "-")

        parent_val = (parent_category or "").strip() or None
        if parent_val == route_slug:
            parent_val = None

        if frappe.db.exists("Product Category", route_slug):
            cat = frappe.get_doc("Product Category", route_slug)
            cat.category_name = category_name
            if description is not None:
                cat.description = description
            if category_image is not None:
                cat.category_image = category_image
            cat.parent_category = parent_val
            cat.is_active = int(is_active)
            cat.is_featured = int(is_featured or 0)
            cat.sort_order = int(sort_order or 0)
            cat.collection_type = collection_type or "Manual"
            cat.product_sort = product_sort or "Manual"
            if meta_title is not None:
                cat.meta_title = meta_title
            if meta_description is not None:
                cat.meta_description = meta_description
            cat.save(ignore_permissions=True)
            action = "updated"
        else:
            cat = frappe.get_doc({
                "doctype": "Product Category",
                "category_name": category_name,
                "route_slug": route_slug,
                "parent_category": parent_val,
                "description": description or "",
                "category_image": category_image or "",
                "is_active": int(is_active),
                "is_featured": int(is_featured or 0),
                "sort_order": int(sort_order or 0),
                "collection_type": collection_type or "Manual",
                "product_sort": product_sort or "Manual",
                "meta_title": meta_title or "",
                "meta_description": meta_description or "",
            })
            cat.insert(ignore_permissions=True)
            action = "created"

        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "category"})
        except Exception:
            frappe.log_error(title="manager: catalog_updated (category) realtime emit failed", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Category '{0}' {1} successfully").format(category_name, action),
            "data": {
                "route_slug": cat.route_slug,
                "category_name": cat.category_name,
                "is_active": cat.is_active
            }
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def delete_category(category_id):
    """
    Deletes a product category if no active products are linked to it.
    """
    try:
        _check_admin_permission()

        if not frappe.db.exists("Product Category", category_id):
            return {"status": "error", "message": _("Category not found")}

        product_count = frappe.db.count("Product", {"category": category_id})
        if product_count > 0:
            return {
                "status": "error",
                "message": _("Cannot delete category with {0} linked products. Please reassign products first.").format(product_count)
            }

        frappe.delete_doc("Product Category", category_id, ignore_permissions=True)
        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "category"})
        except Exception:
            frappe.log_error(title="manager: catalog_updated (category delete) realtime emit failed", message=frappe.get_traceback())

        return {"status": "success", "message": _("Category deleted successfully")}
    except Exception as e:
        return _safe_error(e, "manager api error")

# ==========================================
# COUPONS & DISCOUNTS MANAGEMENT
# ==========================================

@frappe.whitelist()
def get_admin_coupons():
    """
    Returns all discount coupons with usage metrics.
    """
    try:
        _check_admin_permission()

        coupons = frappe.get_all(
            "Store Coupon",
            fields=[
                "name", "title", "method", "coupon_code", "discount_type", "discount_value",
                "is_active", "min_requirement_type", "min_order_amount", "min_quantity",
                "max_discount_amount", "applies_to", "target_category",
                "combine_with_products", "combine_with_shipping",
                "valid_from", "valid_upto", "usage_limit", "one_per_customer",
                "times_used", "description"
            ],
            order_by="creation desc"
        )

        return {"status": "success", "data": coupons}
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def save_coupon(coupon_code, discount_type="Percentage", discount_value=0,
                min_order_amount=0, max_discount_amount=0, valid_from=None,
                valid_upto=None, usage_limit=0, is_active=1, description=None,
                title=None, method="Discount Code", min_requirement_type="None",
                min_quantity=0, one_per_customer=0, applies_to="All Products",
                target_category=None, combine_with_products=0, combine_with_shipping=0):
    """
    Creates or updates a Shopify-style promotional discount coupon.
    """
    try:
        _check_admin_permission()

        code = (coupon_code or "").strip().upper()
        if not code:
            return {"status": "error", "message": _("Coupon code is required")}

        # Normalize legacy "Fixed" option sent by older UI builds
        if discount_type == "Fixed":
            discount_type = "Flat Amount"
        if discount_type not in ("Percentage", "Flat Amount", "Free Shipping"):
            discount_type = "Percentage"

        val = float(discount_value or 0)
        if discount_type != "Free Shipping" and val <= 0:
            return {"status": "error", "message": _("Discount value must be greater than zero")}
        if discount_type == "Free Shipping":
            val = 0

        target_cat_val = (target_category or "").strip() or None
        if applies_to != "Specific Category":
            target_cat_val = None

        fields_map = {
            "title": (title or "").strip(),
            "method": method or "Discount Code",
            "discount_type": discount_type,
            "discount_value": val,
            "min_requirement_type": min_requirement_type or "None",
            "min_order_amount": float(min_order_amount or 0),
            "min_quantity": int(min_quantity or 0),
            "max_discount_amount": float(max_discount_amount or 0),
            "applies_to": applies_to or "All Products",
            "target_category": target_cat_val,
            "combine_with_products": int(combine_with_products or 0),
            "combine_with_shipping": int(combine_with_shipping or 0),
            "usage_limit": int(usage_limit or 0),
            "one_per_customer": int(one_per_customer or 0),
            "is_active": int(is_active),
            "valid_from": valid_from or None,
            "valid_upto": valid_upto or None,
        }

        if frappe.db.exists("Store Coupon", code):
            coupon = frappe.get_doc("Store Coupon", code)
            for k, v in fields_map.items():
                setattr(coupon, k, v)
            if description is not None:
                coupon.description = description
            coupon.save(ignore_permissions=True)
            action = "updated"
        else:
            payload = {"doctype": "Store Coupon", "coupon_code": code, "times_used": 0, "description": description or ""}
            payload.update(fields_map)
            coupon = frappe.get_doc(payload)
            coupon.insert(ignore_permissions=True)
            action = "created"

        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "coupon"})
        except Exception:
            frappe.log_error(title="manager: catalog_updated (coupon) realtime emit failed", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Coupon '{0}' {1} successfully").format(code, action),
            "data": {
                "coupon_code": coupon.coupon_code,
                "discount_type": coupon.discount_type,
                "discount_value": coupon.discount_value,
                "is_active": coupon.is_active
            }
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def delete_coupon(coupon_code):
    """
    Deletes a promotional coupon.
    """
    try:
        _check_admin_permission()

        if not frappe.db.exists("Store Coupon", coupon_code):
            return {"status": "error", "message": _("Coupon not found")}

        frappe.delete_doc("Store Coupon", coupon_code, ignore_permissions=True)
        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "coupon"})
        except Exception:
            frappe.log_error(title="manager: catalog_updated (coupon delete) realtime emit failed", message=frappe.get_traceback())

        return {"status": "success", "message": _("Coupon '{0}' deleted").format(coupon_code)}
    except Exception as e:
        return _safe_error(e, "manager api error")

# ==========================================
# CUSTOMERS DIRECTORY
# ==========================================

@frappe.whitelist()
def get_admin_customers(search=None, page=1, limit=50):
    """
    Returns customer records including total orders and lifetime spending.
    """
    try:
        _check_admin_permission()

        page = int(page)
        limit = min(int(limit), 100)
        start = (page - 1) * limit

        or_filters = []
        if search:
            pattern = f"%{search.strip()}%"
            or_filters = [
                ["customer_name", "like", pattern],
                ["email", "like", pattern],
                ["phone", "like", pattern]
            ]

        customers = frappe.get_all(
            "Store Customer",
            or_filters=or_filters if or_filters else None,
            fields=[
                "name", "customer_name", "email", "phone",
                "is_active", "total_orders_placed", "total_spent", "creation"
            ],
            order_by="creation desc",
            start=start,
            page_length=limit
        )

        total_count = frappe.db.count("Store Customer")

        return {
            "status": "success",
            "data": customers,
            "total_count": total_count,
            "page": page,
            "limit": limit
        }
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist(methods=["POST"])
def delete_customer(customer_id):
    """Deletes a customer record (admin only)."""
    try:
        _check_admin_permission()
        if not customer_id or not frappe.db.exists("Store Customer", customer_id):
            return {"status": "error", "message": _("Customer not found")}
        frappe.delete_doc("Store Customer", customer_id, ignore_permissions=True)
        frappe.db.commit()
        return {"status": "success", "message": _("Customer deleted")}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist(methods=["POST"])
def save_customer(customer_id=None, customer_name=None, email=None, phone=None, is_active=1):
    """Create/update a customer record (admin only)."""
    try:
        _check_admin_permission()
        name = (customer_name or "").strip()
        if not name:
            return {"status": "error", "message": _("Customer name is required")}
        if customer_id and frappe.db.exists("Store Customer", customer_id):
            doc = frappe.get_doc("Store Customer", customer_id)
        else:
            doc = frappe.new_doc("Store Customer")
        doc.customer_name = name
        if email is not None:
            doc.email = (email or "").strip() or None
        if phone is not None:
            doc.phone = (phone or "").strip() or None
        doc.is_active = 1 if str(is_active) in ("1", "true", "True") else 0
        doc.save(ignore_permissions=True)
        frappe.db.commit()
        return {"status": "success", "message": _("Customer saved"), "name": doc.name}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def get_store_users():
    """List system users and roles for this store (admin only)."""
    try:
        _check_admin_permission()
        users = frappe.get_all("User", filters={"enabled": 1, "user_type": "System User", "name": ["!=", "Administrator"]}, fields=["name","full_name","email","enabled","user_type","creation"], order_by="creation desc", limit_page_length=100)
        out = []
        for u in users:
            roles = frappe.get_all("Has Role", filters={"parent": u["name"]}, pluck="role")
            out.append({**u, "roles": roles, "is_self": 1 if u["name"] == frappe.session.user else 0})
        return {"status":"success","data": out}
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist(methods=["POST"])
def delete_store_user(user):
    """Disable/delete a store user (admin only)."""
    try:
        _check_admin_permission()
        if not user or not frappe.db.exists("User", user):
            return {"status":"error","message":_("User not found")}
        if user in ("Administrator", "Guest") or user == frappe.session.user:
            return {"status":"error","message":_("Cannot delete this user")}
        try:
            frappe.delete_doc("User", user, ignore_permissions=True)
            msg = _("User deleted")
        except Exception:
            frappe.db.set_value("User", user, {"enabled": 0})
            msg = _("User disabled (had linked records)")
        frappe.db.commit()
        return {"status":"success","message":msg}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, "manager api error")


@frappe.whitelist(methods=["POST"])
def create_store_user(email, full_name=None, password=None, roles=None):
    """Create a store user and assign roles (admin only)."""
    try:
        throttle(limit=20, seconds=60)
        _check_admin_permission()
        import json as _json
        email = (email or "").strip().lower()
        if not email:
            return {"status":"error","message":_("Email is required")}
        if not password or len(str(password)) < 8:
            return {"status":"error","message":_("Password must be at least 8 characters")}
        if isinstance(roles, str):
            try: roles = _json.loads(roles)
            except Exception: roles = [r.strip() for r in roles.split(',') if r.strip()]
        allowed = {"Store Administrator","Warehouse Manager","Packer","Accountant","Sales User","Stock User","Accounts User","Support User"}
        roles = [r for r in (roles or []) if r in allowed] or ["Sales User"]
        for r in roles:
            if not frappe.db.exists("Role", r):
                frappe.get_doc({"doctype":"Role","role_name":r,"desk_access":0}).insert(ignore_permissions=True)

        if frappe.db.exists("User", email):
            return {"status":"error","message":_("User already exists")}

        doc = frappe.get_doc({
            "doctype": "User",
            "email": email,
            "first_name": (full_name or email.split('@')[0]).strip()[:140],
            "enabled": 1,
            "user_type": "System User",
            "send_welcome_email": 0,
            "roles": [{"role": r} for r in roles],
        })
        doc.insert(ignore_permissions=True)
        update_password(email, password)
        frappe.db.commit()
        return {"status":"success","message":_("User created")}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, "manager api error")

@frappe.whitelist(methods=["POST"])
def set_store_user_roles(user, roles=None):
    """Assign roles to a user (admin only). roles is list of role names."""
    try:
        _check_admin_permission()
        import json as _json
        if isinstance(roles, str):
            try: roles = _json.loads(roles)
            except Exception: roles = [r.strip() for r in roles.split(',') if r.strip()]
        if not user or not frappe.db.exists("User", user):
            return {"status":"error","message":_("User not found")}
        if user == "Administrator":
            return {"status":"error","message":_("Administrator roles cannot be changed here")}
        if user == frappe.session.user:
            return {"status":"error","message":_("You cannot change your own permissions.")}
        allowed = {"Store Administrator","Warehouse Manager","Packer","Accountant","Sales User","Stock User","Accounts User","Support User"}
        roles = [r for r in (roles or []) if r in allowed]
        if not roles:
            roles = ["Store Administrator"]
        for r in roles:
            if not frappe.db.exists("Role", r):
                frappe.get_doc({"doctype":"Role","role_name":r,"desk_access":0}).insert(ignore_permissions=True)
        doc = frappe.get_doc("User", user)
        doc.set("roles", [])
        for r in roles:
            doc.append("roles", {"role": r})
        doc.save(ignore_permissions=True)
        frappe.db.commit()
        return {"status":"success","message":_("Roles updated")}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, "manager api error")


# ==========================================
# RETURNS / RMA
# ==========================================

@frappe.whitelist()
def get_return_requests(limit=100):
    try:
        _check_admin_permission()
        rows = frappe.get_all('Return Request', fields=['name','order','customer_name','reason','status','refund_status','refund_amount','restock','restocked','refund_reference','refund_date','customer_notified','notes','creation','modified'], order_by='modified desc', limit_page_length=min(int(limit or 100),200))
        return {'status':'success','data': rows}
    except Exception as e:
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def save_return_request(name=None, order=None, customer_name=None, reason=None, status='Requested', refund_status='Pending', refund_amount=0, restock=0, notes=None, refund_reference=None, refund_date=None, notify_customer=0):
    try:
        _check_admin_permission()
        if not order or not frappe.db.exists('Store Order', order):
            return {'status':'error','message':_('Valid order is required')}
        if name and frappe.db.exists('Return Request', name):
            doc = frappe.get_doc('Return Request', name)
        else:
            doc = frappe.new_doc('Return Request')
            doc.order = order
        doc.customer_name = customer_name or frappe.db.get_value('Store Order', order, 'customer_name') or ''
        doc.reason = reason or ''
        doc.status = status or 'Requested'
        doc.refund_status = refund_status or 'Pending'
        doc.refund_amount = float(refund_amount or 0)
        doc.restock = 1 if int(restock or 0) else 0
        doc.notes = notes or ''
        if refund_reference is not None:
            doc.refund_reference = refund_reference or ''
        if refund_date is not None:
            doc.refund_date = refund_date or None
        if doc.refund_status == 'Refunded' and not doc.refund_date:
            doc.refund_date = frappe.utils.today()

        # Auto-restock once when QC Passed and restock requested
        if doc.restock and not int(doc.get('restocked') or 0) and doc.status in ('QC Passed', 'Refunded', 'Replaced', 'Closed'):
            order_doc = frappe.get_doc('Store Order', order)
            for item in (order_doc.items or []):
                if item.product and frappe.db.exists('Product', item.product):
                    p = frappe.get_doc('Product', item.product)
                    if not getattr(p, 'track_inventory', 0):
                        continue
                    old_stock = float(p.stock_quantity or 0)
                    qty = float(item.quantity or 0)
                    restored_variant = False
                    if getattr(p, 'has_variants', 0) and getattr(p, 'variants', None):
                        for v in p.variants:
                            if (item.sku and v.sku == item.sku) or (item.attributes_summary and v.title == item.attributes_summary):
                                v.stock_quantity = int(v.stock_quantity or 0) + int(qty)
                                restored_variant = True
                                break
                    if not restored_variant:
                        p.stock_quantity = old_stock + qty
                    p.is_in_stock = 1
                    p.save(ignore_permissions=True)
                    try:
                        frappe.get_doc({
                            'doctype': 'Stock Adjustment',
                            'product': item.product,
                            'old_stock': old_stock,
                            'new_stock': float(p.stock_quantity or 0),
                            'quantity_change': qty,
                            'reason': f'RMA Restock ({doc.name or "new"})',
                            'adjusted_by': frappe.session.user,
                        }).insert(ignore_permissions=True)
                    except Exception:
                        frappe.log_error(title="manager: RMA restock failed", message=frappe.get_traceback())
            doc.restocked = 1

        # Optional customer notification
        notify_msg = ''
        if int(notify_customer or 0) and not int(doc.get('customer_notified') or 0):
            customer_email = frappe.db.get_value('Store Order', order, 'customer_email')
            if customer_email:
                try:
                    frappe.sendmail(
                        recipients=[customer_email],
                        subject=f"Update on your return {doc.name or ''}".strip(),
                        message=f"<p>Hello {doc.customer_name or 'Customer'},</p><p>Your return request for order <b>{order}</b> is now <b>{doc.status}</b>.</p><p>Refund status: <b>{doc.refund_status}</b>{' (' + str(doc.refund_amount) + ')' if float(doc.refund_amount or 0) else ''}</p><p>Thank you.</p>",
                        now=True,
                    )
                    doc.customer_notified = 1
                    notify_msg = ' Customer notified.'
                except Exception:
                    notify_msg = ' Notification could not be sent (email not configured).'
            else:
                notify_msg = ' No customer email found.'

        doc.save(ignore_permissions=True)

        # Sync order status / payment
        if doc.status in ('Requested','Approved','Received','QC Passed','QC Failed','Refunded','Replaced','Closed','Rejected'):
            if doc.status == 'Rejected':
                pass
            else:
                frappe.db.set_value('Store Order', order, 'order_status', 'Returned')
        if doc.refund_status == 'Refunded':
            frappe.db.set_value('Store Order', order, 'payment_status', 'Refunded')
        _log_activity('Return Request Saved', 'Return Request', doc.name, f'order={doc.order} status={doc.status} refund={doc.refund_status}')
        frappe.db.commit()
        return {'status':'success','message':_('Return request saved.' + notify_msg),'name':doc.name}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')


@frappe.whitelist(methods=['POST'])
def delete_return_request(name):
    try:
        _check_admin_permission()
        if not name or not frappe.db.exists('Return Request', name):
            return {'status':'error','message':_('Return request not found')}
        frappe.delete_doc('Return Request', name, ignore_permissions=True)
        frappe.db.commit()
        return {'status':'success','message':_('Return request deleted')}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')


# ==========================================
# DASHBOARD INSIGHTS
# ==========================================

@frappe.whitelist()
def get_dashboard_insights():
    try:
        _check_admin_permission()
        recent_errors = frappe.get_all('Error Log', fields=['name','method','creation'], order_by='creation desc', limit_page_length=5)
        error_count_24h = frappe.db.count('Error Log', filters={'creation': ['>=', frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-24)]})
        recent_activity = []
        try:
            recent_activity = frappe.get_all('Store Activity Log', fields=['name','action','reference_doctype','reference_name','details','user','creation'], order_by='creation desc', limit_page_length=8)
        except Exception:
            recent_activity = []

        visit_stats = {'total': 0, 'today': 0, 'last_24h': 0}
        try:
            visit_stats['total'] = int(frappe.db.count('Store Visit') or 0)
            visit_stats['today'] = int(frappe.db.count('Store Visit', filters={'creation': ['>=', frappe.utils.today()]}) or 0)
            visit_stats['last_24h'] = int(frappe.db.count('Store Visit', filters={'creation': ['>=', frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-24)]}) or 0)
        except Exception:
            frappe.log_error(title="manager: visit stats read failed", message=frappe.get_traceback())
        return {'status':'success','data':{
            'recent_errors': recent_errors,
            'error_count_24h': int(error_count_24h or 0),
            'site': frappe.local.site,
            'frappe_version': getattr(frappe, '__version__', ''),
            'recent_activity': recent_activity,
            'visit_stats': visit_stats,
        }}
    except Exception as e:
        return _safe_error(e, 'manager api error')

# ==========================================
# PURCHASE RECEIPTS
# ==========================================

@frappe.whitelist()
def get_purchase_receipts(limit=100):
    try:
        _check_admin_permission()
        rows = frappe.get_all('Purchase Receipt', fields=['name','supplier','product','product_title','quantity','cost_price','status','notes','received_by','restocked','creation','modified'], order_by='modified desc', limit_page_length=min(int(limit or 100),200))
        return {'status':'success','data': rows}
    except Exception as e:
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def save_purchase_receipt(name=None, supplier=None, product=None, quantity=1, cost_price=0, status='Draft', notes=None):
    try:
        _check_admin_permission()
        if not product or not frappe.db.exists('Store Product', product):
            return {'status':'error','message':_('Valid product is required')}
        if supplier and not frappe.db.exists('Supplier', supplier):
            return {'status':'error','message':_('Supplier not found')}
        qty = float(quantity or 0)
        if qty <= 0:
            return {'status':'error','message':_('Quantity must be greater than 0')}

        if name and frappe.db.exists('Purchase Receipt', name):
            doc = frappe.get_doc('Purchase Receipt', name)
        else:
            doc = frappe.new_doc('Purchase Receipt')

        doc.supplier = supplier or None
        doc.product = product
        doc.product_title = frappe.db.get_value('Store Product', product, 'title') or product
        doc.quantity = qty
        doc.cost_price = float(cost_price or 0)
        doc.status = status or 'Draft'
        doc.notes = notes or ''

        # Receive stock once
        if doc.status == 'Received' and not int(doc.get('restocked') or 0):
            p = frappe.get_doc('Store Product', product)
            old_stock = float(p.stock_quantity or 0)
            new_stock = old_stock + qty
            p.stock_quantity = new_stock
            # update cost price if provided
            if float(cost_price or 0) > 0 and hasattr(p, 'cost_price'):
                p.cost_price = float(cost_price or 0)
            p.save(ignore_permissions=True)
            try:
                frappe.get_doc({
                    'doctype': 'Stock Adjustment',
                    'product': product,
                    'old_stock': old_stock,
                    'new_stock': new_stock,
                    'quantity_change': qty,
                    'reason': f'Purchase Receipt ({supplier or "Supplier"})',
                    'adjusted_by': frappe.session.user,
                }).insert(ignore_permissions=True)
            except Exception:
                frappe.log_error(title="manager: purchase receipt restock failed", message=frappe.get_traceback())
            doc.restocked = 1
            doc.received_by = frappe.session.user

        doc.save(ignore_permissions=True)
        _log_activity('Purchase Receipt Saved', 'Purchase Receipt', doc.name, f'product={doc.product} qty={doc.quantity} status={doc.status}')
        frappe.db.commit()
        return {'status':'success','message':_('Purchase receipt saved'),'name':doc.name}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def delete_purchase_receipt(name):
    try:
        _check_admin_permission()
        if not name or not frappe.db.exists('Purchase Receipt', name):
            return {'status':'error','message':_('Purchase receipt not found')}
        frappe.delete_doc('Purchase Receipt', name, ignore_permissions=True)
        frappe.db.commit()
        return {'status':'success','message':_('Purchase receipt deleted')}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

# ==========================================
# ACTIVITY / TIMELINE
# ==========================================

@frappe.whitelist()
def get_order_activity(order_id):
    try:
        _check_admin_permission()
        if not order_id:
            return {'status':'error','message':_('Order ID required')}
        rows = []
        try:
            rows = frappe.get_all('Store Activity Log', filters={'reference_doctype':'Store Order','reference_name':order_id}, fields=['name','action','details','user','creation'], order_by='creation desc', limit_page_length=50)
        except Exception:
            rows = []
        return {'status':'success','data': rows}
    except Exception as e:
        return _safe_error(e, 'manager api error')

# ==========================================
# SECURITY / HEALTH CHECKS
# ==========================================

@frappe.whitelist()
def get_security_checks():
    try:
        _check_admin_permission()
        checks = []
        settings = frappe.get_single('Store Settings')
        # settings checks
        if not (settings.store_name or '').strip():
            checks.append({'level':'warning','title':'Store name missing','detail':'Set your store name in Settings.'})
        else:
            checks.append({'level':'ok','title':'Store name configured','detail':settings.store_name})
        if not (settings.currency or '').strip():
            checks.append({'level':'warning','title':'Currency missing','detail':'Set currency in Store Settings.'})
        else:
            checks.append({'level':'ok','title':'Currency configured','detail':f"{settings.currency} ({settings.currency_symbol or ''})"})
        pay_methods = []
        if getattr(settings,'allow_cod',0): pay_methods.append('COD')
        if getattr(settings,'allow_bank_transfer',0): pay_methods.append('Bank Transfer')
        if getattr(settings,'allow_manual_payment',0): pay_methods.append('Manual Payment')
        if getattr(settings,'allow_online_payment',0): pay_methods.append('Online Payment')
        if not pay_methods:
            checks.append({'level':'warning','title':'No payment method enabled','detail':'Enable at least one payment method.'})
        else:
            checks.append({'level':'ok','title':'Payment methods enabled','detail':', '.join(pay_methods)})
        if getattr(settings,'allow_guest_checkout',0):
            checks.append({'level':'info','title':'Guest checkout enabled','detail':'Customers can checkout without login.'})
        # users
        admin_users = frappe.get_all('Has Role', filters={'role':['in',['System Manager','Store Administrator']]}, pluck='parent')
        admin_users = len(set([u for u in admin_users if u not in ('Administrator','Guest')]))
        checks.append({'level':'info','title':'Admin users','detail':f'{admin_users} user(s) have admin/store-admin role.'})
        # errors
        err_24h = frappe.db.count('Error Log', filters={'creation': ['>=', frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-24)]})
        if int(err_24h or 0) > 0:
            checks.append({'level':'warning','title':'Runtime errors detected','detail':f'{int(err_24h)} error(s) in last 24 hours. Review Error Log.'})
        else:
            checks.append({'level':'ok','title':'No recent runtime errors','detail':'No errors in last 24 hours.'})
        # https hint
        host = frappe.local.site or ''
        if host.endswith('.localhost') or host.startswith('localhost'):
            checks.append({'level':'info','title':'Local/dev environment','detail':'Use HTTPS and production domain before go-live.'})
        return {'status':'success','data': checks}
    except Exception as e:
        return _safe_error(e, 'manager api error')

# ==========================================
# MY ACCOUNT
# ==========================================

@frappe.whitelist()
def get_my_account():
    try:
        _check_admin_permission()
        u = frappe.get_doc('User', frappe.session.user)
        return {'status':'success','data':{'name':u.name,'email':u.email or u.name,'full_name':u.full_name or '', 'first_name':u.first_name or '', 'last_name':u.last_name or '', 'phone':getattr(u,'phone','') or getattr(u,'mobile_no','') or ''}}
    except Exception as e:
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def update_my_account(full_name=None, phone=None):
    try:
        _check_admin_permission()
        u = frappe.get_doc('User', frappe.session.user)
        if full_name is not None:
            parts = str(full_name).strip().split(' ', 1)
            u.first_name = parts[0][:140] if parts and parts[0] else u.first_name
            u.last_name = parts[1][:140] if len(parts) > 1 else ''
        if phone is not None and hasattr(u, 'mobile_no'):
            u.mobile_no = str(phone).strip()
        if phone is not None and hasattr(u, 'phone'):
            u.phone = str(phone).strip()
        u.save(ignore_permissions=True)
        frappe.db.commit()
        return {'status':'success','message':_('Account updated'), 'data':{'full_name': u.full_name, 'email': u.email or u.name}}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def change_my_password(current_password, new_password):
    try:
        throttle(limit=10, seconds=60)
        _check_admin_permission()
        if not new_password or len(str(new_password)) < 8:
            return {'status':'error','message':_('Password must be at least 8 characters')}
        from frappe.utils.password import check_password, update_password
        try:
            check_password(frappe.session.user, current_password)
        except Exception:
            return {'status':'error','message':_('Current password is incorrect')}
        update_password(frappe.session.user, new_password)
        frappe.db.commit()
        return {'status':'success','message':_('Password updated')}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

# ==========================================
# SUPPLIERS
# ==========================================

@frappe.whitelist()
def get_suppliers(limit=100):
    try:
        _check_admin_permission()
        rows = frappe.get_all('Supplier', fields=['name','supplier_name','phone','email','notes','is_active','modified'], order_by='modified desc', limit_page_length=min(int(limit or 100),200))
        return {'status':'success','data': rows}
    except Exception as e:
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def save_supplier(name=None, supplier_name=None, phone=None, email=None, notes=None, is_active=1):
    try:
        _check_admin_permission()
        if not supplier_name:
            return {'status':'error','message':_('Supplier name is required')}
        if name and frappe.db.exists('Supplier', name):
            doc = frappe.get_doc('Supplier', name)
        else:
            doc = frappe.new_doc('Supplier')
            doc.supplier_name = supplier_name
        doc.phone = phone or ''
        doc.email = email or ''
        doc.notes = notes or ''
        doc.is_active = int(is_active or 0)
        doc.save(ignore_permissions=True)
        frappe.db.commit()
        return {'status':'success','message':_('Supplier saved'),'name':doc.name}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def delete_supplier(name):
    try:
        _check_admin_permission()
        if not name or not frappe.db.exists('Supplier', name):
            return {'status':'error','message':_('Supplier not found')}
        frappe.delete_doc('Supplier', name, ignore_permissions=True)
        frappe.db.commit()
        return {'status':'success','message':_('Supplier deleted')}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

# ==========================================
# SUPPORT TICKETS
# ==========================================

@frappe.whitelist()
def get_support_tickets(status=None, limit=100):
    try:
        _check_admin_permission()
        filters = {}
        if status and status != 'all':
            filters['status'] = status
        rows = frappe.get_all('Support Ticket', filters=filters, fields=['name','subject','customer_name','email','order_id','priority','status','message','creation','modified'], order_by='modified desc', limit_page_length=min(int(limit or 100),200))
        return {'status':'success','data': rows}
    except Exception as e:
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def save_support_ticket(name=None, subject=None, customer_name=None, email=None, order_id=None, priority='Medium', status='Open', message=None):
    try:
        _check_admin_permission()
        if not subject:
            return {'status':'error','message':_('Subject is required')}
        if name and frappe.db.exists('Support Ticket', name):
            doc = frappe.get_doc('Support Ticket', name)
        else:
            doc = frappe.new_doc('Support Ticket')
        doc.subject = subject
        doc.customer_name = customer_name or ''
        doc.email = email or ''
        doc.order_id = order_id or None
        doc.priority = priority or 'Medium'
        doc.status = status or 'Open'
        doc.message = message or ''
        doc.save(ignore_permissions=True)
        frappe.db.commit()
        return {'status':'success','message':_('Ticket saved'), 'name': doc.name}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

@frappe.whitelist(methods=['POST'])
def delete_support_ticket(name):
    try:
        _check_admin_permission()
        if not name or not frappe.db.exists('Support Ticket', name):
            return {'status':'error','message':_('Ticket not found')}
        frappe.delete_doc('Support Ticket', name, ignore_permissions=True)
        frappe.db.commit()
        return {'status':'success','message':_('Ticket deleted')}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, 'manager api error')

# ==========================================
# REVIEWS MODERATION
# ==========================================

@frappe.whitelist()
def get_admin_reviews(status=None, page=1, limit=50):
    """
    Returns product reviews for moderation (Pending, Approved, Rejected).
    """
    try:
        _check_admin_permission()

        page = int(page)
        limit = min(int(limit), 100)
        start = (page - 1) * limit

        filters = {}
        if status and status != "all":
            filters["status"] = status

        reviews = frappe.get_all(
            "Product Review",
            filters=filters,
            fields=[
                "name", "product", "customer_name", "customer_email",
                "rating", "status", "title", "review_text",
                "is_verified_buyer", "creation"
            ],
            order_by="creation desc",
            start=start,
            page_length=limit
        )

        # Attach product title for clarity
        for r in reviews:
            r["product_title"] = frappe.db.get_value("Product", r["product"], "title") or r["product"]

        total_count = frappe.db.count("Product Review", filters=filters)

        return {
            "status": "success",
            "data": reviews,
            "total_count": total_count,
            "page": page,
            "limit": limit
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def update_review_status(review_id, status):
    """
    Moderates a review: sets status to Approved, Rejected, or Pending.
    """
    try:
        _check_admin_permission()

        if not frappe.db.exists("Product Review", review_id):
            return {"status": "error", "message": _("Review not found")}

        valid_statuses = ["Pending", "Approved", "Rejected"]
        if status not in valid_statuses:
            return {"status": "error", "message": _("Invalid status: {0}").format(status)}

        frappe.db.set_value("Product Review", review_id, "status", status)
        frappe.db.commit()

        return {"status": "success", "message": _("Review marked as {0}").format(status)}
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def delete_review(review_id):
    """
    Deletes a review permanently.
    """
    try:
        _check_admin_permission()

        if not frappe.db.exists("Product Review", review_id):
            return {"status": "error", "message": _("Review not found")}

        frappe.delete_doc("Product Review", review_id, ignore_permissions=True)
        frappe.db.commit()

        return {"status": "success", "message": _("Review deleted successfully")}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist(methods=["POST"])
def save_review(name=None, rating=None, title=None, review_text=None, status=None, customer_name=None):
    """Edit a review (admin only)."""
    try:
        _check_admin_permission()
        if not name or not frappe.db.exists("Product Review", name):
            return {"status": "error", "message": _("Review not found")}
        doc = frappe.get_doc("Product Review", name)
        if rating is not None:
            doc.rating = max(1, min(5, int(float(rating or 5))))
        if title is not None:
            doc.title = (title or "").strip()
        if review_text is not None:
            doc.review_text = (review_text or "").strip()
        if status is not None:
            valid_statuses = ["Pending", "Approved", "Rejected"]
            if status not in valid_statuses:
                return {"status": "error", "message": _("Invalid status: {0}").format(status)}
            doc.status = status
        if customer_name is not None:
            doc.customer_name = (customer_name or "").strip() or doc.customer_name
        doc.save(ignore_permissions=True)
        frappe.db.commit()
        return {"status": "success", "message": _("Review saved"), "name": doc.name}
    except Exception as e:
        frappe.db.rollback()
        return _safe_error(e, "manager api error")

# ==========================================
# STORE SETTINGS MANAGEMENT
# ==========================================

@frappe.whitelist()
def get_admin_store_settings():
    """
    Returns store configuration parameters for editing in the Admin Dashboard.
    """
    try:
        _check_admin_permission()

        settings = frappe.get_single("Store Settings")
        return {
            "status": "success",
            "data": {
                "store_name": settings.store_name or "",
                "store_email": settings.store_email or "",
                "store_phone": settings.store_phone or "",
                "primary_domain": settings.primary_domain or "",
                "currency": settings.currency or "",
                "currency_symbol": settings.currency_symbol or "",
                "default_shipping_fee": float(settings.default_shipping_fee or 0),
                "free_shipping_threshold": float(settings.free_shipping_threshold or 0),
                "express_shipping_fee": float(settings.express_shipping_fee or 0),
                "tax_percentage": float(settings.tax_percentage or 0),
                "prices_include_tax": bool(settings.prices_include_tax),
                "allow_cod": bool(settings.allow_cod),
                "cod_label": settings.cod_label or "Cash on Delivery (COD)",
                "allow_bank_transfer": bool(getattr(settings, "allow_bank_transfer", 0)),
                "bank_transfer_label": getattr(settings, "bank_transfer_label", None) or "Bank Transfer",
                "bank_deposit_instructions": getattr(settings, "bank_deposit_instructions", None) or "",
                "allow_manual_payment": bool(getattr(settings, "allow_manual_payment", 0)),
                "manual_payment_label": getattr(settings, "manual_payment_label", None) or "Manual Payment",
                "manual_payment_instructions": getattr(settings, "manual_payment_instructions", None) or "",
                "allow_online_payment": bool(settings.allow_online_payment),
                "allow_guest_checkout": bool(settings.allow_guest_checkout),
                "minimum_order_amount": float(settings.minimum_order_amount or 0)
            }
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def save_admin_store_settings(store_name=None, store_email=None, store_phone=None,
                              primary_domain=None, currency=None, currency_symbol=None,
                              default_shipping_fee=None, free_shipping_threshold=None,
                              express_shipping_fee=None, tax_percentage=None,
                              prices_include_tax=None, allow_cod=None, cod_label=None,
                              allow_bank_transfer=None, bank_transfer_label=None, bank_deposit_instructions=None,
                              allow_manual_payment=None, manual_payment_label=None, manual_payment_instructions=None,
                              allow_guest_checkout=None, minimum_order_amount=None):
    """
    Updates the single DocType 'Store Settings' with the provided store parameters.
    """
    try:
        _check_admin_permission()

        settings = frappe.get_doc("Store Settings")

        if store_name is not None:
            settings.store_name = store_name.strip()
        if store_email is not None:
            settings.store_email = store_email.strip()
        if store_phone is not None:
            settings.store_phone = store_phone.strip()
        if primary_domain is not None:
            settings.primary_domain = primary_domain.strip()
        if currency is not None:
            settings.currency = currency.strip()
        if currency_symbol is not None:
            settings.currency_symbol = currency_symbol.strip()
        if default_shipping_fee is not None:
            settings.default_shipping_fee = float(default_shipping_fee)
        if free_shipping_threshold is not None:
            settings.free_shipping_threshold = float(free_shipping_threshold)
        if express_shipping_fee is not None:
            settings.express_shipping_fee = float(express_shipping_fee)
        if tax_percentage is not None:
            settings.tax_percentage = float(tax_percentage)
        if prices_include_tax is not None:
            settings.prices_include_tax = 1 if prices_include_tax in [1, True, "1", "true"] else 0
        if allow_cod is not None:
            settings.allow_cod = 1 if allow_cod in [1, True, "1", "true"] else 0
        if cod_label is not None:
            settings.cod_label = cod_label.strip()
        if allow_bank_transfer is not None:
            settings.allow_bank_transfer = 1 if allow_bank_transfer in [1, True, "1", "true"] else 0
        if bank_transfer_label is not None:
            settings.bank_transfer_label = bank_transfer_label.strip()
        if bank_deposit_instructions is not None:
            settings.bank_deposit_instructions = bank_deposit_instructions
        if allow_manual_payment is not None:
            settings.allow_manual_payment = 1 if allow_manual_payment in [1, True, "1", "true"] else 0
        if manual_payment_label is not None:
            settings.manual_payment_label = manual_payment_label.strip()
        if manual_payment_instructions is not None:
            settings.manual_payment_instructions = manual_payment_instructions
        if allow_guest_checkout is not None:
            settings.allow_guest_checkout = 1 if allow_guest_checkout in [1, True, "1", "true"] else 0
        if minimum_order_amount is not None:
            settings.minimum_order_amount = float(minimum_order_amount)

        settings.save(ignore_permissions=True)
        frappe.db.commit()
        try:
            frappe.publish_realtime("settings_updated", {})
        except Exception:
            frappe.log_error(title="manager: settings_updated realtime emit failed", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Store settings saved successfully"),
            "data": {
                "store_name": settings.store_name,
                "currency": settings.currency,
                "currency_symbol": settings.currency_symbol
            }
        }
    except Exception as e:
        return _safe_error(e, "manager api error")

# ---------------------------------------------------------------------------
# Content / CMS Pages (Shopify-like "Content" section)
# ---------------------------------------------------------------------------

@frappe.whitelist()
def get_admin_pages():
    """List CMS pages for the dashboard Content section."""
    _check_admin_permission()
    try:
        pages = frappe.get_all(
            "Store Page",
            fields=["name", "title", "route_slug", "is_published", "modified"],
            order_by="modified desc",
            limit_page_length=200,
        )
        return {"status": "success", "data": pages}
    except Exception as e:
        _safe_error(e, "get_admin_pages")


@frappe.whitelist(methods=["POST"])
def save_page(name=None, title=None, route_slug=None, content=None, is_published=1, meta_description=None):
    """Create or update a CMS page."""
    _check_admin_permission()
    try:
        if not title or not route_slug or not content:
            frappe.local.response["http_status_code"] = 400
            return {"status": "error", "message": "Title, URL slug, and content are required."}

        slug = str(route_slug).strip().lower().replace(" ", "-")
        if name and frappe.db.exists("Store Page", name):
            doc = frappe.get_doc("Store Page", name)
        else:
            doc = frappe.new_doc("Store Page")

        doc.title = str(title).strip()
        doc.route_slug = slug
        doc.content = content
        doc.is_published = 1 if str(is_published) in ("1", "true", "True") else 0
        if meta_description is not None:
            doc.meta_description = str(meta_description).strip()
        doc.save(ignore_permissions=True)
        frappe.db.commit()
        return {"status": "success", "data": {"name": doc.name}}
    except Exception as e:
        _safe_error(e, "save_page")


@frappe.whitelist(methods=["POST"])
def delete_page(name):
    """Delete a CMS page."""
    _check_admin_permission()
    try:
        if not name or not frappe.db.exists("Store Page", name):
            frappe.local.response["http_status_code"] = 404
            return {"status": "error", "message": "Page not found."}
        frappe.delete_doc("Store Page", name, ignore_permissions=True)
        frappe.db.commit()
        return {"status": "success", "message": "Page deleted."}
    except Exception as e:
        _safe_error(e, "delete_page")


# ==========================================
# PHASE 3: ABANDONED CART RECOVERY
# ==========================================

@frappe.whitelist()
def get_abandoned_carts(hours=24, limit=100):
    try:
        _check_admin_permission()
        hours = int(hours or 24)
        rows = frappe.db.sql("""
            select c.name, c.cart_id, c.customer, c.total, c.modified,
                   cu.customer_name, cu.email, cu.phone,
                   (select count(*) from `tabStore Cart Item` i where i.parent=c.name) as item_count
            from `tabStore Cart` c
            left join `tabStore Customer` cu on cu.name = c.customer
            where c.modified <= (now() - interval %s hour)
              and exists (select 1 from `tabStore Cart Item` i where i.parent=c.name)
            order by c.modified desc
            limit %s
        """, (hours, int(limit or 100)), as_dict=True)
        return {"status":"success","data": rows, "hours": hours}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist(methods=["POST"])
def send_abandoned_cart_reminders(hours=24, limit=50):
    try:
        _check_admin_permission()
        hours = int(hours or 24)
        rows = frappe.db.sql("""
            select c.name, c.cart_id, c.total, cu.customer_name, cu.email
            from `tabStore Cart` c
            left join `tabStore Customer` cu on cu.name = c.customer
            where c.modified <= (now() - interval %s hour)
              and cu.email is not null and cu.email != ''
              and exists (select 1 from `tabStore Cart Item` i where i.parent=c.name)
            order by c.modified desc
            limit %s
        """, (hours, int(limit or 50)), as_dict=True)
        sent = []
        for r in rows:
            try:
                subject = _("You left items in your cart")
                msg = f"<p>Hi {frappe.utils.escape_html(r.customer_name or 'there')},</p><p>You still have items in your cart. Complete your order before they sell out.</p><p><b>Cart total:</b> {r.total}</p>"
                frappe.sendmail(recipients=[r.email], subject=subject, message=msg, now=True)
                sent.append(r.email)
            except Exception:
                frappe.log_error(title="manager: cart reminder email failed", message=frappe.get_traceback())
        frappe.db.commit()
        return {"status":"success","sent_count": len(sent), "sent": sent}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist()
def get_low_stock_products(limit=50):
    try:
        _check_admin_permission()
        settings = frappe.get_single("Store Settings")
        threshold = int(getattr(settings, "low_stock_threshold", 5) or 5)
        rows = frappe.get_all(
            "Product",
            filters={"track_inventory": 1, "is_active": 1, "stock_quantity": ["<=", threshold]},
            fields=["name","title","sku","stock_quantity","price","cost_price"],
            order_by="stock_quantity asc",
            limit_page_length=int(limit or 50),
        )
        return {"status":"success","data": rows, "threshold": threshold}
    except Exception as e:
        return _safe_error(e, "manager api error")
