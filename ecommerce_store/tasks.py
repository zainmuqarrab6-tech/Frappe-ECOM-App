import frappe
from frappe.utils import now_datetime


def daily_low_stock_alert():
    """Send low-stock summary to store admin email (if configured)."""
    try:
        settings = frappe.get_single("Store Settings")
        threshold = int(getattr(settings, "low_stock_threshold", 5) or 5)
        recipient = getattr(settings, "store_email", None) or getattr(settings, "notification_email", None)
        if not recipient:
            return
        rows = frappe.get_all(
            "Product",
            filters={"track_inventory": 1, "is_active": 1, "stock_quantity": ["<=", threshold]},
            fields=["name", "title", "sku", "stock_quantity"],
            limit_page_length=50,
        )
        if not rows:
            return
        lines = "".join([f"<li>{frappe.utils.escape_html(r.title or r.name)} (SKU: {frappe.utils.escape_html(r.sku or '-')}) - stock: {r.stock_quantity}</li>" for r in rows])
        frappe.sendmail(
            recipients=[recipient],
            subject=f"Low stock alert ({len(rows)} products)",
            message=f"<p>These products are at or below stock threshold ({threshold}):</p><ul>{lines}</ul>",
            now=True,
        )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "daily_low_stock_alert failed")


def hourly_abandoned_cart_reminders():
    """Send abandoned cart reminders (safe limit)."""
    try:
        rows = frappe.db.sql("""
            select c.name, c.total, cu.customer_name, cu.email
            from `tabStore Cart` c
            left join `tabStore Customer` cu on cu.name = c.customer
            where c.modified <= (now() - interval 24 hour)
              and cu.email is not null and cu.email != ''
              and exists (select 1 from `tabStore Cart Item` i where i.parent=c.name)
            order by c.modified desc
            limit 20
        """, as_dict=True)
        for r in rows:
            try:
                msg = f"<p>Hi {frappe.utils.escape_html(r.customer_name or 'there')},</p><p>You still have items in your cart. Complete your order before they sell out.</p>"
                frappe.sendmail(recipients=[r.email], subject="You left items in your cart", message=msg, now=True)
            except Exception:
                frappe.log_error(title="tasks: cart reminder email failed", message=frappe.get_traceback())
    except Exception:
        frappe.log_error(frappe.get_traceback(), "hourly_abandoned_cart_reminders failed")


def purge_expired_unverified_accounts():
    """Delete expired unverified platform signup accounts (up to 100 per run)."""
    try:
        from ecommerce_store.api.platform import _purge_expired_unverified_account
        _purge_expired_unverified_account()
    except Exception:
        frappe.log_error(frappe.get_traceback(), "purge_expired_unverified_accounts failed")
