"""Rule scenarios against a real site's TMS data. Every scenario runs inside a savepoint that is rolled back, and commits are blocked, so
nothing is kept. Run:  bench --site <site> execute quantbit_routing_optimization.tests.scenarios.run_all

Needs on the site: Transport Job TJOB-2026-00005 (Mumbai to Pune, coordinates on both), vehicles MH12E2E001 / MH12E2E002 / TMS-DEMO-0001 and
the drivers HR-DRI-2026-00006/7/8. Scenarios whose data is missing report SKIP."""
import frappe
from frappe.utils import getdate

PLAN = "2027-03-02 06:00:00"  # a Tuesday with no trips booked, so existing bookings never disturb a scenario
JOB = None  # chosen at run time: an open, unallocated job with coordinates at both ends and a load a 3 t truck can take
VEHICLES = ["MH12E2E001", "MH12E2E002", "TMS-DEMO-0001"]
DRIVERS = ["HR-DRI-2026-00006", "HR-DRI-2026-00007", "HR-DRI-2026-00008"]
COMPANY = "Integrated Logistics Services Pvt Ltd"
RESULTS = []


def check(name, ok, detail=""):
	RESULTS.append((name, ok))
	print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))


def pick_job():
	"""An open job with coordinates at both ends, a load of at most 3 t, and no live trip on it yet."""
	from quantbit_3pl.ils_tms.multi_stop import trips_of
	for j in frappe.get_all("Transport Job", filters={"docstatus": 1, "operational_status": "Open", "cargo_weight": ["between", [1, 3000]]},
			fields=["name", "origin", "destination"], order_by="name"):
		lat = lambda loc: frappe.db.get_value("Logistics Location", loc, "latitude")
		if lat(j.origin) and lat(j.destination) and not trips_of(j.name) and j.origin != j.destination:
			return j.name
	raise frappe.DoesNotExistError("no open, unallocated job with coordinates at both ends and a load up to 3 t")


def make_run(jobs=None, vehicles=VEHICLES, drivers=None, plan_start=PLAN):
	from quantbit_routing_optimization.adapters.registry import get_adapter
	jobs = jobs or (JOB,)
	run = frappe.new_doc("Route Plan Run")
	run.update({"plan_date": getdate(plan_start), "company": COMPANY, "adapter": "TMS", "plan_start": plan_start, "depot_location": "TMS-DEMO-MUM"})
	ad = get_adapter("TMS")
	for r in ad.load_jobs(run, names=list(jobs)):
		run.append("jobs", r)
	for r in ad.load_vehicles(run):
		if r["vehicle"] in vehicles:
			r["driver"] = (drivers or {}).get(r["vehicle"])
			run.append("vehicles", r)
	return run


def solve(run):
	from quantbit_routing_optimization import planner
	run.insert()
	planner.run_plan(run.name)
	run.reload()
	return run


def served_by(run, job=None):
	job = job or JOB
	return {r.vehicle for r in run.results if r.reference_name == job}


def reason(run, job=None):
	return next((u.reason for u in run.unassigned if u.reference_name == (job or JOB)), "")


def scenario(fn):
	def wrapper():
		frappe.db.savepoint("sc")
		try:
			print(fn.__name__.replace("_", " "))
			fn()
		except frappe.DoesNotExistError as e:
			print(f"  SKIP  {e}")
		except Exception as e:
			check(f"{fn.__name__} ran without error", False, f"{e.__class__.__name__}: {str(e)[:300]}")
		finally:
			frappe.db.rollback(save_point="sc")
			frappe.clear_cache()
	wrapper.__name__ = fn.__name__
	return wrapper


@scenario
def s01_driver_list_hides_taken_and_unavailable():
	from quantbit_routing_optimization.api import driver_query
	frappe.db.set_value("Driver", DRIVERS[0], "tms_current_status", "On Leave")
	frappe.db.set_value("Driver", DRIVERS[1], "expiry_date", "2026-01-01")
	names = {r[0] for r in driver_query("Driver", "", "name", 0, 50, {"plan_start": PLAN, "company": COMPANY, "taken": [DRIVERS[2]]})}
	check("on-leave driver hidden", DRIVERS[0] not in names)
	check("expired-licence driver hidden", DRIVERS[1] not in names)
	check("driver chosen on another row hidden", DRIVERS[2] not in names)
	check("other free drivers still offered", "HR-DRI-2026-00005" in names or "HR-DRI-2026-00004" in names, str(sorted(names)))


