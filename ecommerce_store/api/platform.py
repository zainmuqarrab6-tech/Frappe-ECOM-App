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
PLATFORM_OTP_MINUTES = 15

# A user is considered a real store manager only if they have one of these.
# Fresh platform accounts get only "Store Owner", so they are NOT listed as
# a store until they actually create one.
# Tenant owners are Store Administrator only. "System Manager" is Desk-wide
# power and must never be granted to a store owner.
STORE_ADMIN_ROLES = {"Store Administrator"}

GENERIC_AUTH_ERROR = _("Email or password is incorrect.")


# ---------------------------------------------------------------------------
# Platform account access model (control site)
# ---------------------------------------------------------------------------

def _ensure_store_owner_role_no_desk():
    """The control-site Store Owner role must never grant Desk access."""
    if not frappe.db.exists("Role", STORE_OWNER_ROLE):
        role = frappe.get_doc({"doctype": "Role", "role_name": STORE_OWNER_ROLE, "desk_access": 0})
        role.insert(ignore_permissions=True)
    elif frappe.db.get_value("Role", STORE_OWNER_ROLE, "desk_access"):
        frappe.db.set_value("Role", STORE_OWNER_ROLE, "desk_access", 0, update_modified=False)
    frappe.db.commit()


def _enforce_minimal_platform_access(email):
    """
    Keep platform signup accounts as Website Users (no Desk access).

    Only downgrade accounts whose sole meaningful role is Store Owner; a user
    explicitly granted a desk-access role (e.g. System Manager) is untouched.
    """
    _ensure_store_owner_role_no_desk()
    if not frappe.db.exists("User", email):
        return
    assigned_roles = frappe.get_all(
        "Has Role",
        filters={"parent": email, "parenttype": "User"},
        pluck="role",
    )
    if STORE_OWNER_ROLE not in assigned_roles:
        return
    desk_roles = frappe.get_all(
        "Role",
        filters={"name": ["in", assigned_roles], "desk_access": 1},
        pluck="name",
    )
    if desk_roles:
        return
    if frappe.db.get_value("User", email, "user_type") != "Website User":
        frappe.db.set_value("User", email, "user_type", "Website User", update_modified=False)
        frappe.clear_cache(user=email)


PENDING_ACCOUNT_MAX_DAYS = 7


def _purge_stale_unverified_account(email=None, days=PENDING_ACCOUNT_MAX_DAYS):
    """
    Delete unverified accounts that were neither verified nor logged into for `days`.

    An expired 15-minute OTP does NOT delete the account (the user can log in
    to get a fresh code); only long-abandoned pending accounts are purged.
    Cleanup runs lazily on signup/verify/resend/login because the Frappe
    scheduler is paused on this deployment. Enabled accounts and accounts
    owning a store are never deleted.
    """
    from ecommerce_store.api.manager import _ensure_admin_verification_table
    try:
        _ensure_admin_verification_table()
        cutoff = add_to_date(now_datetime(), days=-days)
        # The 7-day inactivity clock resets whenever a fresh OTP is sent
        # (signup, resend, or login on a pending account).
        where = "u.enabled = 0 AND COALESCE(v.verified, 0) = 0 AND COALESCE(v.created_at, u.creation) < %s"
        params = [cutoff]
        if email:
            where += " AND u.name = %s"
            params.append((email or "").strip().lower())
        rows = frappe.db.sql(
            f"""
            SELECT u.name AS email FROM `tabUser` u
            INNER JOIN `tabAdmin Verification` v ON v.email = u.name
            WHERE {where}
            LIMIT 100
            """,
            params,
            as_dict=True,
        )
    except Exception:
        frappe.log_error(title="platform: read stale unverified accounts failed", message=frappe.get_traceback())
        return 0

    purged = 0
    for row in rows:
        addr = (row.get("email") or "").strip().lower()
        if not addr:
            continue
        if not frappe.db.exists("User", addr):
            frappe.db.sql("DELETE FROM `tabAdmin Verification` WHERE email=%s", (addr,))
            continue
        if int(frappe.db.get_value("User", addr, "enabled") or 0):
            continue
        try:
            _ensure_registry_table()
            owns_store = bool(
                frappe.db.sql("SELECT 1 FROM `tabStore Registry` WHERE owner_email=%s LIMIT 1", (addr,))
            )
        except Exception:
            frappe.log_error(title="platform: registry check during purge failed", message=frappe.get_traceback())
            owns_store = True  # fail safe: never delete if ownership is unknown
        if owns_store:
            continue
        try:
            frappe.delete_doc("User", addr, ignore_permissions=True, force=1)
            frappe.db.sql("DELETE FROM `tabAdmin Verification` WHERE email=%s", (addr,))
            frappe.db.commit()
            purged += 1
        except Exception:
            frappe.db.rollback()
            frappe.log_error(title="platform: purge stale unverified account failed", message=frappe.get_traceback())
    return purged


# ---------------------------------------------------------------------------
# Tenant registry (control-site source of truth)
# ---------------------------------------------------------------------------

