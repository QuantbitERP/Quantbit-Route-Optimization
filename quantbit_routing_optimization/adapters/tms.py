"""Bridge to quantbit_3pl (ILS TMS). Loaded only when that app and its DocTypes are present."""
import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, getdate

from datetime import datetime, timedelta

from quantbit_routing_optimization import availability as av

from .base import Adapter

PICKUP, DELIVERY = "Pickup", "Delivery"
DROPS = ("Delivery", "Container Drop", "Empty Return")
S12_SKIP = ("Completed", "Closed", "Cancelled", "Interrupted")  # statuses that no longer hold a vehicle or driver (S12)
BAD_VEHICLE_STATUS = ("In Maintenance", "Out of Service", "Blocked", "Disposed")
BAD_DRIVER_STATUS = ("Off Duty", "On Leave", "Blocked")


def _tset(key, default=0):
	return frappe.db.get_single_value("Transport Settings", key) or default


def _day(run):
	start = get_datetime(run.plan_start)
	return start, start + timedelta(days=1)


class TMSAdapter(Adapter):
	name = "TMS"
	requires_apps = ("quantbit_3pl",)
	requires_doctypes = ("Transport Job", "Transport Trip", "Logistics Location")
	lifo = True  # TMS rule S89 blocks a trip that drops cargo from under later-loaded cargo

	def resolve_point(self, location):
		if not location:
			return None
		lat, lng = frappe.db.get_value("Logistics Location", location, ["latitude", "longitude"]) or (None, None)
		return (flt(lat), flt(lng)) if lat and lng else None

	_rules: dict = None

	def _sharing_rule(self, customer):
		"""What the trip would allow for this customer (S22), decided up front so the plan never proposes a trip the system would refuse."""
		self._rules = self._rules or {}
		if customer not in self._rules:
			multi_job = cint(_tset("allow_multi_job_trip"))
			multi_customer = cint(_tset("allow_multi_customer_trip"))
			c = frappe.db.get_value("Customer", customer, ["tms_allow_consolidated_trip", "tms_allow_multi_customer_trip"], as_dict=True) or {}
			self._rules[customer] = "Alone" if not (multi_job and c.get("tms_allow_consolidated_trip")) else ("Any" if multi_customer and c.get("tms_allow_multi_customer_trip") else "Same Group Only")
		return self._rules[customer]

	def job_trips(self, job):
		"""Live trips carrying (part of) a job: name, status, vehicle, driver and the load each takes. Same measure as the trip's S141 check."""
		return frappe.db.sql("""select t.name trip, t.trip_status, t.docstatus, t.vehicle, t.driver, sum(a.allocated_weight) weight, sum(a.allocated_volume) volume
			from `tabTransport Trip Allocation` a join `tabTransport Trip` t on t.name = a.parent
			where a.transport_job = %s and t.docstatus < 2 and ifnull(t.trip_status, '') not in ('Cancelled', 'Interrupted')
			and ifnull(a.allocation_status, '') not in ('Failed', 'Transferred') group by t.name order by t.creation""", job, as_dict=True)

	def job_row(self, name, run=None, prefer_trip=None):
		"""Everything the plan needs from a Transport Job, as the values of a Jobs-table row.
		A job on a draft or planned trip is tied to that trip (the trip is re-sequenced); a job whose whole load is already on a trip that can no
		longer change is marked locked; otherwise the load still to be moved is planned onto a new trip."""
		j = frappe.db.get_value("Transport Job", name, ["customer", "origin", "destination", "planned_pickup", "planned_delivery", "vehicle_type", "cargo_weight", "cargo_volume", "docstatus", "operational_status"], as_dict=True)
		if not j:
			frappe.throw(_("Transport Job {0} does not exist.").format(name))
		if j.docstatus == 2 or j.operational_status == "Cancelled":
			frappe.throw(_("Transport Job {0} is cancelled.").format(name))
		cargo, vol = flt(j.cargo_weight), flt(j.cargo_volume)
		trips = self.job_trips(name)
		editable = [t for t in trips if not t.docstatus and t.trip_status in ("Draft", "Planned")]
		row = {"transport_job": name, "group": j.customer, "sharing": self._sharing_rule(j.customer), "vehicle_type": j.vehicle_type,
			"pickup_location": j.origin, "delivery_location": j.destination, "pickup_by": j.planned_pickup, "deliver_by": j.planned_delivery,
			"existing_trip": None, "trip_status": None, "locked_on_trip": 0}
		if editable:
			t = next((x for x in editable if x.trip == prefer_trip), editable[0])
			row.update(existing_trip=t.trip, trip_status=t.trip_status, weight=flt(t.weight), volume=flt(t.volume))
		else:
			loaded = sum(flt(t.weight) for t in trips)
			weight = max(cargo - loaded, 0) if cargo else 0
			row.update(weight=weight, volume=vol * (weight / cargo) if cargo and vol else vol)
			if trips and cargo and weight <= 0.001:
				row.update(existing_trip=trips[0].trip, trip_status=trips[0].trip_status, locked_on_trip=1, weight=flt(trips[0].weight), volume=flt(trips[0].volume))
		for key, loc in (("pickup", j.origin), ("delivery", j.destination)):
			p = self.resolve_point(loc)
			row[f"{key}_lat"], row[f"{key}_lng"] = (p[0], p[1]) if p else (0, 0)
		return row

	def load_jobs(self, run, names=None):
		"""Open jobs for the plan's company that still have load to move, or exactly the named jobs (the list-view button)."""
		filters = {"name": ["in", names]} if names else {
			"docstatus": 1, "company": run.company, "operational_status": ["in", ["Open", "Planned"]],
			"trip_allocation_status": ["in", ["Unallocated", "Partly Allocated"]], "job_date": ["<=", run.plan_date],
			"origin": ["is", "set"], "destination": ["is", "set"]}
		out = []
		for name in frappe.get_all("Transport Job", filters=filters, order_by="planned_pickup, name", limit=500, pluck="name"):
			row = self.job_row(name, run)
			if not names and (row["locked_on_trip"] or not flt(row["weight"])):
				continue  # nothing left to plan
			out.append(row)
		return out

	def vehicle_row(self, vehicle, run, driver=None):
		"""Values of a Vehicles-table row for one vehicle."""
		v = frappe.db.get_value("Vehicle", vehicle, ["tms_vehicle_type", "tms_maximum_weight", "tms_maximum_volume", "tms_current_location"], as_dict=True)
		t = frappe.db.get_value("Transport Vehicle Type", v.tms_vehicle_type, ["maximum_weight", "maximum_volume", "standard_cost_per_km"], as_dict=True) or frappe._dict()
		start = v.tms_current_location
		p = self.resolve_point(start)
		if not p:  # no current location, or one without coordinates: start from the plan's depot
			start = run.get("depot_location")
			p = self.resolve_point(start)
		return {"vehicle": vehicle, "driver": driver, "vehicle_type": v.tms_vehicle_type,
			"capacity_weight": flt(v.tms_maximum_weight) or flt(t.get("maximum_weight")), "capacity_volume": flt(v.tms_maximum_volume) or flt(t.get("maximum_volume")),
			"cost_per_km": flt(t.get("standard_cost_per_km")), "start_location": start, "start_lat": p[0] if p else 0, "start_lng": p[1] if p else 0}

	def expand_rows(self, run):
		"""A job that is on a draft trip brings the rest of that trip with it: the trip's other jobs and its vehicle and driver join the plan,
		so the whole trip is optimised together and re-sequenced, not split. Returns what was added, for the planner to see."""
		said = []
		have = {r.transport_job for r in run.jobs if r.transport_job}
		trips = list(dict.fromkeys(r.existing_trip for r in run.jobs if r.existing_trip and not r.locked_on_trip))
		for t in trips:
			doc = frappe.get_doc("Transport Trip", t)
			for a in doc.allocations:
				if a.transport_job and a.transport_job not in have:
					run.append("jobs", self.job_row(a.transport_job, run, prefer_trip=t))
					have.add(a.transport_job)
					said.append(_("Job {0} added: it is on trip {1}.").format(a.transport_job, t))
			vrow = next((v for v in run.vehicles if v.vehicle == doc.vehicle), None)
			if vrow and vrow.existing_trip and vrow.existing_trip != t:
				frappe.throw(_("Vehicle {0} is on two draft trips in this plan ({1} and {2}). Plan them separately.").format(doc.vehicle, vrow.existing_trip, t))
			if not vrow:
				vrow = run.append("vehicles", self.vehicle_row(doc.vehicle, run, driver=doc.driver))
				said.append(_("Vehicle {0} added: it is on trip {1}.").format(doc.vehicle, t))
			vrow.existing_trip = t
			if not vrow.driver:
				vrow.driver = doc.driver
		for v in run.vehicles:  # a vehicle row whose trip no longer has a job in the plan is an ordinary vehicle again
			if v.existing_trip and v.existing_trip not in trips:
				v.existing_trip = None
		return said

	# ---- S11/S12/S13/S14/S15/S17/S18/S77/S78: what the trip or the dispatch gate would refuse, decided before the plan is made
	def driver_state(self, driver, run, override=False, exclude_trip=None):
		"""Can this driver work the plan day? Hard problems (inactive, on leave, expired licence or documents, double-booked) return ok=False and
		cannot be overridden. Rest shortfall and the daily driving limit (S18) are soft: `soft` lists them, and the planner may continue anyway
		(`override=True`), exactly as TMS lets a manager override the S18 dispatch gate with a reason."""
		from quantbit_3pl.ils_tms.assignments import resource_windows
		d = frappe.db.get_value("Driver", driver, ["full_name", "status", "expiry_date", "tms_current_status", "tms_hazardous_certified", "tms_hazardous_certificate_expiry"], as_dict=True)
		if not d:
			return {"ok": False, "reason": _("Driver {0} does not exist.").format(driver)}
		start, end = _day(run)
		on = getdate(start)
		name = d.full_name or driver
		if d.status != "Active":
			return {"ok": False, "reason": _("{0} is {1}.").format(name, d.status)}
		if d.tms_current_status in BAD_DRIVER_STATUS:
			return {"ok": False, "reason": _("{0} is {1}.").format(name, d.tms_current_status)}
		if d.expiry_date and getdate(d.expiry_date) < on:
			return {"ok": False, "reason": _("The licence of {0} expires on {1}.").format(name, d.expiry_date)}
		if any(r.expiry_date and getdate(r.expiry_date) < on for r in frappe.get_all("Transport Compliance Document", filters={"parent": driver, "parenttype": "Driver"}, fields=["expiry_date"])):
			return {"ok": False, "reason": _("{0} has an expired compliance document.").format(name)}
		limit, rest = cint(_tset("max_driving_minutes_per_day")), cint(_tset("min_rest_minutes_between_trips"))
		fix = lambda w: (get_datetime(w.start), get_datetime(w.end or add_to_date(w.start, hours=8)))
		busy = [fix(w) for w in resource_windows("driver", driver, exclude_trip, S12_SKIP, near=start) if w.start]
		driven = sum((fix(w)[1] - fix(w)[0]).total_seconds() / 60 for w in resource_windows("driver", driver, exclude_trip, ("Cancelled",), near=start)
			if w.start and get_datetime(w.start).date() == on)
		strict = av.free_gaps(busy, start, end, rest)
		bare = av.free_gaps(busy, start, end, 0)  # only real double-booking (S12) is left
		if not av.longest(bare, 30):
			return {"ok": False, "reason": _("{0} is booked on other trips for the whole of {1}.").format(name, on)}
		soft, gaps, left = [], strict, (max(limit - driven, 0) if limit else None)
		# Rest (S18): if it keeps the driver from starting when the plan starts, say so, whether it delays the start or leaves no time at all.
		first = strict[0][0] if strict else None
		if rest and (first is None or first > start) and bare and bare[0][0] <= start:
			blockers = [e for s_, e in busy if e + timedelta(minutes=rest) > start and (first is None or e <= first)]
			prev = max(blockers, default=None)
			if prev:
				earliest = prev + timedelta(minutes=rest)
				soft.append(_("{0} has not had the {1} min rest between trips. The last trip ended {2}, so the earliest compliant start is {3}.").format(
					name, rest, prev.strftime("%d %b %H:%M"), earliest.strftime("%d %b %H:%M")))
				gaps = strict if strict else bare
		if limit and left <= 0:
			soft.append(_("{0} has already driven {1} of the {2} min daily limit.").format(name, int(driven), limit))
		elif limit and driven and left < limit * 0.25:
			soft.append(_("{0} has only {1} min of the {2} min daily driving limit left.").format(name, int(left), limit))
		if soft and override:
			gaps, left = bare, None  # the planner accepted the warning: plan on real availability, without the rest and hours limits
		dg = bool(d.tms_hazardous_certified) and not (d.tms_hazardous_certificate_expiry and getdate(d.tms_hazardous_certificate_expiry) < on)
		return {"ok": True, "name": name, "minutes_left": None if left is None else int(left), "gaps": gaps, "dg": dg, "soft": soft, "needs_confirm": bool(soft) and not override}

	def driver_options(self, run, txt, taken, vehicle=None, limit=20, include_soft=True):
		rows = frappe.get_all("Driver", filters={"status": "Active", "name": ["not in", list(taken) or [""]]},
			or_filters=[["tms_company", "=", run.company], ["tms_company", "is", "not set"]] if run.get("company") else None,
			fields=["name", "full_name"], order_by="full_name", limit=200)
		txt = (txt or "").lower()
		out = []
		for r in rows:
			if txt and txt not in (r.name + " " + (r.full_name or "")).lower():
				continue
			st = self.driver_state(r.name, run)
			if not st["ok"] or (st["soft"] and not include_soft):
				continue
			note = ", ".join(x for x in ("\u26a0 " + _("rest or hours warning") if st["soft"] else "", _("{0} min of driving left").format(st["minutes_left"]) if st["minutes_left"] is not None else "", _("DG certified") if st["dg"] else "") if x)
			out.append((r.name, f"{r.full_name or ''}{' - ' + note if note else ''}", bool(st["soft"])))
			if len(out) >= limit:
				break
		# drivers without a warning first
		return sorted(out, key=lambda x: x[2])

	def _vehicle_blocked(self, vehicle, on):
		"""Why a vehicle may not be planned (S13 expired documents, S15 overdue maintenance, status), or None."""
		from quantbit_3pl.ils_tms.exceptions.planning import vehicle_document_status
		v = frappe.db.get_value("Vehicle", vehicle, ["tms_active", "tms_current_status", "tms_next_service_date", "tms_next_service_odometer", "last_odometer", "tms_vehicle_type"], as_dict=True)
		if not v:
			return _("Vehicle {0} does not exist.").format(vehicle)
		if not v.tms_active or v.tms_current_status in BAD_VEHICLE_STATUS:
			return _("{0} is {1}.").format(vehicle, v.tms_current_status or _("inactive"))
		if vehicle_document_status(vehicle) == "Expired":
			return _("{0} has an expired compliance document (dispatch would be blocked, S13).").format(vehicle)
		overdue = (v.tms_next_service_date and getdate(v.tms_next_service_date) < on) or (flt(v.tms_next_service_odometer) and flt(v.last_odometer) >= flt(v.tms_next_service_odometer))
		if overdue and cint(_tset("block_on_overdue_maintenance")):
			blocking = frappe.db.exists("Maintenance Rule", {"active": 1, "blocking_when_overdue": 1, "vehicle_type": ["in", (v.tms_vehicle_type, "")]}) \
				or frappe.db.exists("Maintenance Rule", {"active": 1, "blocking_when_overdue": 1, "vehicle_type": ["is", "not set"]})
			if blocking:
				return _("{0} is overdue for maintenance and a blocking rule applies (S15).").format(vehicle)
		return None

	def _temp_ok(self, vehicle_doc, tc):
		lo, hi = frappe.db.get_value("Temperature Class", tc, ["min_temp_celsius", "max_temp_celsius"]) or (None, None)
		comps = vehicle_doc.get("tms_compartments") or []
		if comps:
			return any(c.temperature_class == tc or (c.minimum_temperature is not None and c.maximum_temperature is not None and flt(c.minimum_temperature) <= flt(lo) and flt(c.maximum_temperature) >= flt(hi)) for c in comps)
		return bool(vehicle_doc.get("tms_temperature_controlled"))

	def vehicle_constraints(self, run, row):
		start, end = _day(run)
		why = self._vehicle_blocked(row.vehicle, getdate(start))
		if why:
			return {"excluded": why}
		from quantbit_3pl.ils_tms.assignments import resource_windows
		busy = [(get_datetime(w.start), get_datetime(w.end or add_to_date(w.start, hours=8))) for w in resource_windows("vehicle", row.vehicle, row.get("existing_trip"), S12_SKIP, near=start) if w.start]
		gaps = av.free_gaps(busy, start, end)
		limit = cint(_tset("max_driving_minutes_per_day")) or None
		notes, dg_driver = [], True
		if row.driver:
			ds = self.driver_state(row.driver, run, override=bool(row.get("driver_override")), exclude_trip=row.get("existing_trip"))
			if not ds["ok"]:
				return {"excluded": ds["reason"]}
			if ds["needs_confirm"]:
				return {"excluded": " ".join(ds["soft"]) + " " + _("Confirm the warning or choose another driver.")}
			if ds["soft"]:
				notes.append(_("Driver warning accepted: {0}").format(row.get("override_reason") or "-"))
			gaps = av.intersect(gaps, ds["gaps"])
			limit, dg_driver = ds["minutes_left"], ds["dg"]
		elif limit:
			notes.append(_("No driver chosen: planned within the daily limit of {0} min.").format(limit))
		gap = av.longest(gaps, 30)
		if not gap:
			return {"excluded": _("{0} has no free time on {1} (already booked on other trips).").format(row.vehicle, getdate(start))}
		vdoc = frappe.get_doc("Vehicle", row.vehicle)
		vt = frappe.db.get_value("Transport Vehicle Type", vdoc.tms_vehicle_type, ["maximum_weight", "length", "height"], as_dict=True) or {}
		provides = set()
		if vdoc.get("tms_hazardous_allowed"):
			provides.add("dg")
		if dg_driver:
			provides.add("dgdriver")
		classes = run.flags.get("tms_temp_classes")
		if classes is None:
			refs = [r.transport_job for r in run.jobs if r.transport_job]
			classes = run.flags.tms_temp_classes = set(frappe.get_all("Transport Job", filters={"name": ["in", refs or [""]], "temperature_class": ["is", "set"]}, pluck="temperature_class"))
		provides |= {f"temp:{tc}" for tc in classes if self._temp_ok(vdoc, tc)}
		if gap[1] - gap[0] < end - start:
			notes.append(_("Available {0} to {1} (other trips booked).").format(gap[0].strftime("%H:%M"), gap[1].strftime("%H:%M")))
		return {"shift_start": gap[0], "shift_end": gap[1], "max_route_minutes": limit or 0, "provides": provides,
			"specs": {"weight": flt(vt.get("maximum_weight")), "length": flt(vt.get("length")), "height": flt(vt.get("height"))}, "note": " ".join(notes)}

	def job_constraints(self, run, row):
		if not row.transport_job:
			return {}
		if row.get("locked_on_trip"):
			return {"blocked": _("Already on trip {0} ({1}), which can no longer be changed.").format(row.existing_trip, row.trip_status)}
		j = frappe.db.get_value("Transport Job", row.transport_job, ["dangerous_goods_classification", "temperature_class", "destination", "transport_request", "commercial_lock", "route"], as_dict=True)
		if not j:
			return {"blocked": _("Transport Job {0} no longer exists.").format(row.transport_job)}
		if cint(_tset("require_commercial_lock_before_trip")) and not cint(j.commercial_lock):
			return {"blocked": _("The commercial terms are not locked yet, and Transport Settings require that before a trip.")}
		out = {"needs": set(), "notes": []}
		if j.dangerous_goods_classification:
			out["needs"] |= {"dg", "dgdriver"}
			out["segregation"] = frappe.db.get_value("Dangerous Goods Classification", j.dangerous_goods_classification, "segregation_group")
		if j.temperature_class:
			out["needs"].add(f"temp:{j.temperature_class}")
			out["temp_class"] = j.temperature_class
		# S21 is a dispatch gate: it cannot change the plan, but the planner should know before the trip is made.
		req = frappe.db.get_value("Transport Request", j.transport_request, ["transit_permit_number", "route"], as_dict=True) if j.transport_request else None
		if req and not req.transit_permit_number and (req.route or j.route) and frappe.db.get_value("Transport Route", req.route or j.route, "cross_border"):
			out["notes"].append(_("Cross-border job without a transit permit: dispatch will be blocked (S21)."))
		# S77 / S78: the delivery point's vehicle and hours limits
		locations = {j.destination} | set(frappe.get_all("Transport Request Stop", filters={"parent": j.transport_request, "stop_type": ["in", DROPS]}, pluck="location") if j.transport_request else [])
		enforce = _tset("tms_outlet_access_enforcement", "Block") != "Warn"
		allowed, limits = None, {}
		for loc in filter(None, locations):
			L = frappe.db.get_value("Logistics Location", loc, ["tms_access_time_from", "tms_access_time_to", "tms_working_days", "tms_closed_days", "tms_max_vehicle_length", "tms_max_vehicle_height", "tms_max_vehicle_weight"], as_dict=True)
			if not L:
				continue
			types = set(frappe.get_all("Transport Allowed Vehicle Type", filters={"parent": loc, "parenttype": "Logistics Location"}, pluck="vehicle_type"))
			if types:
				allowed = types if allowed is None else allowed & types
			for key, field in (("weight", "tms_max_vehicle_weight"), ("length", "tms_max_vehicle_length"), ("height", "tms_max_vehicle_height")):
				if flt(L.get(field)):
					limits[key] = min(limits.get(key, 1e18), flt(L.get(field)))
			day = get_datetime(run.plan_start)
			closed = {x.strip() for x in (L.tms_closed_days or "").split(",") if x.strip()}
			working = {x.strip() for x in (L.tms_working_days or "").split(",") if x.strip()}
			if day.strftime("%A") in closed or (working and day.strftime("%A") not in working):
				if _tset("tms_receiving_hours_enforcement", "Block") != "Warn":
					return {"blocked": _("{0} is closed on {1}, so it cannot receive on the plan date (S78).").format(loc, day.strftime("%A"))}
				out["notes"].append(_("{0} is closed on {1}.").format(loc, day.strftime("%A")))
			elif L.tms_access_time_from or L.tms_access_time_to:
				d0 = day.date()
				lo = datetime.combine(d0, get_datetime(f"2000-01-01 {L.tms_access_time_from}").time()) if L.tms_access_time_from else None
				hi = datetime.combine(d0, get_datetime(f"2000-01-01 {L.tms_access_time_to}").time()) if L.tms_access_time_to else None
				if _tset("tms_receiving_hours_enforcement", "Block") != "Warn":
					out["delivery_window"] = (lo, hi)
		if enforce:
			out["allowed_types"], out["max_vehicle"] = allowed, limits
		elif allowed or limits:
			out["notes"].append(_("Delivery point has vehicle access limits (S77 set to warn only)."))
		return out

	def load_vehicles(self, run):
		rows = frappe.get_all("Vehicle", filters={"tms_active": 1, "tms_ownership": "Own", "tms_current_status": ["not in", BAD_VEHICLE_STATUS]},
			or_filters=[["tms_company", "=", run.company], ["tms_company", "is", "not set"]], fields=["name", "tms_default_driver"], limit=200)
		out, taken = [], set()
		for v in rows:
			ds = self.driver_state(v.tms_default_driver, run) if v.tms_default_driver and v.tms_default_driver not in taken else None
			driver = v.tms_default_driver if ds and ds["ok"] and not ds["soft"] else None
			taken.add(driver)
			out.append(self.vehicle_row(v.name, run, driver=driver))
		return out

	@staticmethod
	def _allocation(job, row):
		"""The part of the job this trip carries, as planned (the plan row holds what was still unallocated when loaded)."""
		doc = frappe.db.get_value("Transport Job", job, ["cargo_weight", "number_of_packages"], as_dict=True)
		weight = flt(row.weight) if row else flt(doc.cargo_weight)
		share = weight / flt(doc.cargo_weight) if flt(doc.cargo_weight) else 1
		return {"transport_job": job, "allocation_status": "Planned", "allocated_weight": weight,
			"allocated_volume": flt(row.volume) if row else 0, "number_of_packages": round(flt(doc.number_of_packages) * share, 3)}

	DROP_TYPES = ("Delivery", "Container Drop", "Empty Return")
	PICK_TYPES = ("Pickup", "Container Pickup")

	def _resequence(self, run, v, job_stops):
		"""A plan row that is tied to a draft trip does not create a new trip: it puts that trip's stops in the optimised order and refreshes its times."""
		trip = frappe.get_doc("Transport Trip", v.existing_trip)
		if trip.docstatus or trip.trip_status not in ("Draft", "Planned"):
			frappe.throw(_("Trip {0} is {1} and can no longer be re-sequenced.").format(trip.name, trip.trip_status))
		kind = lambda t: "Pickup" if t in self.PICK_TYPES else "Delivery"
		wanted = sorted((s.reference_name, s.stop_type, s.location) for s in job_stops)
		have = sorted((s.transport_job, kind(s.stop_type), s.location) for s in trip.stops)
		if wanted != have:
			frappe.throw(_("Trip {0} has stops this plan cannot reproduce (extra stops such as border, customs or rest, a different location, or a job with several drops). "
				"Re-sequence it by hand, or take its jobs out of the plan.").format(trip.name))
		pool = list(trip.stops)
		ordered = []
		for i, ps in enumerate(job_stops, 1):
			match = next(st for st in pool if (st.transport_job, kind(st.stop_type), st.location) == (ps.reference_name, ps.stop_type, ps.location))
			pool.remove(match)
			match.sequence, match.planned_arrival, match.planned_departure = i, ps.planned_arrival, ps.planned_departure
			ordered.append(match)
		trip.set("stops", ordered)
		first, last = job_stops[0], job_stops[-1]
		km = sum(flt(s.leg_distance_km) for s in run.results if s.vehicle == v.vehicle)
		mins = sum(flt(s.leg_minutes) for s in run.results if s.vehicle == v.vehicle)
		trip.update({"planned_start": first.planned_arrival or run.plan_start, "planned_end": last.planned_departure, "planned_distance": km,
			"route_plan_run": run.name, "optimised": 1, "optimised_distance": km, "optimised_duration": mins, "origin": first.location, "destination": last.location})
		if v.driver and v.driver != trip.driver:
			trip.driver = v.driver
		try:
			trip.save()
		except frappe.ValidationError as e:
			frappe.throw(_("Re-sequencing trip {0} was refused: {1}").format(trip.name, frappe.utils.strip_html(str(e)) or e.__class__.__name__))
		return trip

	def accept(self, run):
		"""One draft Transport Trip per vehicle. A vehicle tied to a draft trip gets that trip re-sequenced instead. Returns [(doctype, name, what)]."""
		by_vehicle: dict[str, list] = {}
		for r in run.results:
			by_vehicle.setdefault(r.vehicle, []).append(r)
		made = []
		vehicles = {v.vehicle: v for v in run.vehicles}
		planned = {r.transport_job: r for r in run.jobs}
		nodriver = [veh for veh in by_vehicle if not (vehicles.get(veh) and vehicles[veh].driver)]
		if nodriver:
			frappe.throw(_("These vehicles have no driver on the plan, and a Transport Trip needs one: {0}. Set the drivers on the Vehicles table and accept again.").format(", ".join(nodriver)))
		for vehicle, stops in by_vehicle.items():
			v = vehicles.get(vehicle)
			job_stops = [s for s in stops if s.stop_type in (PICKUP, DELIVERY) and s.reference_name]
			if not job_stops:
				continue
			if v and v.existing_trip:
				trip, what = self._resequence(run, v, job_stops), "re-sequenced"
			else:
				first, last = job_stops[0], job_stops[-1]
				trip = frappe.get_doc({
					"doctype": "Transport Trip", "trip_date": run.plan_date, "trip_type": "Own Fleet", "company": run.company, "vehicle": vehicle,
					"vehicle_type": v.vehicle_type or frappe.db.get_value("Vehicle", vehicle, "tms_vehicle_type"), "driver": v.driver,
					"origin": first.location, "destination": last.location, "planned_start": first.planned_arrival or run.plan_start,
					"planned_end": last.planned_departure, "planned_distance": sum(flt(s.leg_distance_km) for s in stops),
					"route_plan_run": run.name, "optimised": 1, "optimised_distance": sum(flt(s.leg_distance_km) for s in stops),
					"optimised_duration": sum(flt(s.leg_minutes) for s in stops),
					"allocations": [self._allocation(j, planned.get(j)) for j in dict.fromkeys(s.reference_name for s in job_stops)],
					"stops": [{"sequence": i, "stop_type": s.stop_type, "location": s.location, "transport_job": s.reference_name, "stop_status": "Planned",
						"planned_arrival": s.planned_arrival, "planned_departure": s.planned_departure} for i, s in enumerate(job_stops, 1)],
				})
				try:
					trip.insert()
				except frappe.ValidationError as e:
					# the trip's own rules (S11, S12, S22, S89, ...) speak; say which vehicle they refer to so the planner knows what to change
					frappe.throw(_("Trip for vehicle {0} was refused: {1}").format(vehicle, frappe.utils.strip_html(str(e)) or e.__class__.__name__))
				what = "created"
			if v and v.get("driver_override"):
				trip.add_comment("Comment", _("Route plan {0}: the planner continued with driver {1} after a warning. Reason: {2}. Dispatch still applies the S18 gate.").format(run.name, v.driver, v.override_reason or "-"))
			made.append(("Transport Trip", trip.name, what))
		return made
