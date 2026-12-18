import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime

from quantbit_routing_optimization import planner
from quantbit_routing_optimization.adapters.registry import available_adapters, get_adapter

INLINE_LIMIT = 40  # plans up to this many jobs solve while the user waits; bigger ones go to the long queue


@frappe.whitelist()
def adapters():
	return available_adapters()


def _fill(name, table, rows):
	run = frappe.get_doc("Route Plan Run", name)
	run.check_permission("write")
	run.set(table, [])
	for r in rows(run):
		run.append(table, r)
	run.save()
	return len(run.get(table))


def plans_with_jobs(jobs, exclude=None):
	"""Other plans that already hold these jobs: still being worked on (Draft, Solving, Solved), or Accepted with a live trip carrying the job.
	Returns {job: [{plan, status, owner, trip}]}. Failed plans and accepted plans whose trip was cancelled do not count."""
	jobs = [j for j in (jobs or []) if j]
	if not jobs:
		return {}
	rows = frappe.db.sql("""select c.transport_job job, p.name plan, p.status, p.owner from `tabRoute Plan Job` c join `tabRoute Plan Run` p on p.name = c.parent
		where c.transport_job in %(jobs)s and p.docstatus < 2 and p.status in ('Draft', 'Solving', 'Solved', 'Accepted') and p.name != %(exclude)s order by p.creation""",
		{"jobs": jobs, "exclude": exclude or ""}, as_dict=True)
	out = {}
	for r in rows:
		trip = None
		if r.status == "Accepted":
			trip = frappe.db.sql("""select t.name from `tabTransport Trip` t join `tabTransport Trip Allocation` a on a.parent = t.name
				where t.route_plan_run = %s and a.transport_job = %s and t.docstatus < 2 and ifnull(t.trip_status, '') != 'Cancelled' limit 1""", (r.plan, r.job))
			if not trip:
				continue
			trip = trip[0][0]
		out.setdefault(r.job, []).append({"plan": r.plan, "status": r.status, "owner": r.owner, "trip": trip})
	return out


@frappe.whitelist()
def other_plans(jobs, exclude=None):
	"""For the prompts: which of these jobs are already on another plan."""
	names = frappe.parse_json(jobs) if isinstance(jobs, str) else jobs
	return plans_with_jobs(names, exclude)


@frappe.whitelist()
def job_details(job, plan_start=None, company=None):
	"""For the Jobs table: what a Transport Job fills into its row (locations, load, windows, customer, and the trip it is already on)."""
	frappe.has_permission("Transport Job", "read", job, throw=True)
	return get_adapter("TMS").job_row(job, frappe._dict(plan_start=plan_start, company=company))


@frappe.whitelist()
def load_jobs(name):
	"""Load Open Jobs: every plannable job that is not already on another plan. Returns how many were added and how many were skipped for that reason."""
	skipped, clash = [], []

	def rows(run):
		got = get_adapter(run.adapter).load_jobs(run)
		busy = plans_with_jobs([r.get("transport_job") for r in got], exclude=run.name)
		skipped.extend(sorted(busy))
		keep, vehicle_trip = [], {}
		for r in got:
			if r.get("transport_job") in busy:
				continue
			trip = r.get("existing_trip")
			veh = frappe.db.get_value("Transport Trip", trip, "vehicle") if trip else None
			# One vehicle can only be re-sequenced on one draft trip per plan, so a second trip of the same vehicle waits for its own plan.
			if veh and vehicle_trip.setdefault(veh, trip) != trip:
				clash.append(r.get("transport_job"))
				continue
			keep.append(r)
		return keep
	n = _fill(name, "jobs", rows)
	return {"added": n, "skipped": skipped, "same_vehicle_other_trip": clash}


