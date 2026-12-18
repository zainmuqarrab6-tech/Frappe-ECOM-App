import os
import re
import json
import shutil
import subprocess
import sys
import frappe
from frappe import _


def _check_admin_permission():
    if frappe.session.user == "Guest":
        frappe.throw(_("Authentication required."), frappe.PermissionError)
    roles = frappe.get_roles()
    if "System Manager" not in roles and frappe.session.user != "Administrator":
        frappe.throw(_("Unauthorized: Administrator permissions required."), frappe.PermissionError)


def _safe_error(context="provisioner error"):
    frappe.log_error(title=context, message=frappe.get_traceback())
    return {"status": "error", "message": _("An unexpected error occurred. Please try again.")}

RESERVED_SUBDOMAINS = {
    "admin", "administrator", "api", "app", "assets", "desk", "files",
    "frappe", "frappe-ecommerce", "login", "mail", "root", "sites",
    "static", "system", "test", "web", "www"
}

def _get_bench_path():
    """Returns absolute path to frappe-bench directory."""
    try:
        from frappe.utils import get_bench_path
        bench = get_bench_path()
        if bench and os.path.exists(bench):
            return bench
    except Exception:
        pass
    # Fallback: apps/ecommerce_store/ecommerce_store/api -> bench root
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))

def _get_bench_binary():
    """Resolve the bench CLI even when the server runs with a minimal PATH."""
    return shutil.which("bench") or os.path.expanduser("~/.local/bin/bench")

def _get_python_binary():
    """Use the bench virtualenv so helper scripts import the same Frappe version."""
    candidate = os.path.join(_get_bench_path(), "env", "bin", "python")
    return candidate if os.path.isfile(candidate) else sys.executable

def _get_script_path(filename):
    """Path of a no-CLI-secret helper script shipped with this app."""
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts", filename))

def _mariadb_root_source():
    """Path of the protected file that holds the MariaDB root password."""
    return os.environ.get("MARIADB_ROOT_PASSWORD_FILE") or os.path.expanduser("~/.my.cnf")

def _mariadb_root_ready():
    """
    Provisioning reads MariaDB root from a protected file (mode 600).
    Secrets are never put in site_config or in a subprocess argument list.
    """
    path = _mariadb_root_source()
    return os.path.isfile(path) and os.stat(path).st_mode & 0o077 == 0

def _get_sites_path():
    """Returns absolute path to sites directory."""
    return os.path.join(_get_bench_path(), "sites")

def _sanitize_subdomain(subdomain):
    """Sanitizes and normalizes subdomain name."""
    if not subdomain:
        return ""
    clean = re.sub(r"[^a-z0-9-]", "", subdomain.lower().strip())
    clean = re.sub(r"-+", "-", clean).strip("-")
    return clean

def _store_domain():
    # Configurable domain suffix; defaults to localhost for dev.
    try:
        domain = (frappe.conf.get("store_domain") or os.environ.get("STORE_DOMAIN") or "localhost").strip().lower()
        return domain or "localhost"
    except Exception:
        return "localhost"


@frappe.whitelist(allow_guest=True)
def check_subdomain_availability(subdomain):
    """
    Checks if a store subdomain is valid and available.
    Public read-only check for signup UX; does not expose tenant details.
    """
    clean = _sanitize_subdomain(subdomain)
    if not clean:
        return {"available": False, "reason": _("Subdomain cannot be empty.")}
    
    if len(clean) < 3 or len(clean) > 30:
        return {"available": False, "reason": _("Subdomain must be between 3 and 30 characters.")}
    
    if clean in RESERVED_SUBDOMAINS:
        return {"available": False, "reason": _("This subdomain is reserved. Please choose another name.")}
    
    sites_path = _get_sites_path()
    site_candidate = f"{clean}.{_store_domain()}"
    site_dir = os.path.join(sites_path, site_candidate)
    
    if os.path.exists(site_dir):
        return {"available": False, "subdomain": clean, "reason": _("Store subdomain is already taken.")}
    
    return {"available": True, "subdomain": clean, "site_name": site_candidate}

