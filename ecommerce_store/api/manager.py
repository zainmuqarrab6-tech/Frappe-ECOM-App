import frappe
from frappe import _
from ecommerce_store.api.rate_limit_utils import throttle
from frappe.sessions import get_csrf_token, get_expiry_in_seconds
from frappe.utils.password import update_password
from frappe.utils import now_datetime, get_datetime
import secrets

GENERIC_ERROR = _("An unexpected error occurred. Please try again.")
ADMIN_VERIFICATION_EXPIRY_HOURS = 24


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

        # The SPA lives on another origin (Vite preview) and runs behind a
        # proxy, so it cannot read the CSRF token from the desk HTML. Expose
        # it as a readable cookie; the client mirrors it in the
        # X-Frappe-CSRF-Token header for authenticated POSTs.
        try:
            frappe.local.cookie_manager.set_cookie(
                "csrf_token",
                get_csrf_token(),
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

        # Issue/reuse per-site API token so Merchant Portal stays authenticated
        # even if another Frappe tab (e.g. Desk on :8000) overwrites the `sid` cookie.
        auth_token = None
        try:
            u_doc = frappe.get_doc("User", user)
            api_key = u_doc.api_key
            api_secret = None
            if api_key:
                try:
                    api_secret = u_doc.get_password("api_secret")
                except Exception:
                    api_secret = None
            if not api_key or not api_secret:
                api_key = frappe.generate_hash(length=15)
                api_secret = frappe.generate_hash(length=15)
                u_doc.api_key = api_key
                u_doc.api_secret = api_secret
                u_doc.save(ignore_permissions=True)
                frappe.db.commit()
            auth_token = f"{api_key}:{api_secret}"
        except Exception:
            frappe.log_error(title="admin_login token generation", message=frappe.get_traceback())

        return {
            "status": "success",
            "message": _("Welcome back! Manager authenticated."),
            "data": {
                "user": user,
                "full_name": frappe.db.get_value("User", user, "full_name") or user,
                "role": "Store Administrator",
                "session_id": frappe.session.sid,
                "auth_token": auth_token,
            }
        }
    except frappe.AuthenticationError:
        return {"status": "error", "message": _("Incorrect username or password.")}
    except Exception as e:
        return _safe_error(e, "manager api error")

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

@frappe.whitelist(allow_guest=True)
def admin_signup(full_name, email, password, phone=None, frontend_url=None, **kwargs):
    """
    Registers a new store administrator request.
    Creates disabled Frappe User and dispatches email verification link.
    Security: does NOT return verification token/URL in API response.
    """
    try:
        throttle(10, 3600)
        full_name = (full_name or "").strip()
        email = (email or "").strip().lower()
        password = (password or "").strip()

        if not full_name or not email or not password:
            return {"status": "error", "message": _("Full Name, Email and Password are required.")}

        if len(password) < 8:
            return {"status": "error", "message": _("Password must be at least 8 characters long.")}

        _ensure_admin_verification_table()

        # Check existing user
        if frappe.db.exists("User", email):
            roles = frappe.get_roles(email)
            if "System Manager" in roles:
                return {
                    "status": "error",
                    "message": _("An administrator account with this email already exists. Please log in.")
                }
            update_password(email, password)
        else:
            user = frappe.get_doc({
                "doctype": "User",
                "email": email,
                "first_name": full_name,
                "enabled": 0,
                "user_type": "System User",
                "send_welcome_email": 0
            })
            user.insert(ignore_permissions=True)
            update_password(email, password)

        token = secrets.token_urlsafe(32)
        now = now_datetime()
        expires_at = frappe.utils.add_to_date(now, hours=ADMIN_VERIFICATION_EXPIRY_HOURS)

        frappe.db.sql("""
            INSERT INTO `tabAdmin Verification` (email, token, full_name, created_at, expires_at, verified)
            VALUES (%s, %s, %s, %s, %s, 0)
            ON DUPLICATE KEY UPDATE token=%s, full_name=%s, created_at=%s, expires_at=%s, verified=0
        """, (email, token, full_name, now, expires_at, token, full_name, now, expires_at))
        frappe.db.commit()

        # Build verification URL from trusted origin only
        base_url = None
        candidate = (frontend_url or "").strip().rstrip("/")
        if _is_allowed_frontend_url(candidate):
            base_url = candidate
        else:
            origin = (frappe.get_request_header("Origin") or "").strip().rstrip("/")
            referer = (frappe.get_request_header("Referer") or "").strip()
            if _is_allowed_frontend_url(origin):
                base_url = origin
            elif referer:
                from urllib.parse import urlparse
                parsed = urlparse(referer)
                ref_origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
                if _is_allowed_frontend_url(ref_origin):
                    base_url = ref_origin

        if not base_url:
            base_url = (frappe.conf.get("frontend_url") or frappe.utils.get_url()).strip().rstrip("/")

        verification_url = f"{base_url}/#verify-admin?token={token}"

        subject = _("Verify your Store Administrator Account")
        email_html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 24px; border: 1px solid #e2e8f0; border-radius: 12px; background: #ffffff;">
            <div style="padding: 8px 0; color: #334155;">
                <p style="font-size: 16px;">Hello <strong>{frappe.utils.escape_html(full_name)}</strong>,</p>
                <p>An administrator registration request was submitted for this email.</p>
                <p>Click the button below to verify and activate your administrator access. This link expires in {ADMIN_VERIFICATION_EXPIRY_HOURS} hours.</p>
                <div style="text-align: center; margin: 30px 0;">
                    <a href="{verification_url}" style="background-color: #4f46e5; color: #ffffff; padding: 14px 28px; text-decoration: none; border-radius: 8px; font-weight: bold; font-size: 15px; display: inline-block;">
                        Verify &amp; Activate Administrator Account
                    </a>
                </div>
                <p style="font-size: 12px; color: #64748b; word-break: break-all;">{verification_url}</p>
            </div>
        </div>
        """
        try:
            frappe.sendmail(
                recipients=[email],
                subject=subject,
                message=email_html,
                now=True
            )
        except Exception:
            frappe.log_error(title="admin_signup sendmail error", message=frappe.get_traceback())
            return {"status": "error", "message": _("Unable to send verification email right now. Please try again later.")}

        return {
            "status": "success",
            "message": _("Registration successful! A verification email has been sent to {0}. Please verify to activate administrator access.").format(email),
            "data": {
                "email": email,
                "full_name": full_name
            }
        }
    except Exception:
        return _safe_error(None, "admin_signup error")

@frappe.whitelist(allow_guest=True)
def verify_admin_email(token):
    """
    Verifies token, enables Frappe User, assigns System Manager role.
    Token must be unverified and unexpired.
    """
    try:
        throttle(20, 3600)
        token = (token or "").strip()
        if not token:
            return {"status": "error", "message": _("Verification token is required.")}

        _ensure_admin_verification_table()
        records = frappe.db.sql("""
            SELECT email, full_name, verified, expires_at
            FROM `tabAdmin Verification`
            WHERE token = %s
            LIMIT 1
        """, (token,), as_dict=True)

        if not records:
            return {"status": "error", "message": _("Invalid or expired verification token.")}

        rec = records[0]
        if int(rec.get("verified") or 0) == 1:
            return {"status": "error", "message": _("This verification link has already been used.")}

        expires_at = rec.get("expires_at")
        if expires_at and get_datetime(expires_at) < now_datetime():
            return {"status": "error", "message": _("Verification token has expired. Please sign up again.")}

        email = rec["email"]
        full_name = rec["full_name"]

        if not frappe.db.exists("User", email):
            return {"status": "error", "message": _("User account not found for this verification.")}

        user = frappe.get_doc("User", email)
        user.enabled = 1
        user.save(ignore_permissions=True)

        user.add_roles("System Manager")

        if not frappe.db.exists("Store Customer", {"email": email}):
            cust = frappe.get_doc({
                "doctype": "Store Customer",
                "customer_name": full_name or user.first_name,
                "email": email,
                "user": user.name
            })
            cust.insert(ignore_permissions=True)

        frappe.db.sql("""
            UPDATE `tabAdmin Verification`
            SET verified = 1, token = CONCAT('used_', UNIX_TIMESTAMP(), '_', SHA2(RAND(), 128))
            WHERE email = %s
        """, (email,))
        frappe.db.commit()

        return {
            "status": "success",
            "message": _("Administrator account verified successfully. You can now log in."),
            "data": {
                "email": email,
                "full_name": full_name or user.first_name,
                "verified": True
            }
        }
    except Exception:
        return _safe_error(None, "verify_admin_email error")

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
def update_order_status(order_id, status, tracking_courier=None, tracking_number=None):
    """
    Updates order status and courier tracking info. If status becomes Cancelled, restores stock.
    """
    try:
        _check_admin_permission()

        if not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}

        order = frappe.get_doc("Store Order", order_id)
        valid_statuses = ["Pending", "Confirmed", "Shipped", "Delivered", "Cancelled"]
        if status not in valid_statuses:
            return {"status": "error", "message": _("Invalid order status: {0}").format(status)}

        if status == "Cancelled" and order.order_status != "Cancelled":
            order.cancel_order("Cancelled by Store Manager via Custom Dashboard")
        else:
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
            pass

        return {
            "status": "success",
            "message": _("Order {0} status updated to {1}").format(order_id, status),
            "order_status": order.order_status
        }
    except Exception as e:
        return _safe_error(e, "manager api error")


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
            pass
        return {"status": "success", "message": _("Order {0} deleted").format(order_id)}
    except Exception as e:
        return _safe_error(e, "manager api error")


@frappe.whitelist()
def update_order_payment_status(order_id, payment_status):
    """Updates payment status for an order."""
    try:
        _check_admin_permission()
        if not frappe.db.exists("Store Order", order_id):
            return {"status": "error", "message": _("Order not found")}
        valid = ["Unpaid", "Paid", "Failed", "Refunded"]
        if payment_status not in valid:
            return {"status": "error", "message": _("Invalid payment status: {0}").format(payment_status)}
        frappe.db.set_value("Store Order", order_id, "payment_status", payment_status, update_modified=True)
        frappe.db.commit()
        try:
            frappe.publish_realtime("orders_updated", {"type": "payment_updated", "order_id": order_id, "payment_status": payment_status})
        except Exception:
            pass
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
            pass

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
            pass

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
            pass

        return {
            "status": "success",
            "message": _("Stock updated"),
            "stock_quantity": prod.stock_quantity
        }
    except Exception as e:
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
            fields=["name", "category_name", "route_slug", "category_image", "is_active", "sort_order", "description"],
            order_by="sort_order asc, category_name asc"
        )

        for cat in categories:
            cat["product_count"] = frappe.db.count("Product", {"category": cat["route_slug"]})

        return {"status": "success", "data": categories}
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def save_category(category_name, route_slug=None, description=None, category_image=None, is_active=1, sort_order=0):
    """
    Creates or updates a product category.
    """
    try:
        _check_admin_permission()

        category_name = (category_name or "").strip()
        if not category_name:
            return {"status": "error", "message": _("Category name is required")}

        if not route_slug:
            route_slug = frappe.scrub(category_name).replace("_", "-")

        if frappe.db.exists("Product Category", route_slug):
            cat = frappe.get_doc("Product Category", route_slug)
            cat.category_name = category_name
            if description is not None:
                cat.description = description
            if category_image is not None:
                cat.category_image = category_image
            cat.is_active = int(is_active)
            cat.sort_order = int(sort_order or 0)
            cat.save(ignore_permissions=True)
            action = "updated"
        else:
            cat = frappe.get_doc({
                "doctype": "Product Category",
                "category_name": category_name,
                "route_slug": route_slug,
                "description": description or "",
                "category_image": category_image or "",
                "is_active": int(is_active),
                "sort_order": int(sort_order or 0)
            })
            cat.insert(ignore_permissions=True)
            action = "created"

        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "category"})
        except Exception:
            pass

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
            pass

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
                "name", "coupon_code", "discount_type", "discount_value",
                "is_active", "min_order_amount", "max_discount_amount",
                "valid_from", "valid_upto", "usage_limit", "times_used", "description"
            ],
            order_by="creation desc"
        )

        return {"status": "success", "data": coupons}
    except Exception as e:
        return _safe_error(e, "manager api error")

@frappe.whitelist()
def save_coupon(coupon_code, discount_type="Percentage", discount_value=0,
                min_order_amount=0, max_discount_amount=0, valid_from=None,
                valid_upto=None, usage_limit=0, is_active=1, description=None):
    """
    Creates or updates a promotional discount coupon.
    """
    try:
        _check_admin_permission()

        code = (coupon_code or "").strip().upper()
        if not code:
            return {"status": "error", "message": _("Coupon code is required")}

        val = float(discount_value or 0)
        if val <= 0:
            return {"status": "error", "message": _("Discount value must be greater than zero")}

        if frappe.db.exists("Store Coupon", code):
            coupon = frappe.get_doc("Store Coupon", code)
            coupon.discount_type = discount_type
            coupon.discount_value = val
            coupon.min_order_amount = float(min_order_amount or 0)
            coupon.max_discount_amount = float(max_discount_amount or 0)
            if valid_from:
                coupon.valid_from = valid_from
            if valid_upto:
                coupon.valid_upto = valid_upto
            coupon.usage_limit = int(usage_limit or 0)
            coupon.is_active = int(is_active)
            if description is not None:
                coupon.description = description
            coupon.save(ignore_permissions=True)
            action = "updated"
        else:
            coupon = frappe.get_doc({
                "doctype": "Store Coupon",
                "coupon_code": code,
                "discount_type": discount_type,
                "discount_value": val,
                "min_order_amount": float(min_order_amount or 0),
                "max_discount_amount": float(max_discount_amount or 0),
                "valid_from": valid_from or None,
                "valid_upto": valid_upto or None,
                "usage_limit": int(usage_limit or 0),
                "times_used": 0,
                "is_active": int(is_active),
                "description": description or ""
            })
            coupon.insert(ignore_permissions=True)
            action = "created"

        frappe.db.commit()
        try:
            frappe.publish_realtime("catalog_updated", {"type": "coupon"})
        except Exception:
            pass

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
            pass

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
            pass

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
