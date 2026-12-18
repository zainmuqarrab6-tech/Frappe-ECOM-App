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

        # Minimal request context for Session
        frappe.local.form_dict = frappe._dict()
        frappe.local.request = type('R', (), {'path': '/', 'method': 'POST', 'headers': {}, 'cookies': {}})()
        frappe.set_user(user)
        from frappe.sessions import Session
        session_obj = Session(user=user, resume=False)
        session_obj.start()
        frappe.db.commit()
        sid = session_obj.sid
        print(json.dumps({"sid": sid, "user": user, "full_name": doc.full_name or user}))
    finally:
        frappe.destroy()


if __name__ == "__main__":
    main()
