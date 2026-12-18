"""Turns a Route Plan Run into a solver Problem, runs it, and writes the answer back onto the run."""
import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

from quantbit_routing_optimization.adapters.registry import get_adapter
from quantbit_routing_optimization.engine.models import Job, Point, Problem, Vehicle
from quantbit_routing_optimization.engine.providers.base import ProviderUnavailable
from quantbit_routing_optimization.engine.providers.registry import get_matrix
from quantbit_routing_optimization.engine.solver import solve

DAY_MIN = 24 * 60
FAR = 14 * DAY_MIN
PRIORITY = {"Normal": 1, "High": 2, "Critical": 3}


def _minutes(run, dt):
	return None if not dt else (get_datetime(dt) - get_datetime(run.plan_start)).total_seconds() / 60


def _window(run, lo, hi, overdue=None):
	a, b = _minutes(run, lo), _minutes(run, hi)
	if a is None and b is None:
		return None
	if b is not None and b < 0:
		# The deadline is already behind the plan start: it cannot be met, so plan it as soon as possible instead of refusing the job.
		if overdue is not None:
			overdue.append(b)
		b = None
	return (max(0, a if a is not None else 0), b if b is not None else FAR)


def _point(adapter, location, lat, lng):
	if flt(lat) and flt(lng):
		return Point(location or f"{lat},{lng}", flt(lat), flt(lng))
	p = adapter.resolve_point(location)
	return Point(location, p[0], p[1]) if p else None


def _intersect_window(w, lo, hi, run):
	"""Narrow a (from, to) minute window by datetimes (either may be None)."""
	a, b = (w or (0, FAR))
	if lo:
		a = max(a, _minutes(run, lo))
	if hi:
		b = min(b, _minutes(run, hi))
	return (max(0, a), max(0, b))