@frappe.whitelist()
def plan_from_jobs(jobs, adapter="TMS", force=0):
	"""List-view and form button: a new draft plan holding the picked jobs and the available vehicles.
	If a job is already on another plan, nothing is made until the planner confirms (force=1); the answer lists those plans instead."""
	names = frappe.parse_json(jobs) if isinstance(jobs, str) else jobs
	if not names:
		frappe.throw(_("Select at least one job."))
	for n in names:
		frappe.has_permission("Transport Job", "read", n, throw=True)
	busy = plans_with_jobs(names)
	if busy and not cint(force):
		return {"conflicts": busy}
	company = frappe.db.get_value("Transport Job", names[0], "company")
	run = frappe.new_doc("Route Plan Run")
	run.update({"plan_date": frappe.utils.today(), "company": company, "adapter": adapter,
		"plan_start": f"{frappe.utils.today()} 06:00:00", "objective": frappe.get_cached_doc("Routing Settings").default_objective})
	ad = get_adapter(adapter)
	for r in ad.load_jobs(run, names=names):
		run.append("jobs", r)
	for r in ad.load_vehicles(run):
		run.append("vehicles", r)
	run.insert()
	return {"name": run.name}


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def driver_query(doctype, txt, searchfield, start, page_len, filters):
	"""Driver picker for a vehicle row. Leaves out drivers already chosen on other rows of the plan, and drivers who cannot work the plan day
	(inactive, on leave, expired licence, no free time, daily driving limit reached). Re-evaluated every time the list opens."""
	f = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	run = frappe._dict(plan_start=f.get("plan_start") or frappe.utils.now_datetime(), company=f.get("company"), adapter=f.get("adapter") or "TMS", jobs=[])
	rows = get_adapter(run.adapter).driver_options(run, txt, set(f.get("taken") or []), f.get("vehicle"), limit=cint(page_len) or 20)
	return [(n, d) for n, d, _soft in rows]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def job_query(doctype, txt, searchfield, start, page_len, filters):
	"""Job picker for the Jobs table. Only jobs that can be planned: submitted, open or planned, with both locations set, in the plan's company,
	and either still carrying load that is on no trip or sitting on a draft/planned trip (which the plan then re-sequences).
	Jobs already on this plan are left out. Cancelled, delivered, completed and fully dispatched jobs never appear."""
	f = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	taken = [t for t in (f.get("taken") or []) if t] or [""]
	like = f"%{txt or ''}%"
	rows = frappe.db.sql("""
		select j.name, j.customer, j.origin, j.destination, j.cargo_weight, j.planned_pickup,
			(ifnull(o.latitude, 0) = 0 or ifnull(o.longitude, 0) = 0) no_origin, (ifnull(d.latitude, 0) = 0 or ifnull(d.longitude, 0) = 0) no_dest,
			(select t.name from `tabTransport Trip Allocation` a join `tabTransport Trip` t on t.name = a.parent
				where a.transport_job = j.name and t.docstatus = 0 and t.trip_status in ('Draft', 'Planned')
				and ifnull(a.allocation_status, '') not in ('Failed', 'Transferred') limit 1) draft_trip
		from `tabTransport Job` j
		left join `tabLogistics Location` o on o.name = j.origin left join `tabLogistics Location` d on d.name = j.destination
		where j.docstatus = 1 and j.operational_status in ('Open', 'Planned') and ifnull(j.origin, '') != '' and ifnull(j.destination, '') != ''
			and (%(company)s = '' or j.company = %(company)s) and j.name not in %(taken)s
			and (j.name like %(like)s or j.customer like %(like)s or j.origin like %(like)s or j.destination like %(like)s)
			and (j.trip_allocation_status in ('Unallocated', 'Partly Allocated') or exists (
				select 1 from `tabTransport Trip Allocation` a join `tabTransport Trip` t on t.name = a.parent
				where a.transport_job = j.name and t.docstatus = 0 and t.trip_status in ('Draft', 'Planned')))
		order by (no_origin or no_dest), j.planned_pickup, j.name limit %(limit)s offset %(start)s""",
		{"company": f.get("company") or "", "taken": tuple(taken), "like": like, "limit": cint(page_len) or 20, "start": cint(start)}, as_dict=True)
	busy = plans_with_jobs([r.name for r in rows], exclude=f.get("plan") or "")
	return [(r.name, " | ".join(x for x in (r.customer, f"{r.origin} to {r.destination}", f"{r.cargo_weight:g} kg" if r.cargo_weight else "",
		_("on draft trip {0}").format(r.draft_trip) if r.draft_trip else "",
		"\u26a0 " + _("already on plan {0}").format(", ".join(p["plan"] for p in busy[r.name])) if r.name in busy else "",
		"\u26a0 " + _("no coordinates on {0}").format(" and ".join(l for l, miss in ((r.origin, r.no_origin), (r.destination, r.no_dest)) if miss)) if (r.no_origin or r.no_dest) else "") if x)) for r in rows]


