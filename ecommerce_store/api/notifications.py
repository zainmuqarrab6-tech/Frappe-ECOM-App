"""
Phase 3 — Notifications (Email / WhatsApp link / SMS-ready)
"""
import frappe
from frappe import _
from urllib.parse import quote


def _check_admin():
    if "System Manager" not in frappe.get_roles() and "Store Administrator" not in frappe.get_roles() and "Administrator" not in frappe.get_roles():
        frappe.throw(_("Not permitted"), frappe.PermissionError)


def _order_message(order, event="status_update"):
    name = order.customer_name or "Customer"
    oid = order.name
    status = order.order_status or ""
    total = order.grand_total or 0
    tracking = f" Tracking: {order.tracking_courier or ''} {order.tracking_number or ''}".strip()
    if event == "confirmed":
        return f"Hi {name}, your order {oid} has been confirmed. Total: {total}.{(' ' + tracking) if tracking.strip()!='Tracking:' else ''}"
    if event == "shipped":
        return f"Hi {name}, your order {oid} has been shipped.{(' ' + tracking) if tracking.strip()!='Tracking:' else ''}"
    if event == "delivered":
        return f"Hi {name}, your order {oid} has been delivered. Thank you for shopping with us."
    return f"Hi {name}, your order {oid} status is now: {status}. Total: {total}.{(' ' + tracking) if tracking.strip()!='Tracking:' else ''}"


@frappe.whitelist()
def get_order_notification(order_id, event="status_update"):
    _check_admin()
    if not order_id or not frappe.db.exists("Store Order", order_id):
        return {"status": "error", "message": _("Order not found")}
    order = frappe.get_doc("Store Order", order_id)
    msg = _order_message(order, event=event)
    phone = (order.customer_phone or "").replace("+", "").replace(" ", "").replace("-", "")
    wa_link = f"https://wa.me/{phone}?text={quote(msg)}" if phone else ""
    return {"status": "success", "data": {"message": msg, "whatsapp_link": wa_link, "email": order.customer_email, "phone": order.customer_phone}}


@frappe.whitelist(methods=["POST"])
def send_order_status_email(order_id, event="status_update"):
    _check_admin()
    if not order_id or not frappe.db.exists("Store Order", order_id):
        return {"status": "error", "message": _("Order not found")}
    order = frappe.get_doc("Store Order", order_id)
    if not order.customer_email:
        return {"status": "error", "message": _("Customer email not found")}
    msg = _order_message(order, event=event)
    frappe.sendmail(recipients=[order.customer_email], subject=f"Order {order.name} update", message=f"<p>{frappe.utils.escape_html(msg)}</p>", now=True)
    return {"status": "success", "message": _("Email sent")}
