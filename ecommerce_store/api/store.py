import frappe
from frappe import _
from ecommerce_store.api.rate_limit_utils import throttle

@frappe.whitelist(allow_guest=True)
def get_store_settings():
    """
    Returns public store settings (currency, store name, shipping policy, etc.)
    for frontend initial setup/context.
    """
    try:
        settings = frappe.get_single("Store Settings")
        return {
            "status": "success",
            "data": {
                "store_name": settings.store_name or "",
                "store_email": settings.store_email or "",
                "store_phone": settings.store_phone or "",
                "currency": settings.currency or "",
                "currency_symbol": settings.currency_symbol or "",
                "default_shipping_fee": float(settings.default_shipping_fee or 0),
                "free_shipping_threshold": float(settings.free_shipping_threshold or 0),
                "tax_percentage": float(settings.tax_percentage or 0),
                "allow_guest_checkout": bool(settings.allow_guest_checkout),
                "allow_cod": bool(settings.allow_cod),
                "cod_label": settings.cod_label or "Cash on Delivery (COD)",
                "allow_bank_transfer": bool(getattr(settings, "allow_bank_transfer", 0)),
                "bank_transfer_label": getattr(settings, "bank_transfer_label", None) or "Bank Transfer",
                "bank_deposit_instructions": getattr(settings, "bank_deposit_instructions", None) or "",
                "allow_manual_payment": bool(getattr(settings, "allow_manual_payment", 0)),
                "manual_payment_label": getattr(settings, "manual_payment_label", None) or "Manual Payment",
                "manual_payment_instructions": getattr(settings, "manual_payment_instructions", None) or "",
                "allow_online_payment": bool(settings.allow_online_payment)
            }
        }
    except Exception:
        frappe.log_error(title="api error", message=frappe.get_traceback())
        return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}

@frappe.whitelist(allow_guest=True, methods=["POST"])
def track_visit(path=None, referrer=None, visitor_key=None):
    '''Record a storefront visit (public, lightweight).'''
    try:
        throttle(limit=60, seconds=60)
        ua = (frappe.get_request_header('User-Agent') or '')[:300]
        frappe.get_doc({
            "doctype": "Store Visit",
            "path": (path or "/")[:200],
            "referrer": (referrer or "")[:200],
            "user_agent": ua,
            "visitor_key": (visitor_key or "")[:100],
        }).insert(ignore_permissions=True)
        frappe.db.commit()
        return {"status": "success"}
    except Exception:
        # Never break storefront for analytics
        return {"status": "ok"}


@frappe.whitelist()
def get_shopify_dashboard_data():
    """
    Returns real-time Shopify-style store metrics, action items, and recent orders.
    """
    try:
        if frappe.session.user == "Guest":
            frappe.throw(_("Authentication required."), frappe.PermissionError)
        roles = frappe.get_roles()
        if "System Manager" not in roles and "Store Administrator" not in roles and frappe.session.user != "Administrator":
            frappe.throw(_("Unauthorized: Administrator permissions required."), frappe.PermissionError)
        settings = frappe.get_single("Store Settings")
        currency_symbol = settings.currency_symbol or ""
        currency = settings.currency or ""

        # Sales & Orders count (non-cancelled)
        sales_data = frappe.db.sql("""
            SELECT COALESCE(SUM(grand_total), 0) as total_sales, COUNT(name) as total_orders
            FROM `tabStore Order`
            WHERE order_status != 'Cancelled'
        """, as_dict=True)[0]

        total_sales = float(sales_data.total_sales or 0)
        total_orders = int(sales_data.total_orders or 0)

        # Unfulfilled / Pending Orders
        pending_orders = frappe.db.count("Store Order", {"order_status": "Pending"})

        # Active Products
        active_products = frappe.db.count("Product", {"is_active": 1})

        # Low Stock Alerts
        low_stock_products = frappe.db.count("Product", {"track_inventory": 1, "stock_quantity": ["<=", 5]})

        # Total Customers
        total_customers = frappe.db.count("Store Customer")

        # 5 Recent Orders
        recent_orders = frappe.get_all(
            "Store Order",
            fields=["name", "customer_name", "order_date", "order_status", "payment_status", "grand_total"],
            order_by="creation desc",
            limit=5
        )

        return {
            "status": "success",
            "data": {
                "store_name": settings.store_name or "",
                "currency_symbol": currency_symbol,
                "currency": currency,
                "total_sales": total_sales,
                "total_orders": total_orders,
                "pending_orders": pending_orders,
                "active_products": active_products,
                "low_stock_products": low_stock_products,
                "total_customers": total_customers,
                "recent_orders": recent_orders
            }
        }
    except Exception:
        frappe.log_error(title="get_shopify_dashboard_data error", message=frappe.get_traceback())
        return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}

@frappe.whitelist(allow_guest=True)
def check_health():
    """
    Simple API health check endpoint.
    """
    return {
        "status": "online",
        "message": "Ecommerce Store API is up and running smoothly!",
        "version": "1.0.0"
    }


def publish_store_event(doc, method=None):
    """Emit realtime events on Store DocType changes so Desk & frontends stay live."""
    try:
        dt = getattr(doc, "doctype", "")
        name = getattr(doc, "name", "")
        payload = {"doctype": dt, "name": name, "action": method or "update"}
        frappe.publish_realtime("ecommerce_store_updated", payload, after_commit=True)
        if dt == "Store Order":
            frappe.publish_realtime("orders_updated", payload, after_commit=True)
        elif dt in ("Product", "Product Category", "Store Coupon", "Product Review", "Store Customer"):
            frappe.publish_realtime("catalog_updated", payload, after_commit=True)
        elif dt in ("Store Settings", "Store Theme Settings"):
            frappe.publish_realtime("settings_updated", payload, after_commit=True)
    except Exception:
        frappe.log_error(title="store: doc event realtime emit failed", message=frappe.get_traceback())