@frappe.whitelist()
def check_driver(driver, plan_start, company=None, adapter="TMS"):
	"""Called when a driver is picked. status: ok, warn (the planner may continue with a reason, or choose another driver) or blocked."""
	run = frappe._dict(plan_start=plan_start, company=company, adapter=adapter, jobs=[])
	state = get_adapter(adapter).driver_state(driver, run)
	if not state.get("ok", True):
		return {"status": "blocked", "message": state["reason"]}
	if state.get("soft"):
		return {"status": "warn", "message": "<br>".join(state["soft"])}
	return {"status": "ok"}


@frappe.whitelist()
def suggest_drivers(name):
	"""Fill blank driver cells with free drivers, the vehicle's default driver first. Drivers with a DG certificate go to the plan's first vehicles
	when the plan carries dangerous goods, so they are not all used up elsewhere."""
	run = frappe.get_doc("Route Plan Run", name)
	run.check_permission("write")
	ad = get_adapter(run.adapter)
	taken = {r.driver for r in run.vehicles if r.driver}
	pool = ad.driver_options(run, "", taken, limit=200, include_soft=False)  # never hand out a driver who needs a warning confirmed
	states = {n: ad.driver_state(n, run) for n, _d, _s in pool}
	has_dg = any(r.transport_job and frappe.db.get_value("Transport Job", r.transport_job, "dangerous_goods_classification") for r in run.jobs)
	order = [n for n, _d, _s in pool]
	if has_dg:
		order.sort(key=lambda n: not states[n].get("dg"))
	given = 0
	for r in run.vehicles:
		if r.driver or not order:
			continue
		default = frappe.db.get_value("Vehicle", r.vehicle, "tms_default_driver") if run.adapter == "TMS" else None
		pick = default if default in order else order[0]
		r.driver = pick
		order.remove(pick)
		given += 1
	run.save()
	return given


@frappe.whitelist()
def load_vehicles(name):
	return _fill(name, "vehicles", lambda run: get_adapter(run.adapter).load_vehicles(run))


@frappe.whitelist()
def solve_plan(name):
	run = frappe.get_doc("Route Plan Run", name)
	run.check_permission("write")
	if run.status == "Accepted":
		frappe.throw(_("This plan is already accepted."))
	if len(run.jobs) <= INLINE_LIMIT:
		planner.run_plan(name)
		return {"queued": 0}
	run.db_set("status", "Solving")
	frappe.enqueue("quantbit_routing_optimization.planner.run_plan", queue="long", timeout=1800, name=name)
	return {"queued": 1}


@frappe.whitelist()
def accept_plan(name):
	run = frappe.get_doc("Route Plan Run", name)
	run.check_permission("write")
	if run.status != "Solved":
		frappe.throw(_("Only a solved plan can be accepted."))
	made = get_adapter(run.adapter).accept(run)
	run.status = "Accepted"
	run.created_documents = "\n".join(f"{dt}: {n} ({what})" for dt, n, what in made)
	run.flags.allow_accepted_edit = True
	run.save()
	return made


@frappe.whitelist()
def refresh_eta(trip=None):
	"""Entry point for live-traffic ETA. Does nothing until a traffic provider is registered and switched on in Routing Settings."""
	s = frappe.get_cached_doc("Routing Settings")
	if s.use_traffic_for == "Off" or s.traffic_provider in (None, "", "None"):
		return {"refreshed": 0, "reason": "No traffic provider is enabled."}
	return {"refreshed": 0, "reason": "The enabled traffic provider has not implemented ETA refresh."}


def _fix_for(reason):
	"""Plain next step for a job the solver left out, with the locations to open when the cause is missing data."""
	import re
	m = re.match(r"Location (\S+) has no latitude", reason or "")
	if m and m.group(1) != "(blank)":
		return {"kind": "coordinates", "locations": [m.group(1)]}
	if "no latitude" in (reason or ""):
		return {"kind": "coordinates", "locations": []}
	if "larger than" in (reason or ""):
		return {"kind": "capacity"}
	return {"kind": "other"}


