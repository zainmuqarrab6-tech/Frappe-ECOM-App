"""
Platform (SaaS control-plane) API
=================================

This module is the "front desk" of the whole platform. It is the piece that
makes the Shopify-style journey work:

    sign up (account only)  ->  create store  ->  log out  ->  log in  ->  store opens

Why does it live on the *control site*?
Frappe multi-site keeps every store in its own database. There is no single
"platform user" table, so this module acts as the receptionist that:

1. Creates the platform account (a normal Frappe User on the control site).
2. Looks across all store databases to find which stores belong to an email.
3. Checks the password against the right database, so a login can never open
   somebody else's store.

Analogy: think of a hotel. Each store is a separate room (database). The
reception desk (this file) holds the guest list and hands you the key to the
room that belongs to you - you never need to know the room number yourself.
"""

import json
import os
import re
import secrets

import pymysql
import frappe
from frappe import _
from ecommerce_store.api.rate_limit_utils import throttle
from frappe.utils.password import check_password, passlibctx, update_password
from frappe.utils import now_datetime, get_datetime, add_to_date

STORE_APP = "ecommerce_store"
STORE_OWNER_ROLE = "Store Owner"

# A user is considered a real store manager only if they have one of these.
# Fresh platform accounts get only "Store Owner", so they are NOT listed as
# a store until they actually create one.
STORE_ADMIN_ROLES = {"System Manager", "Store Administrator"}

GENERIC_AUTH_ERROR = _("Email or password is incorrect.")


# ---------------------------------------------------------------------------
# Small filesystem / database helpers
# ---------------------------------------------------------------------------

def _bench_path():
    """Absolute path of the frappe-bench folder (works even if the bench moved)."""
    try:
        from frappe.utils import get_bench_path
        path = get_bench_path()
        if path and os.path.isdir(path):
            return path
    except Exception:
        pass
    # Fallback: walk up from this file (apps/ecommerce_store/ecommerce_store/api)
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


def _sites_path():
    return os.path.join(_bench_path(), "sites")


def _control_site():
    """Which site is the platform control panel (the one you log in to first)."""
    return (
        frappe.conf.get("platform_control_site")
        or frappe.conf.get("default_site")
        or frappe.local.site
    )


def _iter_store_sites():
    """
    Yield (site_name, site_config) for every site that has this ecommerce app.

    This replaces a central "stores" table: the filesystem is the source of
    truth, so existing stores are discovered automatically.
    """
    sites_dir = _sites_path()
    if not os.path.isdir(sites_dir):
        return

    for item in sorted(os.listdir(sites_dir)):
        config_path = os.path.join(sites_dir, item, "site_config.json")
        if not os.path.isfile(config_path):
            continue
        try:
            with open(config_path, "r") as f:
                config = json.load(f)
        except Exception:
            continue

        installed = config.get("installed_apps") or []
        if STORE_APP in installed and config.get("db_name"):
            yield item, config


def _connect(config):
    """Open a short-lived, read-only style connection to a store database."""
    return pymysql.connect(
        host=config.get("db_host") or "127.0.0.1",
        port=int(config.get("db_port") or 3306),
        user=config.get("db_user"),
        password=config.get("db_password"),
        database=config.get("db_name"),
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def _site_user(config, email):
    """
    Look up a user in one store database.

    Returns a dict with: name, full_name, enabled, user_type, roles, password_hash
    or None when the user does not exist there.
    """
    conn = None
    try:
        conn = _connect(config)
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT name, full_name, enabled, user_type FROM `tabUser` WHERE name = %s LIMIT 1",
                (email,),
            )
            user = cursor.fetchone()
            if not user:
                return None

            cursor.execute(
                """
                SELECT password FROM `__Auth`
                WHERE doctype = 'User' AND name = %s AND fieldname = 'password' AND encrypted = 0
                LIMIT 1
                """,
                (email,),
            )
            auth_row = cursor.fetchone()
            user["password_hash"] = auth_row.get("password") if auth_row else None

            cursor.execute(
                "SELECT role FROM `tabHas Role` WHERE parent = %s AND parenttype = 'User'",
                (email,),
            )
            user["roles"] = {row["role"] for row in cursor.fetchall()}
            return user
    except Exception:
        frappe.log_error(title=f"platform: cannot read user from {config.get('db_name')}")
        return None
    finally:
        if conn:
            conn.close()


