"""
Create a tenant session without password (server-side trusted flow).

Used by gateway after control-site identity/ownership is verified.
Input JSON on stdin: {"site_name": "...", "user": "email@example.com"}
Output JSON on stdout: {"sid": "...", "full_name": "...", "user": "..."}
"""
import json
import os
import sys


def main():
    payload = json.loads(sys.stdin.read() or "{}")
    site_name = payload["site_name"]
    user = (payload.get("user") or "").strip().lower()
    sites_path = payload.get("sites_path") or os.getcwd()

    import frappe
    frappe.init(site=site_name, sites_path=sites_path)
    frappe.connect()
    try:
        if not frappe.db.exists("User", user):
            raise RuntimeError("User not found on store")
        doc = frappe.get_doc("User", user)
        if not int(doc.enabled or 0):
            raise RuntimeError("User disabled")
        frappe.local.login_manager.login_as(user)
        frappe.local.session_obj.db_insert()
        frappe.db.commit()
        sid = frappe.session.sid
        print(json.dumps({"sid": sid, "user": user, "full_name": doc.full_name or user}))
    finally:
        frappe.destroy()


if __name__ == "__main__":
    main()
