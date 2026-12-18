"""
Update one user's password on a tenant site without exposing it in argv.

Used by Hub Manager. The new password arrives on stdin as JSON and is applied
in a fresh Frappe process for the target site.
"""

import json
import sys


def main():
    payload = json.loads(sys.stdin.read() or "{}")
    sites_path = payload["sites_path"]
    site_name = payload["site_name"]
    user = payload["user"]
    new_password = payload["new_password"]

    import frappe
    from frappe.utils.password import update_password

    frappe.init(site=site_name, sites_path=sites_path, force=True)
    try:
        frappe.connect()
        if not frappe.db.exists("User", user):
            raise ValueError(f"User {user} does not exist on {site_name}")
        update_password(user, new_password)
        frappe.db.commit()
    finally:
        frappe.destroy()


if __name__ == "__main__":
    main()