def build_problem(run, settings):
	adapter = get_adapter(run.adapter)
	service_default = cint(settings.default_service_minutes)
	jobs, skipped, overdue, warnings = [], [], [], []
	pin = {v.existing_trip: v.vehicle for v in run.vehicles if v.existing_trip}  # a job on a draft trip stays with that trip's vehicle
	for r in run.jobs:
		ref = r.transport_job or f"row {r.idx}"
		c = adapter.job_constraints(run, r) or {}
		r.constraint_note = "; ".join([c["blocked"]] if c.get("blocked") else c.get("notes", []))
		if c.get("blocked"):
			skipped.append((ref, c["blocked"]))
			continue
		pu, de = _point(adapter, r.pickup_location, r.pickup_lat, r.pickup_lng), _point(adapter, r.delivery_location, r.delivery_lat, r.delivery_lng)
		if not (pu and de):
			missing = r.pickup_location if not pu else r.delivery_location
			r.constraint_note = _("Location {0} has no latitude and longitude.").format(missing or _("(blank)"))
			skipped.append((ref, _("Location {0} has no latitude and longitude, so it cannot be routed. Add them on the Logistics Location, then solve again.").format(missing or _("(blank)"))))
			continue
		warnings += [f"{ref}: {n}" for n in c.get("notes", [])]
		dwin = _window(run, r.deliver_from, r.deliver_by, overdue)
		if c.get("delivery_window"):
			dwin = _intersect_window(dwin, *c["delivery_window"], run)
		jobs.append(Job(id=ref, pickup=pu, delivery=de, weight=flt(r.weight), volume=flt(r.volume), pickup_window=_window(run, r.ready_from, r.pickup_by, overdue),
			delivery_window=dwin, pickup_service=cint(r.pickup_service_minutes) or service_default,
			delivery_service=cint(r.delivery_service_minutes) or service_default, vehicle_type=r.vehicle_type or None, priority=PRIORITY.get(r.priority, 1),
			group=r.group or None, sharing=r.sharing or "Any", pinned_vehicle=pin.get(r.existing_trip) if r.existing_trip and not r.locked_on_trip else None, needs=frozenset(c.get("needs") or ()), segregation=c.get("segregation"), temp_class=c.get("temp_class"),
			allowed_types=frozenset(c["allowed_types"]) if c.get("allowed_types") else None, max_vehicle=c.get("max_vehicle") or {}))
	pin = {v.existing_trip: v.vehicle for v in run.vehicles if v.existing_trip}
	on_trip = set()
	for j, r in zip(jobs, [x for x in run.jobs if (x.transport_job or f"row {x.idx}") in {y.id for y in jobs}]):
		j.pinned_vehicle = pin.get(r.existing_trip) if r.existing_trip and not r.locked_on_trip else None
		if j.pinned_vehicle:
			on_trip.add(j.id)
		elif r.get("preferred_vehicle"):
			j.pinned_vehicle = r.preferred_vehicle  # chosen by the planner on the review board
	vehicles, unavailable = [], []
	for r in run.vehicles:
		st = _point(adapter, r.start_location, r.start_lat, r.start_lng) or _point(adapter, run.depot_location, 0, 0)
		start_note = ""
		if not st:
			# No start or depot given: begin at the vehicle's own first pickup (a job already on its trip), else the first pickup of the plan.
			own = next((j.pickup for j in jobs if j.pinned_vehicle == r.vehicle), None)
			st = own or (jobs[0].pickup if jobs else None)
			if not st:
				frappe.throw(_("Vehicle {0} has no start location with coordinates, and there are no routable jobs to start from. Set a Start Location on the vehicle row or a Default Depot on the plan.").format(r.vehicle))
			start_note = _("No start location set: starts from {0}.").format(st.key)
		explicit_end = _point(adapter, r.end_location, r.end_lat, r.end_lng)
		en = explicit_end or st
		# Without an end location the route stops at its last delivery, unless the plan asks vehicles to come back to the start.
		open_end = not explicit_end and not cint(run.get("return_to_start"))
		c = adapter.vehicle_constraints(run, r) or {}
		r.availability_note = c.get("excluded") or " ".join(x for x in (c.get("note"), start_note) if x)
		if c.get("excluded"):
			unavailable.append(f"{r.vehicle}: {c['excluded']}")
			continue
		s0 = _minutes(run, r.shift_start) if r.shift_start else 0
		s1 = _minutes(run, r.shift_end) if r.shift_end else s0 + DAY_MIN
		if c.get("shift_start"):
			s0 = max(s0, _minutes(run, c["shift_start"]))
		if c.get("shift_end"):
			s1 = min(s1, _minutes(run, c["shift_end"]))
		longest = [x for x in (cint(r.max_route_minutes), cint(c.get("max_route_minutes"))) if x]
		vehicles.append(Vehicle(id=r.vehicle, start=st, end=en, open_end=open_end, capacity_weight=flt(r.capacity_weight), capacity_volume=flt(r.capacity_volume),
			shift=(max(0, s0), max(s0, s1)), max_route_minutes=min(longest) if longest else 0, cost_per_km=flt(r.cost_per_km), vehicle_type=r.vehicle_type or None,
			provides=frozenset(c.get("provides") or ()), specs=c.get("specs") or {}))
	usable = {v.id for v in vehicles}
	for j in list(jobs):
		if j.pinned_vehicle and j.pinned_vehicle not in usable:
			why = next((u.split(": ", 1)[1] for u in unavailable if u.startswith(j.pinned_vehicle + ": ")), _("it is not available"))
			msg = _("It is on a draft trip of vehicle {0}, which cannot be used on this plan: {1}") if j.id in on_trip else _("You chose vehicle {0} for it, but that vehicle cannot be used on this plan: {1}")
			skipped.append((j.id, msg.format(j.pinned_vehicle, why)))
			jobs.remove(j)
	if run.vehicles and not vehicles:
		frappe.throw(_("No vehicle can be used on this plan: {0}").format(" | ".join(unavailable)))
	problem = Problem(jobs=jobs, vehicles=vehicles, objective=run.objective or settings.default_objective or "Minimise Distance",
		time_limit_seconds=cint(settings.solver_time_limit_seconds) or 10, unassigned_penalty=cint(settings.unassigned_penalty) or 1_000_000, lifo=bool(adapter.lifo))
	problem.overdue_windows = len(overdue)
	problem.warnings = [*(f"Vehicle not used - {u}" for u in unavailable), *warnings]
	return problem, skipped


