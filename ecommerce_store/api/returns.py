"""
Layer 6 — Returns, Refunds & Exchange (RMA)
"""
import frappe
from frappe import _
from frappe.utils import nowdate


def _check_admin():
    if "System Manager" not in frappe.get_roles() and "Store Administrator" not in frappe.get_roles() and "Administrator" not in frappe.get_roles():
        frappe.throw(_("Not permitted"), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def create_return_request(order, reason=None, refund_amount=None, restock=0):
    _check_admin()
    if not order or not frappe.db.exists("Store Order", order):
        return {"status": "error", "message": _("Order not found")}
    o = frappe.get_doc("Store Order", order)
    doc = frappe.get_doc({
        "doctype": "Return Request",
        "order": o.name,
        "customer_name": o.customer_name,
        "reason": reason or "",
        "status": "Requested",
        "refund_status": "Pending",
        "refund_amount": float(refund_amount or o.grand_total or 0),
        "restock": 1 if str(restock) in ("1", "true", "True") else 0,
    })
    doc.insert(ignore_permissions=True)
    frappe.db.commit()
    return {"status": "success", "data": doc.as_dict(), "name": doc.name}


@frappe.whitelist()
def get_return_requests(status=None, limit_start=0, limit_page_length=50):
    _check_admin()
    filters = {}
    if status:
        filters["status"] = status
    rows = frappe.get_all(
        "Return Request",
        filters=filters,
        fields=["name", "order", "customer_name", "reason", "status", "refund_status", "refund_amount", "restock", "restocked", "refund_reference", "refund_date", "creation", "modified"],
        order_by="modified desc",
        limit_start=int(limit_start or 0),
        limit_page_length=int(limit_page_length or 50),
    )
    return {"status": "success", "data": rows}


@frappe.whitelist(methods=["POST"])
def update_return_status(name, status, notes=None, refund_status=None, refund_amount=None, refund_reference=None, restock=None):
    _check_admin()
    if not name or not frappe.db.exists("Return Request", name):
        return {"status": "error", "message": _("Return request not found")}
    allowed = {"Requested", "Approved", "Received", "QC Passed", "QC Failed", "Refunded", "Replaced", "Closed", "Rejected"}
    if status not in allowed:
        return {"status": "error", "message": _("Invalid status")}
    doc = frappe.get_doc("Return Request", name)
    prev = doc.status
    doc.status = status
    if notes is not None:
        doc.notes = notes
    if refund_status is not None:
        doc.refund_status = refund_status
    if refund_amount is not None:
        doc.refund_amount = float(refund_amount or 0)
    if refund_reference is not None:
        doc.refund_reference = refund_reference
    if restock is not None:
        doc.restock = 1 if str(restock) in ("1", "true", "True") else 0

    # QC Passed + restock => restock order items once
    if status == "QC Passed" and int(doc.restock or 0) == 1 and int(doc.restocked or 0) == 0:
        _restock_return_order(doc.order)
        doc.restocked = 1

    # Refunded => mark refund info
    if status == "Refunded":
        doc.refund_status = "Refunded"
        if not doc.refund_date:
            doc.refund_date = nowdate()
        # also mark order payment as refunded when fully refunded
        if doc.order and frappe.db.exists("Store Order", doc.order):
            try:
                order = frappe.get_doc("Store Order", doc.order)
                if float(doc.refund_amount or 0) >= float(order.grand_total or 0):
                    order.payment_status = "Refunded"
                    order.save(ignore_permissions=True)
            except Exception:
                frappe.log_error(title="returns: update order refund status failed", message=frappe.get_traceback())

    doc.save(ignore_permissions=True)
    doc.add_comment("Comment", f"Status: {prev} -> {status}")
    frappe.db.commit()
    return {"status": "success", "data": doc.as_dict()}


def _restock_return_order(order_name):
    if not order_name or not frappe.db.exists("Store Order", order_name):
        return
    order = frappe.get_doc("Store Order", order_name)
    for item in (order.items or []):
        if not item.product or not frappe.db.exists("Product", item.product):
            continue
        prod = frappe.get_doc("Product", item.product)
        if not getattr(prod, "track_inventory", 0):
            continue
        qty = int(item.quantity or 1)
        restored = False
        if getattr(prod, "has_variants", 0) and getattr(prod, "variants", None):
            for v in prod.variants:
                if (item.sku and v.sku == item.sku) or (item.attributes_summary and v.title == item.attributes_summary):
                    v.stock_quantity = int(v.stock_quantity or 0) + qty
                    restored = True
                    break
        if not restored:
            prod.stock_quantity = int(prod.stock_quantity or 0) + qty
        prod.is_in_stock = 1
        prod.save(ignore_permissions=True)