@scenario
def s02_same_driver_or_vehicle_twice_is_refused():
	run = make_run(drivers={VEHICLES[0]: DRIVERS[0], VEHICLES[1]: DRIVERS[0]})
	try:
		run.insert()
		check("duplicate driver refused", False)
	except frappe.ValidationError as e:
		check("duplicate driver refused", "already on row" in str(e), str(e))


@scenario
def s03_driver_with_expired_licence_is_refused():
	frappe.db.set_value("Driver", DRIVERS[0], "expiry_date", "2026-06-01")
	run = make_run(drivers={VEHICLES[0]: DRIVERS[0]})
	try:
		run.insert()
		check("expired licence refused", False)
	except frappe.ValidationError as e:
		check("expired licence refused", "licence" in str(e), str(e))


@scenario
def s04_vehicle_overdue_maintenance_is_left_out():
	frappe.db.set_single_value("Transport Settings", "block_on_overdue_maintenance", 1)
	frappe.db.set_value("Vehicle", VEHICLES[0], "tms_next_service_date", "2026-01-01")
	for rule in frappe.get_all("Maintenance Rule", pluck="name"):
		frappe.db.set_value("Maintenance Rule", rule, {"active": 1, "blocking_when_overdue": 1, "vehicle_type": ""})
	frappe.clear_document_cache("Transport Settings", "Transport Settings")
	run = solve(make_run())
	note = next(v.availability_note for v in run.vehicles if v.vehicle == VEHICLES[0])
	check("overdue vehicle not used", VEHICLES[0] not in served_by(run) and "maintenance" in note, note)
	check("job still planned on another vehicle", bool(served_by(run)))


@scenario
def s05_vehicle_out_of_service_is_not_loaded():
	frappe.db.set_value("Vehicle", VEHICLES[0], "tms_current_status", "In Maintenance")
	run = make_run()
	check("in-maintenance vehicle not offered", VEHICLES[0] not in {v.vehicle for v in run.vehicles})


@scenario
def s06_driver_without_enough_rest_asks_the_planner():
	from datetime import datetime
	from unittest import mock
	frappe.db.set_single_value("Transport Settings", "min_rest_minutes_between_trips", 480)
	frappe.db.set_single_value("Transport Settings", "max_driving_minutes_per_day", 1440)  # isolate the rest rule from the daily limit (s07, s08)
	# a night trip ended 05:00 on the plan day: with 8 h rest the driver is only free from 13:00, but the plan starts at 06:00
	win = [frappe._dict(trip="TTRP-X", start=datetime(2027, 3, 1, 20), end=datetime(2027, 3, 2, 5))]
	from quantbit_routing_optimization.api import check_driver
	with mock.patch("quantbit_3pl.ils_tms.assignments.resource_windows", lambda field, *a, **k: win if field == "driver" else []):
		res = check_driver(DRIVERS[1], PLAN, COMPANY, "TMS")
		check("a driver back from a night trip is offered with a rest warning", res["status"] == "warn" and "rest" in res["message"] and "13:00" in res["message"], str(res))
		run = make_run(drivers={VEHICLES[1]: DRIVERS[1]}, vehicles=[VEHICLES[1]])
		try:
			run.insert()
			check("saving the short-rest driver without confirming is refused", False)
		except frappe.ValidationError as e:
			check("saving the short-rest driver without confirming is refused", "continue anyway" in str(e), str(e))
		run = make_run(drivers={VEHICLES[1]: DRIVERS[1]}, vehicles=[VEHICLES[1]])
		run.vehicles[0].update({"driver_override": 1, "override_reason": "Only driver in the depot"})
		run = solve(run)
		first = min((r.planned_arrival for r in run.results), default=None)
		check("after continuing, the route starts at the plan time, not after the rest", bool(first) and first.hour == 6, f"{first} {run.error_log}")
		trip_run = run


@scenario
def s07_driver_near_daily_limit_cuts_the_route():
	from datetime import datetime
	from unittest import mock
	win = [frappe._dict(trip="X", start=datetime(2027, 3, 2, 0), end=datetime(2027, 3, 2, 1))]  # 60 min already driven
	frappe.db.set_single_value("Transport Settings", "max_driving_minutes_per_day", 90)
	frappe.db.set_single_value("Transport Settings", "min_rest_minutes_between_trips", 0)
	with mock.patch("quantbit_3pl.ils_tms.assignments.resource_windows", lambda field, *a, **k: win if field == "driver" else []):
		run = solve(make_run(drivers={VEHICLES[1]: DRIVERS[1]}, vehicles=[VEHICLES[1]]))
	check("30 min left cannot fit a 3 h Mumbai-Pune run", not served_by(run) and run.jobs_unassigned == 1, run.error_log)


