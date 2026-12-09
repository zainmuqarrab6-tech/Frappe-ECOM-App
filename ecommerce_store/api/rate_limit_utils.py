"""
Tiny, version-proof rate limiter.

Older Frappe versions exposed `frappe.local.rate_limiter` for ad-hoc limits.
Newer versions removed it in favour of the `@rate_limit` decorator, which does
not fit calls that happen deep inside an endpoint. This helper keeps the same
"limit N calls per X seconds" behaviour using the shared cache, and - very
importantly - never raises because of an internal rate-limiter problem.
"""

import time

import frappe
from frappe import _


def throttle(limit, seconds, key=None):
    """Allow at most `limit` calls per `seconds` window for this user+endpoint."""
    try:
        limit = int(limit or 0)
        seconds = int(seconds or 0)
        if limit <= 0 or seconds <= 0:
            return

        form_dict = getattr(frappe.local, "form_dict", None) or {}
        endpoint = key or form_dict.get("cmd") or "api"
        user = getattr(frappe.session, "user", "Guest") or "Guest"

        window = int(time.time() // seconds)
        cache_key = f"throttle:{endpoint}:{user}:{window}"

        count = int(frappe.cache.get_value(cache_key) or 0) + 1
        frappe.cache.set_value(cache_key, count, expires_in_sec=seconds + 1)

        if count > limit:
            frappe.throw(_("Too many requests. Please wait a moment and try again."), frappe.TooManyRequestsError)
    except frappe.TooManyRequestsError:
        raise
    except Exception as e:
        # A broken cache must never take a store API down,
        # but we log so ops can notice if rate limiting silently stops working.
        frappe.log_error(
            title="rate limit throttle error",
            message=f"throttle() failed: {str(e)} — cache may be misconfigured"
        )
