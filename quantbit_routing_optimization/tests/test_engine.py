"""Engine tests. They need no site: `python -m unittest quantbit_routing_optimization.tests.test_engine`."""
import unittest
from unittest import mock

from quantbit_routing_optimization.engine.models import Job, Point, Problem, Vehicle
from quantbit_routing_optimization.engine.providers.base import ProviderUnavailable
from quantbit_routing_optimization.engine.providers.haversine import HaversineProvider, km_between
from quantbit_routing_optimization.engine.providers.osrm import OSRMProvider
from quantbit_routing_optimization.engine.solver import solve

DEPOT = Point("D", 25.2, 55.27)


def P(k, i, j=0):
	return Point(k, 25.2 + 0.05 * i, 55.27 + 0.03 * i + j)


def run(jobs, vehicles, **kw):
	h = HaversineProvider({})
	return solve(Problem(jobs, vehicles, time_limit_seconds=1, **kw), lambda c: h.matrix(c))


def truck(id, cap=7000, **kw):
	return Vehicle(id, DEPOT, DEPOT, capacity_weight=cap, shift=(0, 12 * 60), **kw)


class TestOpenEnd(unittest.TestCase):
	def _job(self):
		return Job("J1", P("a", 3), P("b", 6), weight=10)

	def test_open_end_route_stops_at_last_delivery_and_is_shorter(self):
		closed = run([self._job()], [truck("T1")])
		opened = run([self._job()], [truck("T1", open_end=True)])
		self.assertEqual(opened.routes["T1"][-1].kind, "Delivery")
		self.assertEqual(closed.routes["T1"][-1].kind, "End")
		self.assertLess(opened.total_km, closed.total_km)

	def test_open_end_lets_a_job_fit_a_short_driving_limit(self):
		# Out and back is about 148 min of driving; one way is about 74 min, which fits a 120 minute limit.
		far = Job("F", P("a", 4), P("b", 6), weight=10)
		both = run([far], [truck("T1", max_route_minutes=120)])
		one_way = run([far], [truck("T1", max_route_minutes=120, open_end=True)])
		self.assertEqual(len(both.unassigned), 1)
		self.assertEqual(one_way.unassigned, [])


class TestHaversine(unittest.TestCase):
	def test_distance_known(self):
		self.assertAlmostEqual(km_between((25.2, 55.27), (25.2, 56.27)), 100.7, delta=1)

	def test_matrix_shape_and_symmetry(self):
		m = HaversineProvider({"detour_factor": 1.0, "avg_speed_kmph_fallback": 60}).matrix([(0, 0), (0, 1), (1, 1)])
		self.assertEqual(len(m.distances_m), 3)
		self.assertEqual(m.distances_m[0][1], m.distances_m[1][0])
		self.assertEqual(m.distances_m[2][2], 0)