@scenario
def s08_driver_over_the_daily_limit_asks_the_planner():
	from datetime import datetime
	from unittest import mock
	win = [frappe._dict(trip="X", start=datetime(2027, 3, 2, 0), end=datetime(2027, 3, 2, 10))]
	frappe.db.set_single_value("Transport Settings", "max_driving_minutes_per_day", 540)
	frappe.db.set_single_value("Transport Settings", "min_rest_minutes_between_trips", 0)
	from quantbit_routing_optimization.api import check_driver
	with mock.patch("quantbit_3pl.ils_tms.assignments.resource_windows", lambda field, *a, **k: win if field == "driver" else []):
		res = check_driver(DRIVERS[1], PLAN, COMPANY, "TMS")
		check("picking the driver warns (not blocks)", res["status"] == "warn" and "daily" in res["message"], str(res))
		run = make_run(drivers={VEHICLES[1]: DRIVERS[1]}, vehicles=[VEHICLES[1]])
		try:
			run.insert()
			check("saving without confirming is refused", False)
		except frappe.ValidationError as e:
			check("saving without confirming is refused", "continue anyway" in str(e), str(e))
		run = make_run(drivers={VEHICLES[1]: DRIVERS[1]}, vehicles=[VEHICLES[1]])
		run.vehicles[0].driver_override = 1
		try:
			run.insert()
			check("override needs a reason", False)
		except frappe.ValidationError as e:
			check("override needs a reason", "reason" in str(e), str(e))
		run = make_run(drivers={VEHICLES[1]: DRIVERS[1]}, vehicles=[VEHICLES[1]])
		run.vehicles[0].update({"driver_override": 1, "override_reason": "Customer deadline"})
		run = solve(run)
		check("with a reason the plan is made and the job planned", served_by(run) == {VEHICLES[1]}, reason(run))
		check("the row keeps the accepted warning in its note", "Customer deadline" in (run.vehicles[0].availability_note or ""), run.vehicles[0].availability_note)


@scenario
def s08b_driver_booked_all_day_is_blocked():
	from datetime import datetime
	from unittest import mock
	win = [frappe._dict(trip="TTRP-X", start=datetime(2027, 3, 1, 23), end=datetime(2027, 3, 3, 7))]
	from quantbit_routing_optimization.api import check_driver
	with mock.patch("quantbit_3pl.ils_tms.assignments.resource_windows", lambda field, *a, **k: win if field == "driver" else []):
		res = check_driver(DRIVERS[1], PLAN, COMPANY, "TMS")
		check("fully booked driver is blocked, not offered the override", res["status"] == "blocked", str(res))


@scenario
def s09_dangerous_goods_need_vehicle_and_certified_driver():
	frappe.db.set_value("Transport Job", JOB, "dangerous_goods_classification", "Class 3")
	for v in VEHICLES:
		frappe.db.set_value("Vehicle", v, "tms_hazardous_allowed", 0)
	run = solve(make_run(drivers={VEHICLES[1]: DRIVERS[1]}))
	check("no DG vehicle: job left out with reason", not served_by(run) and "dangerous" in reason(run), reason(run))
	frappe.db.set_value("Vehicle", VEHICLES[1], "tms_hazardous_allowed", 1)
	run = solve(make_run(drivers={VEHICLES[1]: DRIVERS[1]}))
	check("DG vehicle but uncertified driver: left out", not served_by(run) and "certificate" in reason(run), reason(run))
	frappe.db.set_value("Driver", DRIVERS[1], {"tms_hazardous_certified": 1, "tms_hazardous_certificate_expiry": "2027-12-31"})
	run = solve(make_run(drivers={VEHICLES[1]: DRIVERS[1]}))
	check("DG vehicle and certified driver: planned", served_by(run) == {VEHICLES[1]}, reason(run))


@scenario
def s10_temperature_class_needs_a_capable_vehicle():
	frappe.db.set_value("Transport Job", JOB, "temperature_class", "APX-CHILLED")
	for v in VEHICLES:
		frappe.db.set_value("Vehicle", v, "tms_temperature_controlled", 0)
	run = solve(make_run())
	check("no reefer: left out with reason", not served_by(run) and "temperature" in reason(run), reason(run))
	frappe.db.set_value("Vehicle", VEHICLES[2], "tms_temperature_controlled", 1)
	run = solve(make_run())
	check("reefer present: planned on it", served_by(run) == {VEHICLES[2]}, reason(run))


