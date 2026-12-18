"""Pickup-and-delivery vehicle routing on OR-Tools.

The solver is handed a Problem and a function that turns a list of coordinates into a MatrixResult. It never reads Frappe,
so it can be tested without a site and any matrix provider (road, straight line, or a future traffic source) can feed it.
"""
import time
from collections.abc import Callable

from .models import Problem, RouteStop, Solution

WEIGHT_SCALE = 100  # OR-Tools needs integers; kg to 0.01 kg
HORIZON_S = 14 * 24 * 3600
BIG = 10**12


def _ckey(p):
	return (round(p.lat, 6), round(p.lng, 6))


NEED_LABEL = {"dg": "a vehicle approved for dangerous goods", "dgdriver": "a driver with a valid dangerous-goods certificate"}


def why_not(job, v):
	"""None if the vehicle may carry the job at all, else the plain reason it may not."""
	if job.pinned_vehicle and v.id != job.pinned_vehicle:
		return f"It is tied to vehicle {job.pinned_vehicle} (its draft trip, or the vehicle you chose), which cannot take it on this plan."
	if job.vehicle_type and v.vehicle_type and v.vehicle_type != job.vehicle_type:
		return f"No vehicle of type {job.vehicle_type} was given."
	missing = sorted(job.needs - v.provides)
	if missing:
		label = NEED_LABEL.get(missing[0]) or (f"a vehicle that can hold temperature class {missing[0][5:]}" if missing[0].startswith("temp:") else missing[0])
		return f"Needs {label}; none of the vehicles given has it."
	if job.allowed_types and v.vehicle_type not in job.allowed_types:
		return f"The delivery point accepts only vehicle types {', '.join(sorted(job.allowed_types))}."
	for key, limit in (job.max_vehicle or {}).items():
		if limit and v.specs.get(key, 0) > limit:
			return f"The delivery point limits vehicle {key} to {limit}, and every vehicle given is larger."
	if (v.capacity_weight and job.weight > v.capacity_weight) or (v.capacity_volume and job.volume > v.capacity_volume):
		return "The load is larger than every eligible vehicle can carry."
	return None


