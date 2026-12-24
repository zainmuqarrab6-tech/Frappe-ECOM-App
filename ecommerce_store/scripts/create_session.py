"""
Create a tenant session without password (server-side trusted flow).

Used by gateway after control-site identity/ownership is verified.

Two modes:
  * one-shot (default): JSON on stdin -> one JSON result on stdout.
      Input:  {"site_name": "...", "user": "email@example.com", "sites_path": "..."}
      Output: {"sid": "...", "full_name": "...", "user": "..."}
  * --serve: long-running helper. Reads one JSON request per line on stdin and
      writes one JSON response per line on stdout:
      Input:  {"id": 1, "site_name": "...", "user": "...", "sites_path": "..."}
      Output: {"id": 1, "ok": true, "sid": "...", ...} or {"id": 1, "ok": false, "error": "..."}
    Frappe is imported once, so each store open skips the ~1s Python/Frappe boot.
"""
import json
import os
import sys


def create_session(site_name, user, sites_path):
    import frappe

    user = (user or "").strip().lower()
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
        return {"sid": session_obj.sid, "user": user, "full_name": doc.full_name or user}
    finally:
        frappe.destroy()


def main():
    payload = json.loads(sys.stdin.read() or "{}")
    result = create_session(
        payload["site_name"],
        payload.get("user"),
        payload.get("sites_path") or os.getcwd(),
    )
    print(json.dumps(result))


def serve():
    # Keep the protocol channel clean: anything Frappe prints goes to stderr.
    out = sys.stdout
    sys.stdout = sys.stderr
    import frappe  # noqa: F401  (warm import once)

    out.write(json.dumps({"ready": True}) + "\n")
    out.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            result = create_session(
                req["site_name"],
                req.get("user"),
                req.get("sites_path") or os.getcwd(),
            )
            resp = {"id": req_id, "ok": True, **result}
        except Exception as e:  # report per request, keep serving
            resp = {"id": req_id, "ok": False, "error": str(e)[:300]}
        out.write(json.dumps(resp) + "\n")
        out.flush()


if __name__ == "__main__":
    if "--serve" in sys.argv[1:]:
        serve()
    else:
        main()