class TestSolver(unittest.TestCase):
	def test_capacity_is_never_exceeded(self):
		jobs = [Job(f"J{i}", P(f"p{i}", i), P(f"d{i}", i, 0.3), weight=3000) for i in range(4)]
		s = run(jobs, [truck("V1"), truck("V2")])
		self.assertFalse(s.unassigned)
		for stops in s.routes.values():
			self.assertTrue(all(x.load_weight <= 7000 for x in stops))

	def test_pickup_comes_before_delivery_on_same_vehicle(self):
		s = run([Job("J", P("p", 1), P("d", 2), weight=10)], [truck("V1"), truck("V2")])
		(stops,) = s.routes.values()
		kinds = [(x.kind, x.job) for x in stops if x.job]
		self.assertEqual(kinds, [("Pickup", "J"), ("Delivery", "J")])

	def test_oversize_and_wrong_type_are_explained(self):
		jobs = [Job("BIG", P("p", 1), P("d", 2), weight=99999), Job("REEF", P("p", 1), P("d", 2), vehicle_type="Reefer")]
		s = run(jobs, [truck("V1", vehicle_type="Truck")])
		reasons = dict(s.unassigned)
		self.assertIn("larger than every eligible vehicle", reasons["BIG"])
		self.assertIn("Reefer", reasons["REEF"])

	def test_impossible_time_window_leaves_job_out_not_the_run(self):
		ok = Job("OK", P("p", 1), P("d", 2), weight=1)
		late = Job("LATE", P("p2", 3), P("d2", 4), weight=1, delivery_window=(0, 5))  # 5 minutes is not enough to get there
		s = run([ok, late], [truck("V1")])
		self.assertEqual([j for j, _ in s.unassigned], ["LATE"])
		self.assertTrue(s.routes)

	def test_shift_length_limits_work(self):
		jobs = [Job(f"J{i}", P(f"p{i}", i), P(f"d{i}", i, 0.4), weight=1, pickup_service=30, delivery_service=30) for i in range(6)]
		v = Vehicle("V1", DEPOT, DEPOT, shift=(0, 120))
		s = run(jobs, [v])
		self.assertTrue(s.unassigned, "two hours cannot fit six jobs")
		for stops in s.routes.values():
			self.assertLessEqual(stops[-1].arrival_min, 120.01)

	def test_lifo_means_no_crossing_loads(self):
		# Four jobs on one truck. Without the rule the cheapest tour may load A, B then drop A first; with it, drops are last-in-first-out.
		jobs = [Job(f"J{i}", P(f"p{i}", i, 0.01 * i), P(f"d{i}", 5 - i, 0.5 + 0.01 * i), weight=10) for i in range(4)]
		s = run(jobs, [truck("V1")], lifo=True)
		self.assertFalse(s.unassigned)
		stack = []
		for x in next(iter(s.routes.values())):
			if x.kind == "Pickup":
				stack.append(x.job)
			elif x.kind == "Delivery":
				self.assertEqual(stack[-1], x.job, "dropped from under a later-loaded job")
				stack.pop()

	def test_sharing_rules_keep_jobs_apart(self):
		def job(i, group, sharing):
			return Job(f"J{i}", P(f"p{i}", i), P(f"d{i}", i, 0.3), weight=1, group=group, sharing=sharing)
		# two customers that may not mix, one job that must ride alone, two of the same customer that may share
		jobs = [job(0, "A", "Same Group Only"), job(1, "B", "Same Group Only"), job(2, "A", "Same Group Only"), job(3, "C", "Alone")]
		s = run(jobs, [truck("V1"), truck("V2"), truck("V3")])
		self.assertFalse(s.unassigned)
		by_vehicle = {v: {x.job for x in r if x.job} for v, r in s.routes.items()}
		for jobs_on in by_vehicle.values():
			self.assertLessEqual(len({{"J0": "A", "J1": "B", "J2": "A", "J3": "C"}[j] for j in jobs_on}), 1)
			if "J3" in jobs_on:
				self.assertEqual(jobs_on, {"J3"})

	def test_no_vehicles_or_jobs(self):
		self.assertEqual(run([Job("J", P("p", 1), P("d", 2))], []).unassigned[0][0], "J")
		self.assertEqual(run([], [truck("V1")]).routes, {})

	def test_cost_objective_prefers_cheaper_vehicle(self):
		s = run([Job("J", P("p", 1), P("d", 2), weight=1)], [truck("DEAR", cost_per_km=9), truck("CHEAP", cost_per_km=1)], objective="Minimise Cost")
		self.assertEqual(list(s.routes), ["CHEAP"])


class TestRules(unittest.TestCase):
	def _job(self, i, **kw):
		return Job(f"J{i}", P(f"p{i}", i), P(f"d{i}", i, 0.3), weight=1, **kw)

	def test_dg_job_needs_a_dg_vehicle_and_certified_driver(self):
		job = self._job(1, needs=frozenset({"dg", "dgdriver"}))
		plain, dg_no_driver, full = truck("A"), truck("B", provides=frozenset({"dg"})), truck("C", provides=frozenset({"dg", "dgdriver"}))
		self.assertIn("dangerous", dict(run([job], [plain]).unassigned)["J1"])
		self.assertIn("certificate", dict(run([job], [dg_no_driver]).unassigned)["J1"])
		self.assertEqual(list(run([job], [plain, dg_no_driver, full]).routes), ["C"])

	def test_temperature_job_needs_a_capable_vehicle(self):
		job = self._job(1, needs=frozenset({"temp:Chilled"}))
		s = run([job], [truck("DRY"), truck("COLD", provides=frozenset({"temp:Chilled"}))])
		self.assertEqual(list(s.routes), ["COLD"])
		self.assertIn("Chilled", dict(run([job], [truck("DRY")]).unassigned)["J1"])

	def test_delivery_point_vehicle_type_and_size_limits(self):
		small = truck("SMALL", vehicle_type="3T", specs={"weight": 3000})
		big = truck("BIG", vehicle_type="10T", specs={"weight": 10000})
		by_type = run([self._job(1, allowed_types=frozenset({"3T"}))], [big, small])
		self.assertEqual(list(by_type.routes), ["SMALL"])
		by_size = run([self._job(1, max_vehicle={"weight": 3000})], [big, small])
		self.assertEqual(list(by_size.routes), ["SMALL"])
		self.assertIn("limits vehicle weight", dict(run([self._job(1, max_vehicle={"weight": 3000})], [big]).unassigned)["J1"])

	def test_dg_segregation_and_temperature_classes_never_share(self):
		jobs = [self._job(0, segregation="FLAMMABLE"), self._job(1, segregation="OXIDISER"), self._job(2, temp_class="Frozen"), self._job(3, temp_class="Chilled")]
		s = run(jobs, [truck("V1"), truck("V2"), truck("V3"), truck("V4")])
		self.assertFalse(s.unassigned)
		for stops in s.routes.values():
			ids = {x.job for x in stops if x.job}
			self.assertFalse({"J0", "J1"} <= ids, "different segregation groups shared a vehicle")
			self.assertFalse({"J2", "J3"} <= ids, "different temperature classes shared a vehicle")

	def test_route_length_limit_from_driver_hours(self):
		jobs = [Job(f"J{i}", P(f"p{i}", i), P(f"d{i}", i, 0.4), weight=1, pickup_service=20, delivery_service=20) for i in range(5)]
		s = run(jobs, [truck("V1", max_route_minutes=150)])
		for stops in s.routes.values():
			self.assertLessEqual(stops[-1].arrival_min - stops[0].arrival_min, 150.01)
		self.assertTrue(s.unassigned)


