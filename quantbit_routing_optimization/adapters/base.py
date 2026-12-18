"""An adapter connects the generic planner to one host app: where jobs and vehicles come from, and what an accepted plan creates."""
import frappe


class Adapter:
	name = "base"
	requires_apps: tuple = ()
	requires_doctypes: tuple = ()
	lifo = False  # True when the host app refuses a trip whose drops are not last-in-first-out

	@classmethod
	def available(cls) -> bool:
		installed = frappe.get_installed_apps()
		return all(a in installed for a in cls.requires_apps) and all(frappe.db.exists("DocType", d) for d in cls.requires_doctypes)

	def resolve_point(self, location: str):
		"""(lat, lng) for a location name, or None."""
		return None

	def load_jobs(self, run, names=None) -> list[dict]:
		"""Rows for the plan's Jobs table: every open job, or only the named ones."""
		return []

	def load_vehicles(self, run) -> list[dict]:
		"""Rows for the plan's Vehicles table."""
		return []

	# ---- planning rules. Defaults add no constraint, so an adapter only overrides what its host app enforces.
	def job_constraints(self, run, row) -> dict:
		"""Per job: {"blocked": reason, "needs": {..}, "segregation": g, "temp_class": c, "allowed_types": {..}, "max_vehicle": {..},
		"delivery_window": (from, to) datetimes, "notes": [..]}."""
		return {}

	def vehicle_constraints(self, run, row) -> dict:
		"""Per vehicle: {"excluded": reason} or {"shift_start", "shift_end", "max_route_minutes", "provides": {..}, "specs": {..}, "note": text}."""
		return {}

	def driver_state(self, driver, run, override=False) -> dict:
		"""{"ok": bool, "reason": text, "soft": [warnings the planner may accept], "needs_confirm": bool, "minutes_left": int | None, "dg": bool}."""
		return {"ok": True, "soft": [], "needs_confirm": False}

	def driver_options(self, run, txt, taken, vehicle=None, limit=20, include_soft=True) -> list[tuple]:
		"""Drivers who can be chosen now, as (name, description, has_warning)."""
		return []

	def accept(self, run) -> list[tuple[str, str]]:
		"""Create the host documents for a solved plan. Returns [(doctype, name)]."""
		frappe.throw(f"The {self.name} adapter cannot create documents from a plan.")