def _ensure_registry_table():
    """Control-site registry so login/list never scans every tenant DB."""
    frappe.db.commit()
    frappe.db.sql("""
        CREATE TABLE IF NOT EXISTS `tabStore Registry` (
            `site_name` VARCHAR(190) PRIMARY KEY,
            `subdomain` VARCHAR(140) NOT NULL,
            `store_name` VARCHAR(190) NOT NULL,
            `owner_email` VARCHAR(190) NOT NULL,
            `status` VARCHAR(40) NOT NULL DEFAULT 'Active',
            `plan` VARCHAR(40) NOT NULL DEFAULT 'Free',
            `created_at` DATETIME,
            `updated_at` DATETIME,
            INDEX idx_owner_email (`owner_email`),
            INDEX idx_subdomain (`subdomain`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """)


def _registry_upsert(site_name, subdomain, store_name, owner_email, status='Active', plan='Free'):
    _ensure_registry_table()
    now = now_datetime()
    frappe.db.sql(
        """
        INSERT INTO `tabStore Registry`
            (site_name, subdomain, store_name, owner_email, status, plan, created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            subdomain=%s, store_name=%s, owner_email=%s, status=%s, plan=%s, updated_at=%s
        """,
        (site_name, subdomain, store_name, owner_email, status, plan, now, now,
         subdomain, store_name, owner_email, status, plan, now),
    )
    frappe.db.commit()


def _registry_stores_for_owner(email):
    _ensure_registry_table()
    rows = frappe.db.sql(
        """
        SELECT site_name, subdomain, store_name, status, plan
        FROM `tabStore Registry`
        WHERE owner_email=%s AND status != 'Archived'
        ORDER BY created_at DESC
        """,
        (email,),
        as_dict=True,
    )
    # Drop registry rows whose site no longer exists on disk (e.g. a store
    # deleted from Hub Manager). Otherwise a re-registered account with the
    # same email "inherits" a dead store and opening it fails.
    live, stale = [], []
    sites_dir = _sites_path()
    for r in rows or []:
        cfg = os.path.join(sites_dir, r["site_name"], "site_config.json")
        (live if os.path.isfile(cfg) else stale).append(r)
    if stale:
        frappe.db.sql(
            "UPDATE `tabStore Registry` SET status='Archived', updated_at=%s WHERE site_name IN %s",
            (now_datetime(), tuple(r["site_name"] for r in stale)),
        )
        frappe.db.commit()
    return live