def initialize_new_store(store_name, admin_email, admin_password, admin_full_name=None):
    """
    Executed inside the new site database to set store settings,
    create the admin user, and seed starter categories and sample product.
    """
    from frappe.utils.password import update_password

    # 1. Update Store Settings
    if frappe.db.exists("Store Settings", "Store Settings"):
        s = frappe.get_doc("Store Settings", "Store Settings")
        s.store_name = store_name
        s.store_email = admin_email
        s.currency = frappe.conf.get("default_currency") or "PKR"
        s.save(ignore_permissions=True)

    # 2. Setup owner user if custom email.
    # Store owners get one role only: Store Administrator. Desk access stays
    # off so they cannot reach System Manager screens or other tenants.
    if admin_email.lower() != "administrator":
        role_name = "Store Administrator"
        if not frappe.db.exists("Role", role_name):
            r = frappe.new_doc("Role")
            r.role_name = role_name
            r.desk_access = 0
            r.insert(ignore_permissions=True)
        elif frappe.db.get_value("Role", role_name, "desk_access"):
            frappe.db.set_value("Role", role_name, "desk_access", 0, update_modified=False)

        if not frappe.db.exists("User", admin_email):
            user = frappe.get_doc({
                "doctype": "User",
                "email": admin_email,
                "first_name": admin_full_name or store_name,
                "enabled": 1,
                "user_type": "System User",
                "send_welcome_email": 0,
                "roles": [{"role": role_name}],
            })
            user.insert(ignore_permissions=True)
            # Password is set only for a brand-new user. Guest flows must
            # never overwrite an existing account's password.
            update_password(admin_email, admin_password)
        else:
            user = frappe.get_doc("User", admin_email)
            user.enabled = 1
            user.user_type = "System User"
            # Exactly one role: remove System Manager / Store Owner / others.
            user.set("roles", [{"role": role_name}])
            user.save(ignore_permissions=True)
            frappe.db.sql(
                "DELETE FROM `tabHas Role` WHERE parent=%s AND parenttype='User' AND role != %s",
                (admin_email, role_name),
            )

    # NOTE: Starter categories and products are NOT seeded automatically.
    # Store starts completely empty. Owner should add categories and products from their dashboard.
    # To add starter data later, use the "Seed Starter Data" option in Store Settings.

    frappe.db.commit()
    return {"status": "success"}

@frappe.whitelist(allow_guest=True)
def create_store(store_name, subdomain, admin_email, admin_password, admin_full_name=None):
    """
    SaaS Engine: Provisions a new isolated Frappe site with ecommerce_store.
    Restricted by default; can be explicitly enabled with
    `allow_public_store_provisioning` in site_config.
    """
    allow_public = bool(frappe.conf.get("allow_public_store_provisioning"))
    is_admin = frappe.session.user != "Guest" and (
        "System Manager" in frappe.get_roles() or frappe.session.user == "Administrator"
    )
    if not is_admin and not allow_public:
        frappe.throw(_("Store provisioning is restricted. Please contact an administrator."), frappe.PermissionError)

    return _provision_store(store_name, subdomain, admin_email, admin_password, admin_full_name)