@scenario
def s11_delivery_point_closed_on_the_plan_day():
	dest = frappe.db.get_value("Transport Job", JOB, "destination")
	frappe.db.set_value("Logistics Location", dest, "tms_closed_days", "Tuesday")  # PLAN is a Tuesday
	run = solve(make_run())
	check("closed receiving day: job skipped with reason", not served_by(run) and "closed" in reason(run), reason(run))


@scenario
def s12_delivery_point_vehicle_weight_limit():
	dest = frappe.db.get_value("Transport Job", JOB, "destination")
	frappe.db.set_value("Logistics Location", dest, "tms_max_vehicle_weight", 3000)
	run = solve(make_run())
	small = {v for v in VEHICLES if (frappe.db.get_value("Transport Vehicle Type", frappe.db.get_value("Vehicle", v, "tms_vehicle_type"), "maximum_weight") or 0) <= 3000}
	check("only vehicles within the access limit used", served_by(run) <= small and bool(served_by(run)), str(served_by(run)))


@scenario
def s13_receiving_hours_narrow_the_delivery_window():
	dest = frappe.db.get_value("Transport Job", JOB, "destination")
	frappe.db.set_value("Logistics Location", dest, {"tms_access_time_from": "14:00:00", "tms_access_time_to": "16:00:00"})
	run = solve(make_run())
	drops = [r.planned_arrival for r in run.results if r.reference_name == JOB and r.stop_type == "Delivery"]
	check("delivery lands inside 14:00-16:00", bool(drops) and all(14 <= d.hour < 16 or (d.hour == 16 and d.minute == 0) for d in drops), str(drops))


@scenario
def s14_commercial_lock_required():
	frappe.db.set_single_value("Transport Settings", "require_commercial_lock_before_trip", 1)
	frappe.db.set_value("Transport Job", JOB, "commercial_lock", 0)
	run = solve(make_run())
	check("unlocked job skipped with reason", not served_by(run) and "commercial" in reason(run), reason(run))


@scenario
def s15_accept_names_the_vehicle_when_a_trip_is_refused():
	run = solve(make_run(drivers={VEHICLES[1]: DRIVERS[1]}, vehicles=[VEHICLES[1]]))
	for r in run.vehicles:
		r.driver = DRIVERS[1]
	run.save()
	frappe.db.set_single_value("Transport Settings", "allow_multi_job_trip", 1)
	from quantbit_routing_optimization import api
	made = api.accept_plan(run.name)
	check("accept creates the draft trip", len(made) == 1 and made[0][0] == "Transport Trip", str(made))
	check("trip carries the planned stops", frappe.db.count("Transport Trip Stop", {"parent": made[0][1]}) >= 2)


@scenario
def s16_job_on_a_draft_trip_brings_its_trip_and_is_resequenced():
	"""A job already on a draft trip is tied to it: the trip's vehicle and other jobs join the plan, and Accept re-sequences that trip."""
	from quantbit_routing_optimization import api
	frappe.db.set_single_value("Transport Settings", "allow_multi_job_trip", 1)
	trip = frappe.get_all("Transport Trip", filters={"docstatus": 0, "trip_status": ["in", ["Draft", "Planned"]]}, pluck="name", limit=1)
	if not trip:
		raise frappe.DoesNotExistError("no draft or planned Transport Trip on this site")
	doc = frappe.get_doc("Transport Trip", trip[0])
	job = doc.allocations[0].transport_job
	run = make_run(jobs=(job,), vehicles=[])
	check("job row shows the trip it is on", run.jobs[0].existing_trip == doc.name and run.jobs[0].trip_status in ("Draft", "Planned"), str(run.jobs[0].as_dict()))
	run.insert()
	run.reload()
	check("the trip's vehicle joined the plan, tied to the trip", any(v.vehicle == doc.vehicle and v.existing_trip == doc.name for v in run.vehicles))
	check("the trip's driver came with it", any(v.driver == doc.driver for v in run.vehicles if v.vehicle == doc.vehicle))
	trip_jobs = {a.transport_job for a in doc.allocations}
	check("all the trip's jobs are on the plan", trip_jobs <= {r.transport_job for r in run.jobs}, str(trip_jobs))
	from quantbit_routing_optimization import planner
	planner.run_plan(run.name)
	run.reload()
	check("every job of the trip stays on the trip's vehicle", {r.vehicle for r in run.results if r.reference_name in trip_jobs} <= {doc.vehicle}, str([(u.reference_name, u.reason) for u in run.unassigned]))
	if run.status == "Solved" and not run.unassigned:
		made = api.accept_plan(run.name)
		check("accept re-sequences the existing trip and creates no new one", made == [("Transport Trip", doc.name, "re-sequenced")], str(made))


