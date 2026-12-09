import os
import re
import json
import shutil
import subprocess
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
    site_candidate = f"{clean}.localhost"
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

    # 2. Setup Admin User if custom email
    if admin_email.lower() != "administrator":
        # Ensure Store Administrator role exists
        if not frappe.db.exists("Role", "Store Administrator"):
            r = frappe.new_doc("Role")
            r.role_name = "Store Administrator"
            r.desk_access = 1
            r.insert(ignore_permissions=True)

        if not frappe.db.exists("User", admin_email):
            user = frappe.get_doc({
                "doctype": "User",
                "email": admin_email,
                "first_name": admin_full_name or store_name,
                "enabled": 1,
                "user_type": "System User",
                "send_welcome_email": 0
            })
            user.insert(ignore_permissions=True)
        else:
            user = frappe.get_doc("User", admin_email)
            user.enabled = 1
            user.user_type = "System User"
            user.save(ignore_permissions=True)

        user.add_roles("System Manager", "Store Administrator")
        update_password(admin_email, admin_password)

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
        bench_dir = _get_bench_path()

        mariadb_root_password = frappe.conf.get("mariadb_root_password") or os.environ.get("MARIADB_ROOT_PASSWORD")
        if not mariadb_root_password:
            return {
                "status": "error",
                "message": _("Provisioning is not configured. Missing MariaDB root password in secure server config.")
            }

        cmd = [
            _get_bench_binary(), "new-site", site_name,
            f"--mariadb-root-password={mariadb_root_password}",
            f"--admin-password={admin_password}",
            "--install-app", "ecommerce_store"
        ]

        result = subprocess.run(
            cmd,
            cwd=bench_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300
        )

        if result.returncode != 0:
            frappe.log_error(
                title=f"Failed to provision site {site_name}",
                message=(result.stderr or result.stdout or "Bench new-site failed")[-4000:]
            )
            return {"status": "error", "message": _("Site creation failed. Please check server logs.")}

        # Configure site config safely - do NOT disable CSRF or use wildcard CORS.
        site_config_path = os.path.join(_get_sites_path(), site_name, "site_config.json")
        if os.path.exists(site_config_path):
            with open(site_config_path, "r") as f:
                config = json.load(f)

            allowed_origins = frappe.conf.get("allowed_frontend_origins")
            if isinstance(allowed_origins, str):
                allowed_origins = [allowed_origins]
            if not isinstance(allowed_origins, list):
                allowed_origins = []
            # Clean + de-duplicate, drop empties.
            allowed_origins = sorted({
                str(o).strip().rstrip("/") for o in allowed_origins if str(o).strip()
            })

            if allowed_origins:
                config["allow_cors"] = allowed_origins
            else:
                # No configured origins: keep Frappe's default instead of
                # writing an empty list (which would break frontend calls).
                config.pop("allow_cors", None)
            config.pop("ignore_csrf", None)
            config["developer_mode"] = 0

            with open(site_config_path, "w") as f:
                json.dump(config, f, indent=1)

        init_result = subprocess.run(
            [
                _get_bench_binary(), "--site", site_name, "execute",
                "ecommerce_store.api.provisioner.initialize_new_store",
                "--kwargs", json.dumps({
                    "store_name": store_name,
                    "admin_email": admin_email,
                    "admin_password": admin_password,
                    "admin_full_name": admin_full_name
                })
            ],
            cwd=bench_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120
        )
        if init_result.returncode != 0:
            frappe.log_error(
                title=f"Post-provision init failed for {site_name}",
                message=(init_result.stderr or init_result.stdout or "init failed")[-4000:]
            )
            return {"status": "error", "message": _("Store was created but initialization failed. Please check logs.")}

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
