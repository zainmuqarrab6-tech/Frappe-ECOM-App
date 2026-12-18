"""
Drop a tenant site without putting the MariaDB root password in CLI arguments.

Hub Manager sends the site name on stdin. The root password is read from a
protected file (~/.my.cnf by default, or MARIADB_ROOT_PASSWORD_FILE).
"""

import configparser
import json
import os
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
	site_name = payload["site_name"]
	root_password = _read_root_password()

	import frappe
	from frappe.commands.site import _drop_site

	_drop_site(
		site_name,
		db_root_username=None,
		db_root_password=root_password,
		no_backup=True,
		force=True,
	)
	frappe.destroy()


if __name__ == "__main__":
	main()
