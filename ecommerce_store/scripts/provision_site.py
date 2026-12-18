"""
Provision a new tenant site without putting secrets in CLI arguments.

The web request sends a JSON payload on stdin. This script runs in a fresh
process, creates the site, and initializes the owner account. MariaDB root
credentials come from a protected file (~/.my.cnf by default, or
MARIADB_ROOT_PASSWORD_FILE), never from site_config or argv.
"""

import configparser
import json
import os
import secrets
import sys


def _read_root_password():
	path = os.environ.get("MARIADB_ROOT_PASSWORD_FILE") or os.path.expanduser("~/.my.cnf")
	if not os.path.isfile(path):
		raise RuntimeError("MariaDB root secret file is missing")
	if os.stat(path).st_mode & 0o077:
		raise RuntimeError("MariaDB root secret file must be mode 600")

	parser = configparser.ConfigParser()
	parser.read(path)
	if parser.has_option("client", "password"):
		return parser.get("client", "password")
	with open(path) as f:
		return f.read().strip()


def main():
	payload = json.loads(sys.stdin.read() or "{}")
	sites_path = payload["sites_path"]
	site_name = payload["site_name"]
	root_password = _read_root_password()

	import frappe
	from frappe.installer import _new_site

	# sites_path must be the bench `sites` folder; _new_site assumes that cwd.
	frappe.init(site=site_name, sites_path=sites_path, new_site=True, force=True)
	try:
		_new_site(
			db_name=None,
			site=site_name,
			db_root_username=None,
			db_root_password=root_password,
			# Administrator is a technical account. Its password is random and
			# never shown; the human owner is created separately below.
			admin_password=secrets.token_urlsafe(32),
			install_apps=["ecommerce_store"],
			db_type="mariadb",
			setup_db=True,
		)

		from ecommerce_store.api.provisioner import initialize_new_store

		initialize_new_store(
			store_name=payload["store_name"],
			admin_email=payload["admin_email"],
			admin_password=payload["admin_password"],
			admin_full_name=payload.get("admin_full_name") or payload["store_name"],
		)
		frappe.db.commit()
	finally:
		frappe.destroy()


if __name__ == "__main__":
	main()