@frappe.whitelist()
def board(name):
	"""The plan grouped for the review board: one card per vehicle, jobs left out with their fix, and a summary."""
	run = frappe.get_doc("Route Plan Run", name)
	run.check_permission("read")
	veh_rows = {v.vehicle: v for v in run.vehicles}
	job_rows = {j.transport_job: j for j in run.jobs}
	cards, by_vehicle = [], {}
	for r in sorted(run.results, key=lambda x: (x.vehicle or "", x.sequence or 0)):
		by_vehicle.setdefault(r.vehicle, []).append(r)
	total_ex = 0
	for veh, stops in by_vehicle.items():
		vr = veh_rows.get(veh)
		back = sum(flt(s.leg_distance_km) for s in stops if s.stop_type == "End")
		km = sum(flt(s.leg_distance_km) for s in stops)
		first, last = stops[0], stops[-1]
		mins = (get_datetime(last.planned_arrival) - get_datetime(first.planned_departure or first.planned_arrival)).total_seconds() / 60 if last.planned_arrival else 0
		peak = max([flt(s.load_weight) for s in stops] or [0])
		cap = flt(vr.capacity_weight) if vr else 0
		jobs = list(dict.fromkeys(s.reference_name for s in stops if s.reference_name))
		total_ex += km - back
		cards.append({"vehicle": veh, "driver": vr.driver if vr else None, "driver_name": frappe.db.get_value("Driver", vr.driver, "full_name") if vr and vr.driver else None,
			"existing_trip": vr.existing_trip if vr else None, "override": bool(vr and vr.driver_override),
			"jobs": [{"job": j, "group": job_rows[j].group if j in job_rows else None, "weight": flt(job_rows[j].weight) if j in job_rows else 0} for j in jobs],
			"km": round(km, 1), "km_one_way": round(km - back, 1), "minutes": round(mins), "peak_load": round(peak, 1), "capacity": cap,
			"util": round(100 * peak / cap) if cap else None, "cost": round(km * flt(vr.cost_per_km), 2) if vr else 0,
			"start": first.planned_departure or first.planned_arrival, "end": last.planned_arrival, "note": vr.availability_note if vr else "",
			"stops": [{"seq": s.sequence, "type": s.stop_type, "location": s.location, "job": s.reference_name, "arrival": s.planned_arrival, "km": round(flt(s.leg_distance_km), 1), "lat": flt(s.latitude), "lng": flt(s.longitude)} for s in stops]})
	unassigned = [{"job": u.reference_name, "group": job_rows[u.reference_name].group if u.reference_name in job_rows else None, "reason": u.reason, "fix": _fix_for(u.reason)} for u in run.unassigned]
	free = [{"vehicle": v.vehicle, "note": v.availability_note} for v in run.vehicles if v.vehicle not in by_vehicle]
	return {"status": run.status, "accepted": run.status == "Accepted", "cards": cards, "unassigned": unassigned, "unused_vehicles": free,
		"vehicles_for_move": [v.vehicle for v in run.vehicles],
		"summary": {"assigned": run.jobs_assigned, "unassigned": run.jobs_unassigned, "vehicles_used": run.vehicles_used, "km": round(flt(run.total_distance_km), 1),
			"km_one_way": round(total_ex, 1), "minutes": round(flt(run.total_duration_minutes)), "cost": flt(run.estimated_cost), "provider": run.matrix_provider_used, "traffic": bool(run.traffic_used)}}


@frappe.whitelist()
def move_job(name, job, vehicle=None):
	"""Planner decision on the review board: put a job on a chosen vehicle (or release it) and solve again. Returns the distance before and after."""
	run = frappe.get_doc("Route Plan Run", name)
	run.check_permission("write")
	if run.status == "Accepted":
		frappe.throw(_("This plan is already accepted."))
	row = next((j for j in run.jobs if j.transport_job == job), None)
	if not row:
		frappe.throw(_("Job {0} is not on this plan.").format(job))
	if vehicle and vehicle not in {v.vehicle for v in run.vehicles}:
		frappe.throw(_("Vehicle {0} is not on this plan.").format(vehicle))
	if row.existing_trip and not row.locked_on_trip and vehicle:
		frappe.throw(_("{0} is on draft trip {1}, so it stays with that trip's vehicle. Cancel or change the trip first.").format(job, row.existing_trip))
	before = {"km": flt(run.total_distance_km), "assigned": cint(run.jobs_assigned)}
	row.preferred_vehicle = vehicle or None
	run.save()
	planner.run_plan(name)
	run.reload()
	placed = next((s.vehicle for s in run.results if s.reference_name == job and s.stop_type == "Pickup"), None)
	reason = next((u.reason for u in run.unassigned if u.reference_name == job), None)
	return {"before": before, "after": {"km": flt(run.total_distance_km), "assigned": cint(run.jobs_assigned)}, "placed_on": placed, "reason": reason}