def solve(problem: Problem, matrix_fn: Callable, depart_at=None) -> Solution:
	from ortools.constraint_solver import pywrapcp, routing_enums_pb2

	t0 = time.time()
	vehicles, jobs = problem.vehicles, problem.jobs
	sol = Solution()
	if not vehicles or not jobs:
		for j in jobs:
			sol.unassigned.append((j.id, "No vehicle was given." if not vehicles else "No job."))
		return sol

	# ---- which jobs can never be served, said up front so the planner gets a plain reason
	eligible: dict[str, list[int]] = {}
	live = []
	for j in jobs:
		reasons, ok = {}, []
		for i, v in enumerate(vehicles):
			why = why_not(j, v)
			if why:
				reasons[why] = reasons.get(why, 0) + 1
			else:
				ok.append(i)
		if not ok:
			# every distinct reason, most common first, so a near miss (right vehicle, wrong driver) is not hidden by the majority
			sol.unassigned.append((j.id, " | ".join(sorted(reasons, key=reasons.get, reverse=True)[:3])))
			continue
		eligible[j.id] = ok
		live.append(j)
	if not live:
		return sol

	# ---- nodes: depots first, then pickup/delivery nodes
	coords, cidx = [], {}

	def cref(p):
		k = _ckey(p)
		if k not in cidx:
			cidx[k] = len(coords)
			coords.append((p.lat, p.lng))
		return cidx[k]

	nodes = []  # dicts: coord, service_s, demand_w, demand_v, window, job, kind
	depot_of = {}

	def depot(p):
		k = _ckey(p)
		if k not in depot_of:
			depot_of[k] = len(nodes)
			nodes.append({"coord": cref(p), "service": 0, "w": 0, "v": 0, "window": None, "job": None, "kind": "Start", "point": p})
		return depot_of[k]

	starts = [depot(v.start) for v in vehicles]
	free_end = None
	if any(v.open_end for v in vehicles):
		# One shared dummy node that costs nothing to reach: a route using it simply stops at its last real stop.
		free_end = len(nodes)
		nodes.append({"coord": None, "service": 0, "w": 0, "v": 0, "window": None, "job": None, "kind": "Free", "point": None})
	ends = [free_end if v.open_end else depot(v.end) for v in vehicles]
	pairs = []
	for j in live:
		pi = len(nodes)
		nodes.append({"coord": cref(j.pickup), "service": max(1, int(j.pickup_service * 60)), "w": round(j.weight * WEIGHT_SCALE), "v": round(j.volume * WEIGHT_SCALE),
			"window": j.pickup_window, "job": j, "kind": "Pickup", "point": j.pickup})
		di = len(nodes)
		nodes.append({"coord": cref(j.delivery), "service": max(1, int(j.delivery_service * 60)), "w": -round(j.weight * WEIGHT_SCALE), "v": -round(j.volume * WEIGHT_SCALE),
			"window": j.delivery_window, "job": j, "kind": "Delivery", "point": j.delivery})
		pairs.append((j, pi, di))

	matrix = matrix_fn(coords)
	sol.provider, sol.traffic_applied = matrix.provider, matrix.traffic_applied
	dur, dist = matrix.durations_s, matrix.distances_m

	def secs(a, b):
		if nodes[a]["coord"] is None or nodes[b]["coord"] is None:
			return 0
		return int(round(dur[nodes[a]["coord"]][nodes[b]["coord"]]))

	def meters(a, b):
		if nodes[a]["coord"] is None or nodes[b]["coord"] is None:
			return 0
		return int(round(dist[nodes[a]["coord"]][nodes[b]["coord"]]))

	manager = pywrapcp.RoutingIndexManager(len(nodes), len(vehicles), starts, ends)
	routing = pywrapcp.RoutingModel(manager)

	def time_cb(fi, ti):
		a, b = manager.IndexToNode(fi), manager.IndexToNode(ti)
		return secs(a, b) + nodes[a]["service"]

	tcb = routing.RegisterTransitCallback(time_cb)
	routing.AddDimension(tcb, HORIZON_S, HORIZON_S, False, "Time")
	time_dim = routing.GetDimensionOrDie("Time")

	dcb = routing.RegisterTransitCallback(lambda fi, ti: meters(manager.IndexToNode(fi), manager.IndexToNode(ti)))

	# ---- cost per vehicle, by the chosen objective
	obj = problem.objective
	use_cost = obj == "Minimise Cost" and any(v.cost_per_km for v in vehicles)
	for vi, v in enumerate(vehicles):
		if use_cost:
			rate = v.cost_per_km or min((x.cost_per_km for x in vehicles if x.cost_per_km), default=1)
			cb = routing.RegisterTransitCallback(lambda fi, ti, rate=rate: int(meters(manager.IndexToNode(fi), manager.IndexToNode(ti)) / 1000 * rate * 100))
		elif obj == "Minimise Time":
			cb = tcb
		elif obj == "Balanced":
			cb = routing.RegisterTransitCallback(lambda fi, ti: meters(manager.IndexToNode(fi), manager.IndexToNode(ti)) + 8 * secs(manager.IndexToNode(fi), manager.IndexToNode(ti)))
		else:
			cb = dcb
		routing.SetArcCostEvaluatorOfVehicle(cb, vi)

	# ---- capacity
	for name, key, cap_attr in (("Weight", "w", "capacity_weight"), ("Volume", "v", "capacity_volume")):
		demand = routing.RegisterUnaryTransitCallback(lambda fi, key=key: nodes[manager.IndexToNode(fi)][key])
		caps = [round(getattr(v, cap_attr) * WEIGHT_SCALE) if getattr(v, cap_attr) else BIG for v in vehicles]
		routing.AddDimensionWithVehicleCapacity(demand, 0, caps, True, name)
	wdim = routing.GetDimensionOrDie("Weight")

	# ---- shifts and route length
	for vi, v in enumerate(vehicles):
		s, e = int(max(0, v.shift[0]) * 60), int(max(v.shift[0], v.shift[1]) * 60)
		time_dim.CumulVar(routing.Start(vi)).SetRange(s, e)
		time_dim.CumulVar(routing.End(vi)).SetRange(s, e)
		if v.max_route_minutes:
			time_dim.SetSpanUpperBoundForVehicle(int(v.max_route_minutes * 60), vi)

	solver = routing.solver()
	for j, pi, di in pairs:
		for idx in (manager.NodeToIndex(pi), manager.NodeToIndex(di)):
			routing.VehicleVar(idx).SetValues([-1] + eligible[j.id])
		p, d = manager.NodeToIndex(pi), manager.NodeToIndex(di)
		for n, ix in ((nodes[pi], p), (nodes[di], d)):
			if n["window"]:
				lo, hi = int(max(0, n["window"][0]) * 60), int(max(0, n["window"][1]) * 60)
				time_dim.CumulVar(ix).SetRange(lo, max(lo, hi))
		routing.AddPickupAndDelivery(p, d)
		solver.Add(routing.VehicleVar(p) == routing.VehicleVar(d))
		solver.Add(time_dim.CumulVar(p) <= time_dim.CumulVar(d))
		solver.Add(routing.ActiveVar(p) == routing.ActiveVar(d))
		routing.AddDisjunction([p], problem.unassigned_penalty * max(1, j.priority))
		routing.AddDisjunction([d], 0)

	# ---- who may share a vehicle: a job that must ride alone, or only with its own group, is kept off vehicles with others
	def apart(a, b):
		if a.sharing == "Alone" or b.sharing == "Alone":
			return True
		if a.segregation and b.segregation and a.segregation != b.segregation:
			return True  # S17: dangerous goods of different segregation groups
		if a.temp_class and b.temp_class and a.temp_class != b.temp_class:
			return True  # S17: different temperature classes
		return "Same Group Only" in (a.sharing, b.sharing) and a.group != b.group

	for i, (a, pa, da) in enumerate(pairs):
		for b, pb, db in pairs[i + 1:]:
			if apart(a, b):
				ia, ib = manager.NodeToIndex(pa), manager.NodeToIndex(pb)
				# different vehicles, or at least one of the two not served at all
				solver.Add(solver.Sum([solver.IsDifferentVar(routing.VehicleVar(ia), routing.VehicleVar(ib)), 1 - routing.ActiveVar(ia), 1 - routing.ActiveVar(ib)]) >= 1)

	if problem.lifo:
		# Loading is a stack: for jobs i, j on one vehicle, forbid p_i < p_j < d_i < d_j (j is loaded on top of i, then i is dropped from underneath it).
		# Compared on route position, which is exact, not on clock time.
		routing.AddConstantDimension(1, len(nodes) + 2, True, "Position")
		pos = routing.GetDimensionOrDie("Position")
		at = lambda n: pos.CumulVar(manager.NodeToIndex(n))
		for a, pa, da in pairs:
			for b, pb, db in pairs:
				if a is b:
					continue
				# Not crossing means at least one of: b loaded before a, a dropped before b is loaded, b dropped before a, or different vehicles.
				safe = [solver.IsLessVar(at(pb), at(pa)), solver.IsLessVar(at(da), at(pb)), solver.IsLessVar(at(db), at(da)),
					solver.IsDifferentVar(routing.VehicleVar(manager.NodeToIndex(pa)), routing.VehicleVar(manager.NodeToIndex(pb)))]
				solver.Add(solver.Sum(safe) >= 1)

	params = pywrapcp.DefaultRoutingSearchParameters()
	params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
	params.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
	params.time_limit.FromSeconds(max(1, int(problem.time_limit_seconds)))
	assignment = routing.SolveWithParameters(params)
	sol.solver_seconds = round(time.time() - t0, 2)
	if not assignment:
		for j in live:
			sol.unassigned.append((j.id, "The solver found no feasible plan. Check shifts, time windows and capacities."))
		return sol

	# ---- read the answer
	assigned = set()
	for vi, v in enumerate(vehicles):
		idx = routing.Start(vi)
		if routing.IsEnd(assignment.Value(routing.NextVar(idx))):
			continue
		stops, prev, seq = [], None, 1
		while True:
			node = manager.IndexToNode(idx)
			n = nodes[node]
			arrive = assignment.Value(time_dim.CumulVar(idx)) / 60
			load = (assignment.Value(wdim.CumulVar(idx)) + n["w"]) / WEIGHT_SCALE
			leg_km = leg_min = 0
			if prev is not None:
				leg_km, leg_min = meters(prev, node) / 1000, secs(prev, node) / 60
			is_end = routing.IsEnd(idx)
			if is_end and n["kind"] == "Free":
				break  # open-ended route: it stops at the previous real stop
			kind = "End" if is_end else n["kind"]
			stops.append(RouteStop(vehicle=v.id, sequence=seq, kind=kind, point=n["point"], job=n["job"].id if n["job"] else None,
				arrival_min=arrive, departure_min=arrive + n["service"] / 60, leg_km=round(leg_km, 3), leg_min=round(leg_min, 1), load_weight=round(load, 2)))
			if n["job"]:
				assigned.add(n["job"].id)
			if is_end:
				break
			prev, seq = node, seq + 1
			idx = assignment.Value(routing.NextVar(idx))
		sol.routes[v.id] = stops
		km = sum(s.leg_km for s in stops)
		sol.total_km += km
		sol.total_min += stops[-1].arrival_min - stops[0].arrival_min
		sol.total_cost += km * v.cost_per_km
	sol.total_km, sol.total_min, sol.total_cost = round(sol.total_km, 2), round(sol.total_min, 1), round(sol.total_cost, 2)
	for j in live:
		if j.id not in assigned:
			sol.unassigned.append((j.id, "Left out: no vehicle was free to take it within its time windows, shift length, capacity and sharing rules. Add vehicles or lengthen the shift."))
	return sol
