"""Install-time and migrate-time wiring. Everything that depends on another app is decided here, on every migrate,
so installing quantbit_3pl after this app (or removing it) switches the bridge on or off at the next `bench migrate`."""
import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

ROLE = "Route Planner"
MODULE = "Quantbit Routing Optimization"
TMS_ROLES = ("Transport Planner", "Transport Dispatcher", "Transport Operations Manager", "TMS Administrator")

TMS_CUSTOM_FIELDS = {
	"Transport Trip": [
		{"fieldname": "route_plan_run", "label": "Route Plan Run", "fieldtype": "Link", "options": "Route Plan Run", "read_only": 1, "no_copy": 1, "insert_after": "route", "module": MODULE},
		{"fieldname": "optimised", "label": "Route Optimised", "fieldtype": "Check", "read_only": 1, "no_copy": 1, "insert_after": "route_plan_run", "module": MODULE},
		{"fieldname": "optimised_distance", "label": "Optimised Distance", "fieldtype": "Float", "read_only": 1, "no_copy": 1, "insert_after": "optimised", "module": MODULE},
		{"fieldname": "optimised_duration", "label": "Optimised Duration (min)", "fieldtype": "Float", "read_only": 1, "no_copy": 1, "insert_after": "optimised_distance", "module": MODULE},
		{"fieldname": "last_eta_refresh", "label": "Last ETA Refresh", "fieldtype": "Datetime", "read_only": 1, "no_copy": 1, "insert_after": "optimised_duration", "module": MODULE},
	],
	"Transport Trip Stop": [
		{"fieldname": "eta_traffic_adjusted", "label": "ETA (Traffic Adjusted)", "fieldtype": "Datetime", "read_only": 1, "no_copy": 1, "insert_after": "planned_departure", "module": MODULE},
		{"fieldname": "traffic_delay_minutes", "label": "Traffic Delay (min)", "fieldtype": "Int", "read_only": 1, "no_copy": 1, "insert_after": "eta_traffic_adjusted", "module": MODULE},
	],
}


def ensure_role():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)


def sync_integrations():
	"""Idempotent. Adds the TMS bridge fields and permissions when TMS is present, removes the fields when it is not."""
	ensure_role()
	tms = "quantbit_3pl" in frappe.get_installed_apps() and frappe.db.exists("DocType", "Transport Trip")
	if tms:
		for dt, fields in TMS_CUSTOM_FIELDS.items():
			# One DocType that fails validation (for example a TMS schema this site has not migrated to yet) must not stop the install.
			try:
				create_custom_fields({dt: fields}, update=True)
			except Exception as e:
				frappe.db.rollback()
				print(f"quantbit_routing_optimization: could not add bridge fields to {dt}: {e}. Run `bench migrate` on this site, it will retry.")
				frappe.log_error(title=f"Routing bridge fields on {dt}")
		from frappe.permissions import add_permission
		for role in TMS_ROLES:
			if frappe.db.exists("Role", role):
				add_permission("Route Plan Run", role, 0)
	else:
		for dt, fields in TMS_CUSTOM_FIELDS.items():
			for f in fields:
				frappe.db.delete("Custom Field", {"dt": dt, "fieldname": f["fieldname"], "module": MODULE})
	frappe.clear_cache()


def before_install():
	ensure_role()


def after_install():
	sync_integrations()


def after_migrate():
	sync_integrations()


def before_uninstall():
	for dt, fields in TMS_CUSTOM_FIELDS.items():
		for f in fields:
			frappe.db.delete("Custom Field", {"dt": dt, "fieldname": f["fieldname"], "module": MODULE})