@scenario
def s17_job_on_a_dispatched_trip_is_locked():
	# a job whose whole load is on a trip that has left (not one with a balance still to move)
	row = frappe.db.sql("""select a.transport_job, t.name from `tabTransport Trip Allocation` a join `tabTransport Trip` t on t.name = a.parent
		join `tabTransport Job` j on j.name = a.transport_job
		where t.docstatus = 1 and t.trip_status in ('Dispatched', 'In Transit') and j.cargo_weight > 0 and a.allocated_weight >= j.cargo_weight
		and ifnull(a.allocation_status, '') not in ('Failed', 'Transferred') limit 1""")
	if not row:
		raise frappe.DoesNotExistError("no job fully loaded on a dispatched trip")
	from quantbit_routing_optimization.adapters.registry import get_adapter
	got = get_adapter("TMS").job_row(row[0][0])
	check("a job whose whole load is on a dispatched trip is locked", got["locked_on_trip"] == 1 and got["existing_trip"] == row[0][1], str(got))
	run = make_run(jobs=(row[0][0],))
	run = solve(run)
	check("the plan skips it and says why", "no longer be changed" in reason(run, row[0][0]), reason(run, row[0][0]))


@scenario
def s18_same_job_twice_is_refused():
	run = make_run()
	run.append("jobs", dict(run.jobs[0].as_dict(), name=None, idx=None))
	try:
		run.insert()
		check("duplicate job refused", False)
	except frappe.ValidationError as e:
		check("duplicate job refused", "already on row" in str(e), str(e))


@scenario
def s19_job_picker_offers_only_plannable_jobs():
	from quantbit_routing_optimization.api import job_query
	got = job_query("Transport Job", "", "name", 0, 500, {"company": COMPANY, "taken": []})
	names = [g[0] for g in got]
	rows = {r.name: r for r in frappe.get_all("Transport Job", filters={"name": ["in", names or [""]]}, fields=["name", "docstatus", "operational_status", "origin", "destination"])}
	check("only submitted, open or planned jobs with both locations", all(r.docstatus == 1 and r.operational_status in ("Open", "Planned") and r.origin and r.destination for r in rows.values()))
	dead = frappe.get_all("Transport Job", filters={"operational_status": ["in", ["Completed", "Cancelled", "Delivered", "Failed", "Dispatched", "In Transit"]]}, pluck="name")
	check("finished, cancelled and dispatched jobs are never offered", not (set(dead) & set(names)))
	if names:
		check("a job already on the plan is hidden", names[0] not in [g[0] for g in job_query("Transport Job", "", "name", 0, 500, {"company": COMPANY, "taken": [names[0]]})])


def s20_route_ends_at_last_delivery_unless_return_is_asked():
	from quantbit_routing_optimization import planner
	run = make_run()
	run.depot_location = None
	run = solve(run)
	check("open-ended by default: no return leg", run.status == "Solved" and not [r for r in run.results if r.stop_type == "End"])
	one_way = run.total_distance_km
	run.return_to_start = 1
	run.save()
	planner.run_plan(run.name)
	run.reload()
	check("return to start adds the empty drive back", any(r.stop_type == "End" for r in run.results) and run.total_distance_km > one_way)


def s21_review_board_groups_the_plan_and_move_re_solves():
	from quantbit_routing_optimization import api
	run = solve(make_run())
	b = api.board(run.name)
	placed = [j["job"] for c in b["cards"] for j in c["jobs"]]
	check("board lists each planned job once", sorted(placed) == sorted(set(placed)) and JOB in placed and b["summary"]["assigned"] == len(placed))
	card = next(c for c in b["cards"] if any(j["job"] == JOB for j in c["jobs"]))
	check("card carries distance, time and load", card["km"] > 0 and card["minutes"] > 0 and card["stops"])
	other = next((v for v in b["vehicles_for_move"] if v != card["vehicle"]), None)
	m = api.move_job(run.name, JOB, other)
	check("moving a job re-solves and reports before and after", set(m) == {"before", "after", "placed_on", "reason"} and (m["placed_on"] == other or m["reason"]))
	m = api.move_job(run.name, JOB, None)
	check("releasing the choice lets the planner decide again", m["placed_on"] is not None)
	try:
		api.move_job(run.name, JOB, "NO-SUCH-VEHICLE")
		check("a vehicle not on the plan is refused", False)
	except frappe.ValidationError:
		check("a vehicle not on the plan is refused", True)