class TestAvailability(unittest.TestCase):
	def setUp(self):
		from datetime import datetime
		self.d = lambda h, m=0: datetime(2026, 12, 18, h, m)

	def test_gaps_around_bookings(self):
		from quantbit_routing_optimization.availability import free_gaps
		gaps = free_gaps([(self.d(8), self.d(10)), (self.d(13), self.d(15))], self.d(6), self.d(22))
		self.assertEqual(gaps, [(self.d(6), self.d(8)), (self.d(10), self.d(13)), (self.d(15), self.d(22))])

	def test_rest_extends_a_booking(self):
		from quantbit_routing_optimization.availability import free_gaps
		gaps = free_gaps([(self.d(8), self.d(10))], self.d(6), self.d(22), rest_minutes=60)
		self.assertEqual(gaps, [(self.d(6), self.d(8)), (self.d(11), self.d(22))])

	def test_booking_before_the_day_still_needs_rest(self):
		from quantbit_routing_optimization.availability import free_gaps
		gaps = free_gaps([(self.d(2), self.d(6))], self.d(6), self.d(22), rest_minutes=90)
		self.assertEqual(gaps, [(self.d(7, 30), self.d(22))])

	def test_fully_booked_day_has_no_gap(self):
		from quantbit_routing_optimization.availability import free_gaps, longest
		self.assertIsNone(longest(free_gaps([(self.d(5), self.d(23))], self.d(6), self.d(22)), 30))

	def test_intersect_and_longest(self):
		from quantbit_routing_optimization.availability import intersect, longest
		both = intersect([(self.d(6), self.d(12)), (self.d(14), self.d(20))], [(self.d(9), self.d(16))])
		self.assertEqual(both, [(self.d(9), self.d(12)), (self.d(14), self.d(16))])
		self.assertEqual(longest(both), (self.d(9), self.d(12)))
		self.assertIsNone(longest(both, 400))


class TestOSRM(unittest.TestCase):
	def _resp(self, n, code="Ok"):
		r = mock.Mock()
		r.raise_for_status = lambda: None
		r.json = lambda: {"code": code, "durations": [[0 if i == j else 60 for j in range(n)] for i in range(n)],
			"distances": [[0 if i == j else 1000 for j in range(n)] for i in range(n)]}
		return r

	def test_matrix_is_chunked_and_assembled(self):
		coords = [(25 + i * 0.01, 55) for i in range(5)]
		calls = []

		def fake_get(url, timeout):
			calls.append(url)
			src = url.split("sources=")[1].split("&")[0].split(";")
			dst = url.split("destinations=")[1].split(";")
			r = mock.Mock(); r.raise_for_status = lambda: None
			r.json = lambda: {"code": "Ok", "durations": [[60.0] * len(dst) for _ in src], "distances": [[1000.0] * len(dst) for _ in src]}
			return r

		with mock.patch("requests.get", fake_get):
			m = OSRMProvider({"osrm_base_url": "http://x", "osrm_matrix_chunk": 2}).matrix(coords)
		self.assertGreater(len(calls), 1)
		self.assertEqual(m.durations_s[0][4], 60.0)
		self.assertEqual(len(m.distances_m), 5)

	def test_server_down_raises_provider_unavailable(self):
		import requests
		with mock.patch("requests.get", side_effect=requests.ConnectionError("refused")):
			with self.assertRaises(ProviderUnavailable):
				OSRMProvider({}).matrix([(0, 0), (0, 1)])

	def test_no_road_between_points_is_reported(self):
		r = mock.Mock(); r.raise_for_status = lambda: None
		r.json = lambda: {"code": "Ok", "durations": [[0, None], [None, 0]], "distances": [[0, None], [None, 0]]}
		with mock.patch("requests.get", return_value=r):
			with self.assertRaises(ProviderUnavailable) as cm:
				OSRMProvider({}).matrix([(0, 0), (0, 1)])
		self.assertIn("no road", str(cm.exception))


if __name__ == "__main__":
	unittest.main()
