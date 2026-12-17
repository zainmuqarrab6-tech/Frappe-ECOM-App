"""
Layer 7 — Accounting & Finance (COD Reconciliation / Profit)
"""
import frappe
from frappe import _
from frappe.utils import flt


def _check_admin():
    if "System Manager" not in frappe.get_roles() and "Store Administrator" not in frappe.get_roles() and "Administrator" not in frappe.get_roles():
        frappe.throw(_("Not permitted"), frappe.PermissionError)


def _normalize_rows(rows):
    if isinstance(rows, str):
        import json
        rows = json.loads(rows)
    return rows or []


@frappe.whitelist(methods=["POST"])
def reconcile_cod_preview(rows):
    # rows: [{order_id, tracking_number, amount, courier_status, reference}]
    _check_admin()
    rows = _normalize_rows(rows)
    result = []
    for r in rows:
        order_id = (r.get("order_id") or r.get("order") or "").strip()
        tracking = (r.get("tracking_number") or r.get("tracking") or "").strip()
        amount = flt(r.get("amount"))
        match = None
        if order_id and frappe.db.exists("Store Order", order_id):
            match = frappe.get_doc("Store Order", order_id)
        elif tracking:
            name = frappe.db.get_value("Store Order", {"tracking_number": tracking}, "name")
            if name:
                match = frappe.get_doc("Store Order", name)
        if not match:
            result.append({**r, "match_status": "not_found", "matched_order": None})
            continue
        diff = flt(match.grand_total) - amount if amount else 0
        result.append({
            **r,
            "match_status": "matched",
            "matched_order": match.name,
            "order_total": flt(match.grand_total),
            "amount_diff": diff,
            "order_payment_status": match.payment_status,
            "order_status": match.order_status,
        })
    return {"status": "success", "data": result}


@frappe.whitelist(methods=["POST"])
def apply_cod_reconciliation(rows, mark_paid=1):
    # Mark matched COD rows as Paid and store reference.
    _check_admin()
    rows = _normalize_rows(rows)
    updated = []
    for r in rows:
        order_name = (r.get("matched_order") or r.get("order_id") or r.get("order") or "").strip()
        tracking = (r.get("tracking_number") or r.get("tracking") or "").strip()
        if not order_name and tracking:
            order_name = frappe.db.get_value("Store Order", {"tracking_number": tracking}, "name")
        if not order_name or not frappe.db.exists("Store Order", order_name):
            continue
        order = frappe.get_doc("Store Order", order_name)
        if str(mark_paid) in ("1", "true", "True"):
            order.payment_status = "Paid"
            if not order.payment_method:
                order.payment_method = "Cash on Delivery"
            ref = (r.get("reference") or r.get("sheet_reference") or "").strip()
            if ref:
                order.payment_reference = ref
            order.payment_received_via = (r.get("courier") or order.tracking_courier or "COD Reconciliation")
            order.save(ignore_permissions=True)
            updated.append(order.name)
    frappe.db.commit()
    return {"status": "success", "updated": updated, "count": len(updated)}


@frappe.whitelist()
def profit_loss_report(date_from=None, date_to=None):
    # Basic profit/loss per SKU: revenue - (cost * qty) - shipping share.
    _check_admin()
    conditions = ["o.docstatus < 2", "o.order_status not in ('Cancelled','Returned','RTO')"]
    params = []
    if date_from:
        conditions.append("date(o.order_date) >= %s")
        params.append(date_from)
    if date_to:
        conditions.append("date(o.order_date) <= %s")
        params.append(date_to)
    where = " and ".join(conditions)
    rows = frappe.db.sql(f"""
        select
            i.product as product,
            i.product_name as product_name,
            i.sku as sku,
            sum(i.quantity) as qty_sold,
            sum(i.total) as revenue,
            avg(coalesce(p.cost_price, 0)) as avg_cost
        from `tabStore Order Item` i
        inner join `tabStore Order` o on o.name = i.parent
        left join `tabProduct` p on p.name = i.product
        where {where}
        group by i.product, i.product_name, i.sku
        order by revenue desc
    """, params, as_dict=True)

    total_revenue = 0
    total_cost = 0
    for r in rows:
        cost = flt(r.avg_cost) * flt(r.qty_sold)
        r["cost"] = cost
        r["profit"] = flt(r.revenue) - cost
        r["margin_pct"] = round((r["profit"] / flt(r.revenue) * 100), 2) if flt(r.revenue) else 0
        total_revenue += flt(r.revenue)
        total_cost += cost

    return {
        "status": "success",
        "data": rows,
        "summary": {
            "total_revenue": total_revenue,
            "total_cost": total_cost,
            "gross_profit": total_revenue - total_cost,
            "margin_pct": round(((total_revenue - total_cost) / total_revenue * 100), 2) if total_revenue else 0,
        }
    }
