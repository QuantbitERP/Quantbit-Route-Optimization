import math

from .base import MatrixProvider, MatrixResult

EARTH_M = 6_371_000


def km_between(a, b) -> float:
	(la1, lo1), (la2, lo2) = a, b
	p1, p2 = math.radians(la1), math.radians(la2)
	dphi, dl = p2 - p1, math.radians(lo2 - lo1)
	h = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
	return 2 * EARTH_M * math.asin(math.sqrt(h)) / 1000


class HaversineProvider(MatrixProvider):
	"""Straight line x detour factor. Needs no server, so it is the safe fallback and the test provider."""
	name = "Haversine"

	def matrix(self, coords, depart_at=None, vehicle_profile=None):
		detour = float(self.settings.get("detour_factor") or 1.3)
		speed = float(self.settings.get("avg_speed_kmph_fallback") or 40)
		n = len(coords)
		dist = [[0.0] * n for _ in range(n)]
		dur = [[0.0] * n for _ in range(n)]
		for i in range(n):
			for j in range(n):
				if i != j:
					km = km_between(coords[i], coords[j]) * detour
					dist[i][j] = km * 1000
					dur[i][j] = km / speed * 3600
		return MatrixResult(dur, dist, self.name)