def _registry_sync_from_disk():
    """One-time/self-healing sync: populate registry from existing site folders."""
    _ensure_registry_table()
    for site_name, config in _iter_store_sites():
        subdomain = _subdomain_from_site(site_name)
        store_name = _store_label(config, subdomain)
        # best-effort owner detection: first enabled Store Administrator
        owner_email = None
        conn = None
        try:
            conn = _connect(config)
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT u.name
                    FROM `tabUser` u
                    JOIN `tabHas Role` r ON r.parent = u.name AND r.parenttype='User'
                    WHERE u.enabled=1 AND r.role='Store Administrator' AND u.name NOT IN ('Administrator','Guest')
                    ORDER BY (u.user_type='System User') DESC, u.creation ASC LIMIT 1
                    """
                )
                row = cursor.fetchone()
                owner_email = (row or {}).get('name')
        except Exception:
            frappe.log_error(title="platform: read store owner email failed", message=frappe.get_traceback())
        finally:
            if conn:
                conn.close()
        if owner_email:
            _registry_upsert(site_name, subdomain, store_name, owner_email)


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


def _safe_sendmail(recipients, subject, message, **kwargs):
    """
    Send an email without ever breaking the caller.

    OTP verification does not depend on the email actually arriving - the OTP is
    already stored in the database before this is called. If there is no mail
    server (local/dev setup), we log the failure and report it to the caller so
    the frontend can fall back to showing the OTP in developer mode.
    """
    try:
        sender = kwargs.pop("sender", None)
        if not sender:
            from_addr = (frappe.conf.get("smtp_from") or frappe.conf.get("smtp_user") or "").strip()
            if from_addr and "<" not in from_addr:
                sender_name = (frappe.conf.get("app_name") or "One Solution Hub").strip()
                sender = f"{sender_name} <{from_addr}>"
            elif from_addr:
                sender = from_addr
        reply_to = kwargs.pop("reply_to", None) or (frappe.conf.get("smtp_from") or frappe.conf.get("smtp_user") or None)
        frappe.sendmail(
            recipients=recipients,
            subject=subject,
            message=message,
            sender=sender,
            reply_to=reply_to,
            now=kwargs.pop("now", True),
            delayed=False,
            **kwargs,
        )
        return True
    except Exception:
        frappe.log_error(
            title="platform sendmail failed",
            message="To: {0}\nSubject: {1}\n{2}".format(
                recipients, subject, frappe.get_traceback()
            ),
        )
        return False


def _dev_otp_payload(otp):
    """
    On developer-mode (local/IP) sites there is usually no SMTP server, so an
    emailed OTP can never arrive. Return it in the API response so the signup /
    reset flow still works. Never do this on a production site.
    """
    if frappe.conf.get("developer_mode"):
        return otp
    return None


def _send_verification_otp(email, full_name):
    """
    Create/store a fresh 6-digit OTP and email it.

    This helper never touches a user's password. It is safe to call for an
    existing but not-yet-verified account: the user just gets a new OTP.
    """
    from ecommerce_store.api.manager import _ensure_admin_verification_table

    _ensure_admin_verification_table()
    otp = str(secrets.randbelow(900000) + 100000)
    now = now_datetime()
    expires_at = add_to_date(now, minutes=PLATFORM_OTP_MINUTES)

    try:
        frappe.db.commit()
        frappe.db.sql("ALTER TABLE `tabAdmin Verification` ADD COLUMN `attempts` INT(11) DEFAULT 0")
        frappe.db.commit()
    except Exception:
        frappe.db.rollback()
    frappe.db.sql(
        """
        INSERT INTO `tabAdmin Verification` (email, token, full_name, created_at, expires_at, verified, attempts)
        VALUES (%s, %s, %s, %s, %s, 0, 0)
        ON DUPLICATE KEY UPDATE token=%s, full_name=%s, created_at=%s, expires_at=%s, verified=0, attempts=0
        """,
        (email, otp, full_name, now, expires_at, otp, full_name, now, expires_at),
    )
    frappe.db.commit()

    subject = _("Your One Solution Hub verification code")
    email_html = f"""
    <div style="font-family: Arial, sans-serif; max-width: 560px; margin: 0 auto; padding: 24px; border: 1px solid #e5e7eb; border-radius: 10px; background: #ffffff; color: #1f2937;">
        <p style="margin:0 0 12px 0; font-size:16px;">Hello {frappe.utils.escape_html(full_name)},</p>
        <p style="margin:0 0 16px 0; font-size:14px; line-height:1.6;">Use the verification code below to confirm your One Solution Hub account. This code expires in 15 minutes.</p>
        <p style="margin:0 0 16px 0; font-size:28px; font-weight:700; letter-spacing:6px; color:#111827;">{otp}</p>
        <p style="margin:0 0 8px 0; font-size:13px; line-height:1.6; color:#4b5563;">If you did not create this account, you can safely ignore this email.</p>
        <p style="margin:0 0 8px 0; font-size:12px; line-height:1.5; color:#6b7280;">Unverified accounts are removed after 7 days.</p>
        <p style="margin:16px 0 0 0; font-size:12px; color:#6b7280;">One Solution Hub Support</p>
    </div>
    """
    mail_sent = _safe_sendmail(recipients=[email], subject=subject, message=email_html, now=True)
    dev_otp = None if mail_sent else _dev_otp_payload(otp)
    if not mail_sent and not dev_otp:
        return {
            "status": "error",
            "message": _("Unable to send verification OTP right now. Please configure Outgoing Email/SMTP, or enable developer mode for local testing."),
        }

    data = {"email": email, "full_name": full_name, "verified": False}
    message = _("Registration successful! An OTP has been sent to {0}. Please verify to activate your account.").format(email)
    if dev_otp:
        data["dev_otp"] = dev_otp
        message = _("Account verification OTP: {0}").format(dev_otp)
    return {"status": "success", "message": message, "data": data}


def _iter_store_sites(include_control=False):
    """
    Yield (site_name, site_config) for every site that has this ecommerce app.

    This replaces a central "stores" table: the filesystem is the source of
    truth, so existing stores are discovered automatically.

    Control site is the platform/main app (not a tenant store), so it is
    skipped by default.
    """
    sites_dir = _sites_path()
    if not os.path.isdir(sites_dir):
        return
    control = _control_site()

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
            if not include_control and item == control:
                continue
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
    Stores owned by this email.

    Reads control-site registry (fast). No per-login scan of tenant DBs.
    """
    email = (email or "").strip().lower()
    rows = _registry_stores_for_owner(email)
    if not rows:
        # Self-heal for existing installs / missing rows.
        _registry_sync_from_disk()
        rows = _registry_stores_for_owner(email)
    return [
        {
            "site_name": r["site_name"],
            "subdomain": r["subdomain"],
            "store_name": r.get("store_name") or r["subdomain"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Password verification across the platform
# ---------------------------------------------------------------------------

def _verify_locally(email, password):
    """Check credentials on the current (control) site without creating a session."""
    if not frappe.db.exists("User", email):
        return False

    user = frappe.get_doc("User", email)
    if not int(user.enabled or 0):
        return False
    # Allow platform users (System/Website User) but block disabled/unknown types.
    if user.user_type not in ("System User", "Website User"):
        return False

    try:
        check_password(email, password)
        return True
    except frappe.AuthenticationError:
        return False
    except Exception:
        frappe.log_error(title="platform: local password check failed")
        return False


def _verify_pending_password(email, password):
    """Check password for a disabled, unverified account before resending OTP."""
    if not frappe.db.exists("User", email):
        return False
    try:
        check_password(email, password)
        return True
    except Exception:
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
    Control-site only authentication.

    Password lives in one place (control site). Store access is granted via
    registry + server-side store session, not by scanning tenant DBs.
    """
    if _verify_locally(email, password):
        full_name = frappe.db.get_value("User", email, "full_name") or email
        return True, full_name
    return False, None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

@frappe.whitelist(allow_guest=True)
def register_account(full_name, email, password, frontend_url=None):
    """
    Step 1 of the Shopify journey: create an account (disabled until OTP
    verification). No store is created here.

    Guest flows NEVER change an existing user's password. An enabled account
    is told to log in; an expired unverified account is deleted so a fresh
    signup starts clean; a still-pending account simply gets a fresh OTP.
    """
    try:
        throttle(10, 3600)

        full_name = (full_name or "").strip()
        email = (email or "").strip().lower()
        password = (password or "").strip()

        _purge_stale_unverified_account(email)

        if not full_name or not email or not password:
            return {"status": "error", "message": _("Name, email and password are required.")}
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            return {"status": "error", "message": _("Please enter a valid email address.")}
        if len(password) < 8:
            return {"status": "error", "message": _("Password must be at least 8 characters.")}

        # Control-site accounts are "Store Owner" only and Website Users;
        # tenant owners get "Store Administrator". Neither role may open Desk.
        _ensure_store_owner_role_no_desk()

        if frappe.db.exists("User", email):
            enabled = int(frappe.db.get_value("User", email, "enabled") or 0)
            if enabled:
                return {
                    "status": "exists",
                    "message": _("An account already exists for this email. Please log in or use Forgot Password."),
                    "data": {"email": email, "needs_login": True},
                }
            # Still within the verification window: resend OTP and let the
            # frontend take the user straight to the OTP screen.
            existing_name = frappe.db.get_value("User", email, "full_name") or full_name
            result = _send_verification_otp(email, existing_name)
            if result.get("status") == "success":
                result["message"] = _("A fresh verification OTP has been sent to your email. Enter it below to activate your account.")
            return result

        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": full_name,
                "enabled": 0,
                "user_type": "Website User",
                "send_welcome_email": 0,
                "roles": [{"role": STORE_OWNER_ROLE}],
            }
        )
        user.insert(ignore_permissions=True)
        _enforce_minimal_platform_access(email)
        update_password(email, password)
        try:
            frappe.publish_realtime("hub_manager_updated", {"type": "account_created", "email": email})
        except Exception:
            frappe.log_error(title="platform: account_created realtime emit failed", message=frappe.get_traceback())
        return _send_verification_otp(email, full_name)
    except Exception as e:
        if "Too many requests" in str(e):
            return {"status": "error", "message": _("Too many requests. Please wait a moment and try again.")}
        frappe.log_error(title="platform register_account failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("Could not create account. Please try again.")}


@frappe.whitelist(allow_guest=True)
def verify_email(token=None, email=None, otp=None):
    """Activates a platform account after email verification (OTP)."""
    try:
        throttle(20, 3600)
        token = (token or "").strip()
        email = (email or "").strip().lower()
        otp = (otp or "").strip()

        from ecommerce_store.api.manager import _ensure_admin_verification_table
        _ensure_admin_verification_table()

        rec = None
        if email and otp:
            # ensure attempts column exists
            try:
                frappe.db.commit()
                frappe.db.sql("ALTER TABLE `tabAdmin Verification` ADD COLUMN `attempts` INT(11) DEFAULT 0")
                frappe.db.commit()
            except Exception:
                frappe.db.rollback()
            rows = frappe.db.sql("""
                SELECT email, full_name, token, verified, expires_at, attempts
                FROM `tabAdmin Verification`
                WHERE email = %s
                LIMIT 1
            """, (email,), as_dict=True)
            if not rows:
                return {"status": "error", "message": _("Invalid or expired OTP.")}
            rec = rows[0]
            if int(rec.get("attempts") or 0) >= 10:
                return {"status": "error", "message": _("Too many invalid attempts. Please request a new OTP.")}
            if str(rec.get("token") or "").strip() != otp:
                frappe.db.sql("UPDATE `tabAdmin Verification` SET attempts = COALESCE(attempts,0) + 1 WHERE email=%s", (email,))
                frappe.db.commit()
                return {"status": "error", "message": _("Invalid OTP.")}
        elif token:
            rows = frappe.db.sql("""
                SELECT email, full_name, token, verified, expires_at
                FROM `tabAdmin Verification`
                WHERE token = %s
                LIMIT 1
            """, (token,), as_dict=True)
            if not rows:
                return {"status": "error", "message": _("Invalid or expired verification token.")}
            rec = rows[0]
        else:
            return {"status": "error", "message": _("Email and OTP are required.")}

        if int(rec.get("verified") or 0) == 1:
            return {"status": "success", "message": _("This account is already verified. Please log in."), "data": {"email": rec.get("email"), "full_name": rec.get("full_name")}}

        expires_at = rec.get("expires_at")
        if expires_at and get_datetime(expires_at) < now_datetime():
            return {"status": "error", "message": _("The verification code expired. Please log in again to receive a new code.")}

        v_email = rec["email"]
        full_name = rec.get("full_name") or v_email

        if not frappe.db.exists("User", v_email):
            return {"status": "error", "message": _("User account not found for this verification.")}

        _enforce_minimal_platform_access(v_email)
        frappe.db.set_value("User", v_email, "enabled", 1, update_modified=False)
        frappe.db.sql("UPDATE `tabAdmin Verification` SET verified=1 WHERE email=%s", (v_email,))
        frappe.db.commit()

        return {"status": "success", "message": _("Email verified. Your account is now active. You can log in."), "data": {"email": v_email, "full_name": full_name}}
    except Exception:
        frappe.log_error(title="platform verify_email failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("Could not verify email. Please try again.")}


@frappe.whitelist(allow_guest=True)
def login(usr, pwd):
    """
    Step 3: log in with email + password only.

    Creates a control-site Frappe session (used by gateway/BFF) and returns stores.
    """
    try:
        throttle(15, 60)

        email = (usr or "").strip().lower()
        password = (pwd or "").strip()
        if not email or not password:
            return {"status": "error", "message": _("Email and password are required.")}

        purged = _purge_stale_unverified_account(email)
        if purged:
            return {"status": "error", "message": _("Your unverified account was removed after 7 days of inactivity. Please sign up again.")}

        # Correct password on a pending (disabled) account -> resend a fresh OTP
        # so the frontend can take the user straight to the OTP screen.
        if frappe.db.exists("User", email):
            if not int(frappe.db.get_value("User", email, "enabled") or 0):
                if _verify_pending_password(email, password):
                    full_name = frappe.db.get_value("User", email, "full_name") or email
                    result = _send_verification_otp(email, full_name)
                    if result.get("status") == "success":
                        data = {"email": email, "needs_verification": True}
                        if result.get("dev_otp"):
                            data["dev_otp"] = result["dev_otp"]
                        return {
                            "status": "verification_required",
                            "message": _("Your email is not verified yet. A fresh verification code has been sent."),
                            "data": data,
                        }
                    return {"status": "error", "message": _("Could not send a verification code right now. Please try again.")}
                return {"status": "error", "message": GENERIC_AUTH_ERROR}

        ok, full_name = _authenticate(email, password)
        if not ok:
            # Same message for "wrong password" and "no account" so attackers
            # cannot discover which emails are registered.
            return {"status": "error", "message": GENERIC_AUTH_ERROR}

        # Create real control-site session (not Guest).
        from frappe.auth import LoginManager
        if not getattr(frappe.local, "login_manager", None):
            frappe.local.login_manager = LoginManager()
        frappe.local.login_manager.login_as(email)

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
    except Exception as e:
        security_exc = tuple(
            t for t in (
                getattr(frappe, "TooManyRequestsError", None),
                getattr(frappe, "RateLimitExceededError", None),
                getattr(frappe, "SecurityException", None),
            ) if isinstance(t, type)
        )
        if security_exc and isinstance(e, security_exc):
            frappe.log_error(title="platform login rate/security", message=frappe.get_traceback())
            return {"status": "error", "message": e.args[0] if e.args else _("Too many requests. Please try again later.")}
        frappe.log_error(title="platform login failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}


def _ensure_provision_job_table():
    frappe.db.commit()
    frappe.db.sql("""
        CREATE TABLE IF NOT EXISTS `tabStore Provision Job` (
            `job_id` VARCHAR(140) PRIMARY KEY,
            `owner_email` VARCHAR(190) NOT NULL,
            `subdomain` VARCHAR(140) NOT NULL,
            `store_name` VARCHAR(190) NOT NULL,
            `status` VARCHAR(40) NOT NULL DEFAULT 'queued',
            `message` TEXT,
            `site_name` VARCHAR(190),
            `store_payload` LONGTEXT,
            `created_at` DATETIME,
            `updated_at` DATETIME,
            INDEX idx_owner_email (`owner_email`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """)


def _set_provision_job(job_id, **fields):
    _ensure_provision_job_table()
    sets = ["`updated_at`=%s"]
    vals = [now_datetime()]
    for k, v in fields.items():
        sets.append(f"`{k}`=%s")
        vals.append(v)
    vals.append(job_id)
    frappe.db.sql(f"UPDATE `tabStore Provision Job` SET {', '.join(sets)} WHERE job_id=%s", tuple(vals))
    frappe.db.commit()


def _run_provision_job(provision_job_id, store_name, subdomain, admin_email, admin_password_enc, admin_full_name):
    from ecommerce_store.api.provisioner import _provision_store
    from frappe.utils.password import decrypt as _dec
    try:
        admin_password = _dec(admin_password_enc)
        _set_provision_job(provision_job_id, status='running', message='Creating your store...')
        result = _provision_store(
            store_name=(store_name or '').strip(),
            subdomain=subdomain,
            admin_email=admin_email,
            admin_password=admin_password,
            admin_full_name=(admin_full_name or store_name or '').strip(),
        )
        if result.get('status') != 'success':
            _set_provision_job(provision_job_id, status='failed', message=result.get('message') or 'Store creation failed.')
            return
        store = result.get('data') or {}
        site_name = store.get('site_name')
        if site_name:
            _registry_upsert(
                site_name=site_name,
                subdomain=store.get('subdomain') or _subdomain_from_site(site_name),
                store_name=store.get('store_name') or store_name,
                owner_email=admin_email,
                status='Active',
            )
        _set_provision_job(
            provision_job_id,
            status='completed',
            message='Store is ready.',
            site_name=site_name,
            store_payload=json.dumps(store),
        )
    except Exception:
        frappe.log_error(title='provision job failed', message=frappe.get_traceback())
        _set_provision_job(provision_job_id, status='failed', message='Store creation failed. Please try again.')


@frappe.whitelist()
def my_stores(email=None):
    """Return stores for the logged-in control-site user (registry-backed)."""
    session_user = (frappe.session.user or "").strip().lower()
    requested = (email or session_user).strip().lower()
    if session_user in ("administrator",) or "System Manager" in frappe.get_roles():
        target = requested or session_user
    else:
        if not session_user or session_user == "guest":
            frappe.throw(_("Authentication required."), frappe.AuthenticationError)
        target = session_user
    stores = _user_stores(target)
    return {"status": "success", "data": stores, "email": target}


@frappe.whitelist(allow_guest=True)
def create_store(store_name, subdomain, admin_email, admin_password, admin_full_name=None):
    """
    Step 2: create a store for an existing account.

    Returns immediately (accepted) and provisions in background so web workers
    are not blocked.
    """
    try:
        throttle(5, 3600)

        email = (admin_email or "").strip().lower()
        password = (admin_password or "").strip()
        store_name = (store_name or "").strip()

        if frappe.db.exists("User", email) and not int(frappe.db.get_value("User", email, "enabled") or 0):
            return {"status": "error", "message": _("Please verify your email before creating a store.")}

        ok, full_name = _authenticate(email, password)
        if not ok:
            return {"status": "error", "message": GENERIC_AUTH_ERROR}

        # Reserve/validate subdomain first (fast).
        from ecommerce_store.api.provisioner import check_subdomain_availability
        availability = check_subdomain_availability(subdomain)
        if not availability.get("available"):
            return {"status": "error", "message": availability.get("reason")}

        _ensure_provision_job_table()
        job_id = "prov_" + secrets.token_hex(12)
        now = now_datetime()
        frappe.db.sql(
            """
            INSERT INTO `tabStore Provision Job`
                (job_id, owner_email, subdomain, store_name, status, message, created_at, updated_at)
            VALUES (%s, %s, %s, %s, 'queued', %s, %s, %s)
            """,
            (job_id, email, availability.get("subdomain"), store_name, "Store setup queued...", now, now),
        )
        frappe.db.commit()
        try:
            frappe.publish_realtime("hub_manager_updated", {"type": "store_queued", "subdomain": availability.get("subdomain"), "email": email})
        except Exception:
            frappe.log_error(title="platform: store_queued realtime emit failed", message=frappe.get_traceback())

        from frappe.utils.password import encrypt as _enc
        frappe.enqueue(
            "ecommerce_store.api.platform._run_provision_job",
            queue="long",
            timeout=1800,
            job_name=f"provision_store:{job_id}",
            enqueue_after_commit=True,
            provision_job_id=job_id,
            store_name=store_name,
            subdomain=availability.get("subdomain"),
            admin_email=email,
            admin_password_enc=_enc(password),
            admin_full_name=(admin_full_name or full_name or store_name or "").strip(),
        )

        return {
            "status": "accepted",
            "message": _("Store setup started."),
            "data": {
                "job_id": job_id,
                "subdomain": availability.get("subdomain"),
            },
        }
    except Exception:
        frappe.log_error(title="platform create_store failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("Could not create store. Please try again.")}


@frappe.whitelist()
def get_store_provisioning_status(job_id=None):
    """Polling endpoint for async store provisioning."""
    job_id = (job_id or frappe.form_dict.get('job_id') or '').strip()
    if not job_id:
        return {"status": "error", "message": _("Job id is required.")}
    _ensure_provision_job_table()
    rows = frappe.db.sql(
        """
        SELECT job_id, owner_email, subdomain, store_name, status, message, site_name, store_payload
        FROM `tabStore Provision Job` WHERE job_id=%s LIMIT 1
        """,
        (job_id,),
        as_dict=True,
    )
    if not rows:
        return {"status": "error", "message": _("Provisioning job not found.")}
    job = rows[0]
    # Only owner (or System Manager) can see it.
    if frappe.session.user not in ("Administrator",) and "System Manager" not in frappe.get_roles():
        # allow control-site owner session if same user
        if (job.get("owner_email") or "").lower() != (frappe.session.user or "").lower():
            frappe.throw(_("Not permitted."), frappe.PermissionError)

    data = {
        "job_id": job["job_id"],
        "status": job.get("status"),
        "message": job.get("message"),
        "subdomain": job.get("subdomain"),
        "store_name": job.get("store_name"),
    }
    if job.get("status") == "completed":
        payload = {}
        if job.get("store_payload"):
            try:
                payload = json.loads(job["store_payload"])
            except Exception:
                payload = {}
        if job.get("site_name"):
            data["site_name"] = job["site_name"]
            data["store_id"] = ""  # BFF masks; kept for API compatibility
        data["data"] = payload
    return {"status": "success", "data": data}

def _ensure_password_reset_otp_table():
    frappe.db.commit()
    frappe.db.sql("""
        CREATE TABLE IF NOT EXISTS `tabPassword Reset OTP` (
            `email` VARCHAR(140) PRIMARY KEY,
            `otp` VARCHAR(10) NOT NULL,
            `created_at` DATETIME,
            `expires_at` DATETIME,
            `attempts` INT(11) DEFAULT 0,
            `used` INT(1) DEFAULT 0
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def request_password_reset(email: str):
    """
    Forgot password (OTP).
    - Same message hamesha return karte hain (security).
    - Agar user mojood/enabled hai to 6-digit OTP email hota hai.
    """
    email = (email or "").strip().lower()
    generic = {
        "status": "success",
        "message": "If this email is registered, an OTP has been sent.",
    }
    if not email:
        frappe.local.response["http_status_code"] = 400
        return {"status": "error", "message": "Email is required."}

    try:
        throttle(5, 600)
        _ensure_password_reset_otp_table()

        if not frappe.db.exists("User", email):
            return generic
        user = frappe.get_doc("User", email)
        if not user.enabled:
            return generic

        otp = str(secrets.randbelow(900000) + 100000)  # 6-digit OTP
        now = now_datetime()
        expires_at = add_to_date(now, minutes=PLATFORM_OTP_MINUTES)

        frappe.db.sql(
            """
            INSERT INTO `tabPassword Reset OTP` (email, otp, created_at, expires_at, attempts, used)
            VALUES (%s, %s, %s, %s, 0, 0)
            ON DUPLICATE KEY UPDATE otp=%s, created_at=%s, expires_at=%s, attempts=0, used=0
            """,
            (email, otp, now, expires_at, otp, now, expires_at),
        )
        frappe.db.commit()

        subject = _("Your One Solution Hub password reset code")
        email_html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 560px; margin: 0 auto; padding: 24px; border: 1px solid #e5e7eb; border-radius: 10px; background: #ffffff; color: #1f2937;">
            <p style="margin:0 0 12px 0; font-size:16px;">Password reset request</p>
            <p style="margin:0 0 16px 0; font-size:14px; line-height:1.6;">Use the code below to reset your One Solution Hub password. This code expires in 15 minutes.</p>
            <p style="margin:0 0 16px 0; font-size:28px; font-weight:700; letter-spacing:6px; color:#111827;">{otp}</p>
            <p style="margin:0 0 8px 0; font-size:13px; line-height:1.6; color:#4b5563;">If you did not request a password reset, you can safely ignore this email.</p>
            <p style="margin:16px 0 0 0; font-size:12px; color:#6b7280;">One Solution Hub Support</p>
        </div>
        """
        mail_sent = _safe_sendmail(recipients=[email], subject=subject, message=email_html, now=True)
        dev_otp = None if mail_sent else _dev_otp_payload(otp)
        if dev_otp:
            return {"status": "success", "message": _("Email delivery is not configured. Use this OTP to reset your password: {0}").format(dev_otp), "dev_otp": dev_otp}
        if not mail_sent:
            return {"status": "error", "message": _("Could not send OTP right now. Please configure Outgoing Email/SMTP.")}
        return generic
    except Exception as e:
        if "Too many requests" in str(e):
            return {"status": "error", "message": _("Too many requests. Please wait a moment and try again.")}
        frappe.log_error(frappe.get_traceback(), "Platform request_password_reset failed")
        return {"status": "error", "message": _("Could not send OTP. Please try again.")}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def reset_password_with_otp(email: str, otp: str, new_password: str):
    """Verify OTP and set a new password."""
    email = (email or "").strip().lower()
    otp = (otp or "").strip()
    new_password = (new_password or "").strip()

    if not email or not otp or not new_password:
        return {"status": "error", "message": _("Email, OTP and new password are required.")}
    if len(new_password) < 8:
        return {"status": "error", "message": _("Password must be at least 8 characters.")}

    try:
        throttle(10, 600)
        _ensure_password_reset_otp_table()
        rows = frappe.db.sql(
            "SELECT otp, expires_at, attempts, used FROM `tabPassword Reset OTP` WHERE email=%s LIMIT 1",
            (email,),
            as_dict=True,
        )
        if not rows:
            return {"status": "error", "message": _("Invalid or expired OTP.")}

        row = rows[0]
        if int(row.get("used") or 0) == 1:
            return {"status": "error", "message": _("This OTP has already been used. Please request a new one.")}
        if row.get("expires_at") and get_datetime(row["expires_at"]) < now_datetime():
            return {"status": "error", "message": _("OTP expired. Please request a new one.")}
        if int(row.get("attempts") or 0) >= 5:
            return {"status": "error", "message": _("Too many invalid attempts. Please request a new OTP.")}

        if str(row.get("otp") or "").strip() != otp:
            frappe.db.sql("UPDATE `tabPassword Reset OTP` SET attempts = attempts + 1 WHERE email=%s", (email,))
            frappe.db.commit()
            return {"status": "error", "message": _("Invalid OTP.")}

        if not frappe.db.exists("User", email):
            return {"status": "error", "message": _("Account not found.")}

        update_password(email, new_password)
        frappe.db.sql("UPDATE `tabPassword Reset OTP` SET used=1 WHERE email=%s", (email,))
        frappe.db.commit()
        return {"status": "success", "message": _("Password reset successful. Please log in with your new password.")}
    except Exception as e:
        if "Too many requests" in str(e):
            return {"status": "error", "message": _("Too many requests. Please wait a moment and try again.")}
        frappe.log_error(frappe.get_traceback(), "Platform reset_password_with_otp failed")
        return {"status": "error", "message": _("Could not reset password. Please try again.")}

@frappe.whitelist(allow_guest=True, methods=["POST"])
def resend_verification(email: str):
    """Resend verification OTP for a platform account."""
    try:
        throttle(10, 3600)
        email = (email or "").strip().lower()
        if not email:
            return {"status": "error", "message": _("Email is required.")}

        purged = _purge_stale_unverified_account(email)
        if purged:
            return {"status": "error", "message": _("Your unverified account was removed after 7 days of inactivity. Please sign up again.")}

        from ecommerce_store.api.manager import _ensure_admin_verification_table
        _ensure_admin_verification_table()

        if not frappe.db.exists("User", email):
            return {"status": "error", "message": _("No account found for this email.")}

        user = frappe.get_doc("User", email)
        if user.enabled:
            return {"status": "success", "message": _("This account is already verified. Please log in.")}

        row = frappe.db.sql(
            "SELECT full_name FROM `tabAdmin Verification` WHERE email=%s LIMIT 1",
            (email,),
            as_dict=True,
        )
        full_name = (row[0].get("full_name") if row else None) or user.full_name or email

        otp = str(secrets.randbelow(900000) + 100000)
        now = now_datetime()
        expires_at = add_to_date(now, minutes=PLATFORM_OTP_MINUTES)
        frappe.db.sql(
            """
            INSERT INTO `tabAdmin Verification` (email, token, full_name, created_at, expires_at, verified)
            VALUES (%s, %s, %s, %s, %s, 0)
            ON DUPLICATE KEY UPDATE token=%s, full_name=%s, created_at=%s, expires_at=%s, verified=0
            """,
            (email, otp, full_name, now, expires_at, otp, full_name, now, expires_at),
        )
        frappe.db.commit()

        subject = _("Your One Solution Hub verification code")
        email_html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 560px; margin: 0 auto; padding: 24px; border: 1px solid #e5e7eb; border-radius: 10px; background: #ffffff; color: #1f2937;">
            <p style="margin:0 0 12px 0; font-size:16px;">Hello {frappe.utils.escape_html(full_name)},</p>
            <p style="margin:0 0 16px 0; font-size:14px; line-height:1.6;">Use the verification code below to confirm your One Solution Hub account. This code expires in 15 minutes.</p>
            <p style="margin:0 0 16px 0; font-size:28px; font-weight:700; letter-spacing:6px; color:#111827;">{otp}</p>
            <p style="margin:0 0 8px 0; font-size:13px; line-height:1.6; color:#4b5563;">If you did not request this code, you can safely ignore this email.</p>
            <p style="margin:0 0 8px 0; font-size:12px; line-height:1.5; color:#6b7280;">Unverified accounts are removed after 7 days.</p>
            <p style="margin:16px 0 0 0; font-size:12px; color:#6b7280;">One Solution Hub Support</p>
        </div>
        """
        mail_sent = _safe_sendmail(recipients=[email], subject=subject, message=email_html, now=True)
        dev_otp = None if mail_sent else _dev_otp_payload(otp)
        if dev_otp:
            return {"status": "success", "message": _("Email delivery is not configured. Use this OTP: {0}").format(dev_otp), "dev_otp": dev_otp}
        if not mail_sent:
            return {"status": "error", "message": _("Could not send verification OTP right now. Please configure Outgoing Email/SMTP.")}
        return {"status": "success", "message": _("Verification OTP sent. Please check your inbox.")}
    except Exception as e:
        if "Too many requests" in str(e):
            return {"status": "error", "message": _("Too many requests. Please wait a moment and try again.")}
        frappe.log_error(title="platform resend_verification failed", message=frappe.get_traceback())
        return {"status": "error", "message": _("Could not resend verification OTP. Please try again.")}
