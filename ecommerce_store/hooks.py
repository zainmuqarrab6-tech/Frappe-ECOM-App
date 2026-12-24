# Ecommerce Store - Headless Frappe Application Hooks

app_name = "ecommerce_store"
app_title = "Ecommerce Store"
app_publisher = "Zain"
app_description = "Headless E-Commerce Backend for Frappe"
app_email = "zain@example.com"
app_license = "mit"

# Application entry point in Desk apps screen
add_to_apps_screen = [
	{
		"name": "ecommerce_store",
		"logo": "/assets/frappe/images/frappe-framework-logo.svg",
		"title": "Ecommerce Store",
		"route": "/desk/ecommerce-store",
	}
]

# Desk assets inclusion
app_include_css = "/assets/ecommerce_store/css/ecommerce_store.css?v=2026111905"
app_include_js = "/assets/ecommerce_store/js/ecommerce_store.js?v=2026120904"

# Realtime event hooks for all core store DocTypes
_realtime_hooks = {
	"after_insert": "ecommerce_store.api.store.publish_store_event",
	"on_update": "ecommerce_store.api.store.publish_store_event",
	"on_trash": "ecommerce_store.api.store.publish_store_event",
}

doc_events = {
	"Product": _realtime_hooks,
	"Store Order": _realtime_hooks,
	"Store Customer": _realtime_hooks,
	"Product Category": _realtime_hooks,
	"Store Coupon": _realtime_hooks,
	"Product Review": _realtime_hooks,
	"Store Settings": _realtime_hooks,
}

# Headless mode: default web home page directs to Desk login
home_page = "login"

scheduler_events = {
    "daily": [
        "ecommerce_store.tasks.daily_low_stock_alert",
        "ecommerce_store.tasks.hourly_abandoned_cart_reminders",
        "ecommerce_store.tasks.purge_expired_unverified_accounts",
    ],
}