def s22_a_job_already_on_another_plan_is_flagged():
	from quantbit_routing_optimization import api
	run = solve(make_run())
	other = api.plans_with_jobs([JOB], exclude="")
	check("a solved plan holding the job is reported", JOB in other and any(p["plan"] == run.name for p in other[JOB]))
	check("the plan itself is not a conflict for its own jobs", JOB not in api.plans_with_jobs([JOB], exclude=run.name) or all(p["plan"] != run.name for p in api.plans_with_jobs([JOB], exclude=run.name)[JOB]))
	got = api.plan_from_jobs([JOB])
	check("making a new plan for it asks first and creates nothing", "conflicts" in got and "name" not in got)
	forced = api.plan_from_jobs([JOB], force=1)
	check("confirming makes the plan", bool(forced.get("name")))
	empty = make_run(vehicles=())
	empty.insert()
	try:
		loaded = api.load_jobs(empty.name)
		check("Load Open Jobs leaves out jobs on another plan", JOB in loaded["skipped"] and JOB not in [r.transport_job for r in frappe.get_doc("Route Plan Run", empty.name).jobs])
	except frappe.ValidationError as e:
		check(f"Load Open Jobs saved without a validation stop ({str(e)[:90]})", False)
	picker = dict(api.job_query("Transport Job", JOB, "name", 0, 20, {"company": COMPANY, "taken": [], "plan": forced["name"]}))
	check("the job picker warns about it", JOB in picker and "already on plan" in picker[JOB])
	# an accepted plan whose trip is live counts too (read-only look at real data)
	live = api.plans_with_jobs(["TJOB-2026-00009"])
	check("an accepted plan with a live trip is reported with that trip", all(p["trip"] for plans in live.values() for p in plans if p["status"] == "Accepted"))


def run_all():
	global JOB
	RESULTS.clear()
	try:
		JOB = pick_job()
	except frappe.DoesNotExistError as e:
		print(f"SKIP all scenarios: {e}")
		return
	print(f"scenario job: {JOB}")
	real_commit, real_rollback = frappe.db.commit, frappe.db.rollback
	frappe.db.commit = lambda *a, **k: None
	frappe.db.rollback = lambda *a, save_point=None, **k: real_rollback(save_point=save_point) if save_point else None
	try:
		for fn in (s01_driver_list_hides_taken_and_unavailable, s02_same_driver_or_vehicle_twice_is_refused, s03_driver_with_expired_licence_is_refused,
				s04_vehicle_overdue_maintenance_is_left_out, s05_vehicle_out_of_service_is_not_loaded, s06_driver_without_enough_rest_asks_the_planner,
				s07_driver_near_daily_limit_cuts_the_route, s08_driver_over_the_daily_limit_asks_the_planner, s08b_driver_booked_all_day_is_blocked, s09_dangerous_goods_need_vehicle_and_certified_driver,
				s10_temperature_class_needs_a_capable_vehicle, s11_delivery_point_closed_on_the_plan_day, s12_delivery_point_vehicle_weight_limit,
				s13_receiving_hours_narrow_the_delivery_window, s14_commercial_lock_required, s15_accept_names_the_vehicle_when_a_trip_is_refused, s16_job_on_a_draft_trip_brings_its_trip_and_is_resequenced,
				s17_job_on_a_dispatched_trip_is_locked, s18_same_job_twice_is_refused, s19_job_picker_offers_only_plannable_jobs, s20_route_ends_at_last_delivery_unless_return_is_asked,
				s21_review_board_groups_the_plan_and_move_re_solves, s22_a_job_already_on_another_plan_is_flagged):
			fn()
	finally:
		frappe.db.commit, frappe.db.rollback = real_commit, real_rollback
		frappe.db.rollback()
	failed = [n for n, ok in RESULTS if not ok]
	print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed" + (f"; FAILED: {failed}" if failed else ""))
