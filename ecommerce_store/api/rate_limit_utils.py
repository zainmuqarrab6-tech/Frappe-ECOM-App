"""
Tiny, version-proof rate limiter.

Key includes endpoint + client IP (+ optional identity) so anonymous/guest
traffic is not globally shared as one "Guest" bucket.
"""

import time

import frappe
from frappe import _


def _client_ip():
    try:
        req = getattr(frappe.local, "request", None)
        if not req:
            return "noip"
        # trust X-Forwarded-For from local reverse proxy
        fwd = (req.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd or (getattr(req, "remote_addr", None) or "noip")
    except Exception:
        return "noip"


def throttle(limit, seconds, key=None, identity=None):
    """Allow at most `limit` calls per `seconds` window for this endpoint+ip(+identity)."""
    try:
        limit = int(limit or 0)
        seconds = int(seconds or 0)
        if limit <= 0 or seconds <= 0:
            return

        form_dict = getattr(frappe.local, "form_dict", None) or {}
        endpoint = key or form_dict.get("cmd") or "api"
        ip = _client_ip()
        ident = (identity or form_dict.get("email") or form_dict.get("usr") or "").strip().lower()
        user = getattr(frappe.session, "user", "Guest") or "Guest"
        # For logged-in users keep per-user; for guests use ip+identity.
        bucket = user if user != "Guest" else f"guest:{ip}:{ident}"

        window = int(time.time() // seconds)
        cache_key = f"throttle:{endpoint}:{bucket}:{window}"

        count = int(frappe.cache.get_value(cache_key) or 0) + 1
        frappe.cache.set_value(cache_key, count, expires_in_sec=seconds + 1)

        if count > limit:
            frappe.throw(_("Too many requests. Please wait a moment and try again."), frappe.TooManyRequestsError)
    except frappe.TooManyRequestsError:
        raise
    except Exception as e:
        frappe.log_error(
            title="rate limit throttle error",
            message=f"throttle() failed: {str(e)} — cache may be misconfigured"
        )