def _store_label(config, fallback):
    """Human friendly store name (e.g. 'FlexiFit') taken from Store Settings."""
    conn = None
    try:
        conn = _connect(config)
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT value FROM `tabSingles`
                WHERE doctype = 'Store Settings' AND field = 'store_name'
                LIMIT 1
                """
            )
            row = cursor.fetchone()
            value = (row or {}).get("value")
            return value.strip() if value else fallback
    except Exception:
        return fallback
    finally:
        if conn:
            conn.close()


def _subdomain_from_site(site_name):
    return str(site_name).split(".")[0]


def _user_stores(email):
    """
    Every store where this email is an active admin.

    We deliberately require an admin role so a brand-new platform account
    (role: Store Owner, no store yet) does not accidentally "own" the control
    site itself.
    """
    stores = []
    for site_name, config in _iter_store_sites():
        user = _site_user(config, email)
        if not user:
            continue
        if not int(user.get("enabled") or 0):
            continue
        if user.get("user_type") != "System User":
            continue
        if not (user.get("roles") or set()) & STORE_ADMIN_ROLES:
            continue

        subdomain = _subdomain_from_site(site_name)
        stores.append(
            {
                "site_name": site_name,
                "subdomain": subdomain,
                "store_name": _store_label(config, subdomain),
            }
        )
    return stores


# ---------------------------------------------------------------------------
# Password verification across the platform
# ---------------------------------------------------------------------------

def _verify_locally(email, password):
    """Check credentials on the current (control) site without creating a session."""
    if not frappe.db.exists("User", email):
        return False

    user = frappe.get_doc("User", email)
    if not int(user.enabled or 0) or user.user_type != "System User":
        return False

    try:
        check_password(email, password)
        return True
    except frappe.AuthenticationError:
        return False
    except Exception:
        frappe.log_error(title="platform: local password check failed")
        return False


def _verify_on_store(config, email, password):
    """Check the same password against a tenant database's stored hash."""
    user = _site_user(config, email)
    if not user or user.get("password_hash") is None:
        return False
    try:
        return bool(passlibctx.verify(password, user["password_hash"]))
    except Exception:
        return False


def _authenticate(email, password):
    """
    Return (ok, full_name) after verifying password on any site that owns it.

    Order matters:
    1. control site (new Shopify-style accounts)
    2. every store site (legacy accounts created before this feature existed)
    """
    if _verify_locally(email, password):
        full_name = frappe.db.get_value("User", email, "full_name") or email
        return True, full_name

    for site_name, config in _iter_store_sites():
        if site_name == frappe.local.site:
            continue
        user = _site_user(config, email)
        if not user or not int(user.get("enabled") or 0):
            continue
        if user.get("user_type") != "System User":
            continue
        if _verify_on_store(config, email, password):
            return True, user.get("full_name") or email

    return False, None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

