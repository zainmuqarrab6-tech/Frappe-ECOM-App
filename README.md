# Frappe E-commerce App

A headless e-commerce backend built as a [Frappe](https://frappeframework.com/) app. It gives a storefront and an admin panel everything they need over an API, and can create a separate site and database for each new store.

## Features

- **Storefront API:** products, categories, brands, search, cart, coupons, checkout, reviews and customer accounts
- **Store management:** orders, inventory, stock adjustments, suppliers, purchase receipts, returns and support tickets
- **Finance and reports:** cash-on-delivery reconciliation, profit and loss, daily sales, courier performance and dead stock
- **Multi-store platform:** sign-up with email OTP, subdomain checks and background provisioning, one Frappe site per store
- **Theming:** store design settings, pages, banners and navigation menus
- **Automation:** realtime events when records change, plus daily low-stock alerts and abandoned-cart reminders

## How it fits together

```mermaid
graph LR
    A[Storefront] --> C[Whitelisted API methods]
    B[Admin panel] --> C
    C --> D[(Store site and database)]
    C --> E[Provisioner]
    E --> F[(New store site and database)]
```

| Path | Contents |
|:--|:--|
| `ecommerce_store/api/` | API methods, one module per area |
| `ecommerce_store/api/platform.py` | Accounts, OTP and the store registry |
| `ecommerce_store/api/provisioner.py` | Creation of new store sites |
| `ecommerce_store/ecommerce_store/doctype/` | Data models |
| `ecommerce_store/tasks.py` | Scheduled jobs |

## Installation

Requires Python 3.10+ and a working [bench](https://github.com/frappe/bench).

```bash
bench get-app https://github.com/zainmuqarrab6-tech/Frappe-ECOM-App.git
bench --site your-site.localhost install-app ecommerce_store
```

API methods are then available at `/api/method/ecommerce_store.api.<module>.<method>`, for example:

```bash
curl http://your-site.localhost:8000/api/method/ecommerce_store.api.products.get_products
```

### Creating stores

Provisioning reads the MariaDB root login from `~/.my.cnf`, or from the file named in `MARIADB_ROOT_PASSWORD_FILE`. The file must be readable only by its owner (`chmod 600`). Set `store_domain` in the site config to choose the domain suffix for new stores.

## Development

Formatting and linting run through pre-commit (ruff, eslint, prettier, pyupgrade):

```bash
pre-commit install
```

## License

[MIT](license.txt)