def _provision_store(store_name, subdomain, admin_email, admin_password, admin_full_name=None):
    """
    Internal provisioning routine. Callers MUST authenticate the requester
    first (see api/platform.py's create_store).

    It is kept separate from the public endpoint so the platform API can call
    it without faking an admin session.
    """
    try:
        store_name = (store_name or "").strip()
        admin_email = (admin_email or "").strip().lower()
        admin_password = (admin_password or "").strip()
        admin_full_name = (admin_full_name or store_name).strip()

        if not store_name or not admin_email or not admin_password:
            return {"status": "error", "message": _("Store Name, Admin Email and Password are required.")}

        if len(admin_password) < 8:
            return {"status": "error", "message": _("Password must be at least 8 characters.")}

        availability = check_subdomain_availability(subdomain)
        if not availability.get("available"):
            return {"status": "error", "message": availability.get("reason")}

        clean_sub = availability["subdomain"]
        site_name = availability["site_name"]
        sites_path = _get_sites_path()

        if not _mariadb_root_ready():
            return {
                "status": "error",
                "message": _("Provisioning is not configured. Create ~/.my.cnf (mode 600) or set MARIADB_ROOT_PASSWORD_FILE for MariaDB root.")
            }

        # All secrets go over stdin to a helper script - never in argv, site
        # config, or logs. The helper also creates the site and owner in one
        # fresh process, so no Frappe request state is reused.
        payload = {
            "sites_path": sites_path,
            "site_name": site_name,
            "store_name": store_name,
            "admin_email": admin_email,
            "admin_password": admin_password,
            "admin_full_name": admin_full_name,
        }
        result = subprocess.run(
            [_get_python_binary(), _get_script_path("provision_site.py")],
            cwd=sites_path,
            input=json.dumps(payload),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=600,
        )
        if result.returncode != 0:
            frappe.log_error(
                title=f"Failed to provision site {site_name}",
                message=(result.stderr or result.stdout or "Provision helper failed")[-4000:]
            )
            return {"status": "error", "message": _("Site creation failed. Please check server logs.")}

        # Configure site config safely - no dev mode, no CSRF bypass, no
        # root password, and no wildcard CORS.
        site_config_path = os.path.join(sites_path, site_name, "site_config.json")
        if os.path.exists(site_config_path):
            with open(site_config_path, "r") as f:
                config = json.load(f)

            allowed_origins = frappe.conf.get("allowed_frontend_origins")
            if isinstance(allowed_origins, str):
                allowed_origins = [allowed_origins]
            if not isinstance(allowed_origins, list):
                allowed_origins = []
            allowed_origins = sorted({
                str(o).strip().rstrip("/") for o in allowed_origins if str(o).strip()
            })

            if allowed_origins:
                config["allow_cors"] = allowed_origins
            else:
                config.pop("allow_cors", None)
            config.pop("ignore_csrf", None)
            config.pop("mariadb_root_password", None)
            config.pop("root_password", None)
            config["developer_mode"] = 0

            with open(site_config_path, "w") as f:
                json.dump(config, f, indent=1)

        return {
            "status": "success",
            "message": _("Store provisioned successfully."),
            "data": {
                "store_name": store_name,
                "subdomain": clean_sub,
                "site_name": site_name,
                "admin_email": admin_email
            }
        }

    except Exception:
        return _safe_error("Store Provisioning Exception")

@frappe.whitelist()
def list_provisioned_stores():
    """
    Returns list of all active provisioned store sites in this bench.
    Admin-only to avoid tenant enumeration.
    """
    _check_admin_permission()
    sites_path = _get_sites_path()
    stores = []
    
    if not os.path.exists(sites_path):
        return {"status": "success", "data": []}

    for item in sorted(os.listdir(sites_path)):
        site_folder = os.path.join(sites_path, item)
        site_config = os.path.join(site_folder, "site_config.json")
        
        if os.path.isdir(site_folder) and os.path.exists(site_config) and item != "assets":
            try:
                with open(site_config, "r") as f:
                    cfg = json.load(f)
                
                # Only include sites with ecommerce_store installed
                installed = cfg.get("installed_apps", [])
                if "ecommerce_store" in installed:
                    subdomain = item.split(".")[0]
                    stores.append({
                        "site_name": item,
                        "subdomain": subdomain,
                        "is_default": bool(frappe.conf.get("default_site") and item == frappe.conf.get("default_site")),
                        "site_name_label": item,
                    })
            except Exception:
                continue

    return {"status": "success", "data": stores}
