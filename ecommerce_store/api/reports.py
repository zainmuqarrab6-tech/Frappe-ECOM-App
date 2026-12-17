"""
Layer 9 — Reporting & Analytics
"""
import frappe
from frappe import _
from frappe.utils import flt


def _check_admin():
    if "System Manager" not in frappe.get_roles() and "Store Administrator" not in frappe.get_roles() and "Administrator" not in frappe.get_roles():
        frappe.throw(_("Not permitted"), frappe.PermissionError)


@frappe.whitelist()
def daily_sales_summary(date_from=None, date_to=None):
    _check_admin()
    conditions = ["docstatus < 2"]
    params = []
    if date_from:
        conditions.append("date(order_date) >= %s"); params.append(date_from)
    if date_to:
        conditions.append("date(order_date) <= %s"); params.append(date_to)
    where = " and ".join(conditions)
    rows = frappe.db.sql(f"""
        select date(order_date) as day,
            count(*) as orders,
            sum(case when order_status not in ('Cancelled','Returned','RTO') then grand_total else 0 end) as revenue,
            sum(case when order_status in ('Cancelled','Returned','RTO') then 1 else 0 end) as failed_orders,
            sum(case when payment_status='Paid' then grand_total else 0 end) as collected
        from `tabStore Order`
        where {where}
        group by date(order_date)
        order by day desc
        limit 90
    """, params, as_dict=True)
    return {"status": "success", "data": rows}


@frappe.whitelist()
def courier_performance_report(date_from=None, date_to=None):
    _check_admin()
    conditions = ["docstatus < 2", "tracking_courier is not null", "tracking_courier != ''"]
    params = []
    if date_from:
        conditions.append("date(order_date) >= %s"); params.append(date_from)
    if date_to:
        conditions.append("date(order_date) <= %s"); params.append(date_to)
    where = " and ".join(conditions)
    rows = frappe.db.sql(f"""
        select
            tracking_courier as courier,
            count(*) as total_shipments,
            sum(case when order_status='Delivered' then 1 else 0 end) as delivered,
            sum(case when order_status='RTO' then 1 else 0 end) as rto,
            sum(case when order_status='Returned' then 1 else 0 end) as returned,
            sum(case when order_status in ('Shipped','Packed','Processing','Confirmed','Pending') then 1 else 0 end) as in_transit,
            sum(case when payment_status='Paid' then grand_total else 0 end) as collected_amount
        from `tabStore Order`
        where {where}
        group by tracking_courier
        order by total_shipments desc
    """, params, as_dict=True)
    for r in rows:
        total = flt(r.total_shipments)
        r["delivery_rate"] = round((flt(r.delivered) / total * 100), 2) if total else 0
        r["rto_rate"] = round((flt(r.rto) / total * 100), 2) if total else 0
    return {"status": "success", "data": rows}


@frappe.whitelist()
def dead_stock_report(days_threshold=60, limit=100):
    _check_admin()
    days = int(days_threshold or 60)
    rows = frappe.db.sql("""
        select
            p.name, p.title, p.sku, p.stock_quantity, p.price, p.cost_price,
            p.modified as last_updated,
            datediff(curdate(), date(coalesce(p.modified, p.creation))) as days_since_update
        from `tabProduct` p
        where coalesce(p.track_inventory,0)=1
          and coalesce(p.stock_quantity,0) > 0
          and datediff(curdate(), date(coalesce(p.modified, p.creation))) >= %s
        order by p.stock_quantity desc
        limit %s
    """, (days, int(limit or 100)), as_dict=True)
    for r in rows:
        r["stock_value"] = flt(r.stock_quantity) * flt(r.cost_price or r.price or 0)
    return {"status": "success", "data": rows, "days_threshold": days}