@frappe.whitelist(allow_guest=True)
def register_account(full_name, email, password, frontend_url=None):
    """
    Step 1 of the Shopify journey: create an account (disabled until email
    verified). A verification email is sent; the account is activated only
    after the user clicks the link. No store is created here.
    """
    try:
        throttle(10, 3600)

        full_name = (full_name or "").strip()
        email = (email or "").strip().lower()
        password = (password or "").strip()

        if not full_name or not email or not password:
            return {"status": "error", "message": _("Name, email and password are required.")}

        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            return {"status": "error", "message": _("Please enter a valid email address.")}

        if len(password) < 8:
            return {"status": "error", "message": _("Password must be at least 8 characters.")}

        # Reuse the admin verification table.
        from ecommerce_store.api.manager import _ensure_admin_verification_table
        _ensure_admin_verification_table()

        # Ensure the Store Owner role exists BEFORE assigning it to a new user,
        # otherwise user creation can fail on a fresh control site.
        if not frappe.db.exists("Role", STORE_OWNER_ROLE):
            role = frappe.get_doc({"doctype": "Role", "role_name": STORE_OWNER_ROLE, "desk_access": 1})
            role.insert(ignore_permissions=True)
            frappe.db.commit()

        if frappe.db.exists("User", email):
            existing = frappe.get_doc("User", email)
            roles = frappe.get_roles(email)
            if "System Manager" in roles or "Store Owner" in roles:
                # Already registered; just refresh password and re-send verification.
                update_password(email, password)
            else:
                return {
                    "status": "error",
                    "message": _("This email is already used by another account."),
                }
        else:
            user = frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": full_name,
                    "enabled": 0,
                    "user_type": "System User",
                    "send_welcome_email": 0,
                    "roles": [{"role": STORE_OWNER_ROLE}],
                }
            )
            user.insert(ignore_permissions=True)
            update_password(email, password)

        token = secrets.token_urlsafe(32)
        now = now_datetime()
        expires_at = add_to_date(now, hours=24)

        frappe.db.sql("""
            INSERT INTO `tabAdmin Verification` (email, token, full_name, created_at, expires_at, verified)
            VALUES (%s, %s, %s, %s, %s, 0)
            ON DUPLICATE KEY UPDATE token=%s, full_name=%s, created_at=%s, expires_at=%s, verified=0
        """, (email, token, full_name, now, expires_at, token, full_name, now, expires_at))
        frappe.db.commit()

        # Build verification URL from a trusted origin only.
        # Never trust an arbitrary `frontend_url`; it is used inside an email
        # link, so an attacker-controlled value would be a phishing vector.
        from ecommerce_store.api.manager import _is_allowed_frontend_url

        base_url = None
        candidate = (frontend_url or "").strip().rstrip("/")
        if candidate and _is_allowed_frontend_url(candidate):
            base_url = candidate
        else:
            origin = (frappe.get_request_header("Origin") or "").strip().rstrip("/")
            if origin and _is_allowed_frontend_url(origin):
                base_url = origin
            else:
                base_url = (
                    frappe.conf.get("frontend_url")
                    or frappe.utils.get_url()
                ).strip().rstrip("/")

        verification_url = f"{base_url}/?verify_platform={token}"

        subject = _("Verify your account")
        email_html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 24px; border: 1px solid #e2e8f0; border-radius: 12px; background: #ffffff;">
            <div style="padding: 8px 0; color: #334155;">
                <p style="font-size: 16px;">Hello <strong>{frappe.utils.escape_html(full_name)}</strong>,</p>
                <p>Thanks for signing up. Please verify your email to activate your account.</p>
                <p>This link expires in 24 hours.</p>
                <div style="text-align: center; margin: 30px 0;">
                    <a href="{verification_url}" style="background-color: #4f46e5; color: #ffffff; padding: 14px 28px; text-decoration: none; border-radius: 8px; font-weight: bold; font-size: 15px; display: inline-block;">
                        Verify Email
                    </a>
                </div>
                <p style="font-size: 12px; color: #64748b; word-break: break-all;">{verification_url}</p>
            </div>
        </div>
        """
        try:
            frappe.sendmail(recipients=[email], subject=subject, message=email_html, now=True)
        except Exception:
            frappe.log_error(title="platform register_account sendmail error", message=frappe.get_traceback())
            return {"status": "error", "message": _("Unable to send verification email right now. Please try again later.")}

        return {
            "status": "success",
            "message": _("Registration successful! A verification email has been sent to {0}. Please verify to activate your account.").format(email),
            "data": {"email": email, "full_name": full_name, "verified": False},
        }
    except Exception:
        frappe.log_error(title="platform register_account failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("Could not create account. Please try again.")}


@frappe.whitelist(allow_guest=True)
def verify_email(token):
    """Activates a platform account after email verification."""
    try:
        throttle(20, 3600)
        token = (token or "").strip()
        if not token:
            return {"status": "error", "message": _("Verification token is required.")}

        from ecommerce_store.api.manager import _ensure_admin_verification_table
        _ensure_admin_verification_table()

        records = frappe.db.sql("""
            SELECT email, full_name, verified, expires_at
            FROM `tabAdmin Verification`
            WHERE token = %s
            LIMIT 1
        """, (token,), as_dict=True)

        if not records:
            return {"status": "error", "message": _("Invalid or expired verification token.")}

        rec = records[0]
        if int(rec.get("verified") or 0) == 1:
            return {"status": "error", "message": _("This verification link has already been used.")}

        expires_at = rec.get("expires_at")
        if expires_at and get_datetime(expires_at) < now_datetime():
            return {"status": "error", "message": _("Verification token has expired. Please sign up again.")}

        email = rec["email"]
        full_name = rec["full_name"]

        if not frappe.db.exists("User", email):
            return {"status": "error", "message": _("User account not found for this verification.")}

        frappe.db.set_value("User", email, "enabled", 1, update_modified=False)
        frappe.db.sql("UPDATE `tabAdmin Verification` SET verified=1 WHERE token=%s", (token,))
        frappe.db.commit()

        return {"status": "success", "message": _("Email verified. Your account is now active. You can log in."), "data": {"email": email, "full_name": full_name}}
    except Exception:
        frappe.log_error(title="platform verify_email failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("Could not verify email. Please try again.")}


@frappe.whitelist(allow_guest=True)
def login(usr, pwd):
    """
    Step 3: log in with email + password only.

    No store name is needed from the user. We find the stores that belong to
    this email and return them; the frontend then opens the right one.
    """
    try:
        throttle(15, 60)

        email = (usr or "").strip().lower()
        password = (pwd or "").strip()
        if not email or not password:
            return {"status": "error", "message": _("Email and password are required.")}

        if frappe.db.exists("User", email):
            if not int(frappe.db.get_value("User", email, "enabled") or 0):
                return {"status": "error", "message": _("Please verify your email before logging in.")}

        ok, full_name = _authenticate(email, password)
        if not ok:
            # Same message for "wrong password" and "no account" so attackers
            # cannot discover which emails are registered.
            return {"status": "error", "message": GENERIC_AUTH_ERROR}

        stores = _user_stores(email)
        return {
            "status": "success",
            "message": _("Login successful."),
            "data": {
                "user": email,
                "full_name": full_name or email,
                "stores": stores,
                "needs_store": len(stores) == 0,
            },
        }
    except Exception:
        frappe.log_error(title="platform login failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}


@frappe.whitelist(allow_guest=True)
def create_store(store_name, subdomain, admin_email, admin_password, admin_full_name=None):
    """
    Step 2: create a store for an existing account.

    Because this is a cross-site action we re-verify the password instead of
    trusting a session cookie (the cookie belongs to whichever store database
    was used last).
    """
    try:
        throttle(5, 3600)

        email = (admin_email or "").strip().lower()
        password = (admin_password or "").strip()

        if frappe.db.exists("User", email) and not int(frappe.db.get_value("User", email, "enabled") or 0):
            return {"status": "error", "message": _("Please verify your email before creating a store.")}

        ok, full_name = _authenticate(email, password)
        if not ok:
            return {"status": "error", "message": GENERIC_AUTH_ERROR}

        # Reuse the existing, battle-tested provisioning routine.
        from ecommerce_store.api.provisioner import _provision_store

        result = _provision_store(
            store_name=(store_name or "").strip(),
            subdomain=subdomain,
            admin_email=email,
            admin_password=password,
            admin_full_name=(admin_full_name or full_name or store_name or "").strip(),
        )

        if result.get("status") != "success":
            return result

        return {
            "status": "success",
            "message": result.get("message"),
            "data": {
                "store": result.get("data"),
                "stores": _user_stores(email),
            },
        }
    except Exception:
        frappe.log_error(title="platform create_store failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("Could not create store. Please try again.")}
