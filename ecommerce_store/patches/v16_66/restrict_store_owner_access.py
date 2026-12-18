"""
Security patch: store owners must not have Desk access or System Manager.

Runs on every site during migrate:
- Control site: platform accounts keep the Store Owner marker (Hub Manager uses
  it to find accounts without a store), but lose System Manager and API keys.
- Tenant sites: owner accounts are reduced to Store Administrator only.
"""

import frappe


def execute():
    for role_name in ("Store Administrator", "Store Owner"):
        if frappe.db.exists("Role", role_name):
            frappe.db.set_value("Role", role_name, "desk_access", 0, update_modified=False)

    if not frappe.db.exists("Role", "Store Administrator"):
        frappe.get_doc({"doctype": "Role", "role_name": "Store Administrator", "desk_access": 0}).insert(
            ignore_permissions=True
        )

    control_site = (
        frappe.conf.get("platform_control_site")
        or frappe.conf.get("default_site")
        or frappe.local.site
    )
    is_control = frappe.local.site == control_site
    owner_role = "Store Owner" if is_control else "Store Administrator"

    owners = frappe.db.sql(
        """
        SELECT DISTINCT h.parent
        FROM `tabHas Role` h
        WHERE h.parenttype = 'User'
          AND h.role = %s
          AND h.parent NOT IN ('Administrator', 'Guest')
        """,
        (owner_role,),
        pluck=True,
    )

    for email in owners:
        if not frappe.db.exists("User", email):
            continue

        user = frappe.get_doc("User", email)

        if is_control:
            # Keep Store Owner so Hub Manager can list accounts without stores.
            frappe.db.sql(
                """
                DELETE FROM `tabHas Role`
                WHERE parent = %s AND parenttype = 'User' AND role = 'System Manager'
                """,
                (email,),
            )
        else:
            # Tenant owner: exactly one role, no Desk-wide powers.
            user.set("roles", [{"role": "Store Administrator"}])

        # Old admin_login stored permanent API keys in the browser. They are no
        # longer used; remove them for owner accounts.
        user.api_key = None
        user.api_secret = None
        try:
            user.save(ignore_permissions=True)
        except Exception:
            frappe.log_error(title="could not harden owner account", message=frappe.get_traceback())