def run_plan(name):
	"""Solve a plan and store the result. Safe to call from a background job."""
	run = frappe.get_doc("Route Plan Run", name)
	settings = frappe.get_cached_doc("Routing Settings")
	if not settings.enable_route_optimisation:
		frappe.throw(_("Route optimisation is switched off in Routing Settings."))
	if not run.jobs or not run.vehicles:
		frappe.throw(_("Add at least one job and one vehicle."))
	run.db_set({"status": "Solving", "error_log": ""})
	try:
		problem, skipped = build_problem(run, settings)
		notes = []

		def matrix_fn(coords):
			result, n = get_matrix(coords, depart_at=run.plan_start)
			notes.extend(n)
			return result

		sol = solve(problem, matrix_fn, depart_at=run.plan_start)
		notes.extend(problem.warnings)
		if problem.overdue_windows:
			notes.append(f"{problem.overdue_windows} time window(s) were already past at the plan start and were planned as soon as possible.")
		_store(run, sol, skipped, notes)
	except Exception as e:
		frappe.db.rollback()
		run = frappe.get_doc("Route Plan Run", name)
		run.db_set({"status": "Failed", "error_log": f"{e}\n\n{frappe.get_traceback()}" if not isinstance(e, (ProviderUnavailable, frappe.ValidationError)) else str(e)})
		frappe.db.commit()
		raise
	frappe.db.commit()
	frappe.publish_realtime("route_plan_done", {"name": name}, doctype="Route Plan Run", docname=name)
	return run.name


def _store(run, sol, skipped, notes):
	at = lambda m: add_to_date(get_datetime(run.plan_start), minutes=m)
	run.set("results", [])
	jobs_by_id = {(r.transport_job or f"row {r.idx}"): r for r in run.jobs}
	for veh, stops in sol.routes.items():
		for s in stops:
			ref = jobs_by_id.get(s.job)
			run.append("results", {"vehicle": veh, "sequence": s.sequence, "stop_type": s.kind, "location": s.point.key, "latitude": s.point.lat, "longitude": s.point.lng,
				"reference_doctype": "Transport Job" if ref else None, "reference_name": ref.transport_job if ref else None,
				"planned_arrival": at(s.arrival_min), "planned_departure": at(s.departure_min), "leg_distance_km": s.leg_km, "leg_minutes": s.leg_min,
				"traffic_delay_minutes": s.traffic_delay_min, "load_weight": s.load_weight})
	run.set("unassigned", [])
	for jid, reason in [*skipped, *sol.unassigned]:
		ref = jobs_by_id.get(jid)
		run.append("unassigned", {"reference_doctype": "Transport Job" if ref else None, "reference_name": ref.transport_job if ref else jid, "reason": reason})
	run.status = "Solved"
	fell = [n for n in notes if n.startswith(("OSRM", "Haversine"))]
	run.matrix_provider_used = sol.provider + (f" (fell back: {'; '.join(fell)})" if fell else "")
	run.traffic_used = 1 if sol.traffic_applied else 0
	run.solver_seconds, run.total_distance_km, run.total_duration_minutes, run.estimated_cost = sol.solver_seconds, sol.total_km, sol.total_min, sol.total_cost
	run.vehicles_used = len(sol.routes)
	run.jobs_unassigned = len(run.unassigned)
	run.jobs_assigned = len(run.jobs) - run.jobs_unassigned
	run.error_log = "\n".join(notes)
	run.flags.ignore_validate_update_after_submit = True
	run.save(ignore_permissions=True)
