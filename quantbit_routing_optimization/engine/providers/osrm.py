import requests

from .base import MatrixProvider, MatrixResult, ProviderUnavailable


class OSRMProvider(MatrixProvider):
	"""Talks to a self-hosted osrm-routed. OSRM has no live traffic, so depart_at is ignored."""
	name = "OSRM"

	def _base(self):
		return (self.settings.get("osrm_base_url") or "http://127.0.0.1:5000").rstrip("/")

	def _profile(self, vehicle_profile):
		return vehicle_profile or self.settings.get("osrm_profile") or "driving"

	def _get(self, url):
		try:
			r = requests.get(url, timeout=int(self.settings.get("osrm_timeout_seconds") or 30))
			r.raise_for_status()
			data = r.json()
		except (requests.RequestException, ValueError) as e:
			raise ProviderUnavailable(f"OSRM at {self._base()} did not answer: {e}") from e
		if data.get("code") != "Ok":
			raise ProviderUnavailable(f"OSRM refused the request: {data.get('code')} {data.get('message', '')}")
		return data

	@staticmethod
	def _lnglat(coords):
		return ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng in coords)

	def matrix(self, coords, depart_at=None, vehicle_profile=None):
		n = len(coords)
		chunk = max(2, int(self.settings.get("osrm_matrix_chunk") or 100))
		dur = [[0.0] * n for _ in range(n)]
		dist = [[0.0] * n for _ in range(n)]
		profile = self._profile(vehicle_profile)
		# OSRM caps coordinates per /table call, so big plans are filled block by block (sources x destinations).
		blocks = [(s, d) for s in range(0, n, chunk) for d in range(0, n, chunk)]
		for s0, d0 in blocks:
			src = list(range(s0, min(n, s0 + chunk)))
			dst = list(range(d0, min(n, d0 + chunk)))
			used = list(dict.fromkeys(src + dst))
			pos = {g: i for i, g in enumerate(used)}
			url = (f"{self._base()}/table/v1/{profile}/{self._lnglat([coords[g] for g in used])}"
				f"?annotations=duration,distance&sources={';'.join(str(pos[g]) for g in src)}&destinations={';'.join(str(pos[g]) for g in dst)}")
			data = self._get(url)
			for a, g in enumerate(src):
				for b, h in enumerate(dst):
					d, m = data["durations"][a][b], data["distances"][a][b]
					if d is None or m is None:
						raise ProviderUnavailable(f"OSRM found no road between point {g} and point {h}. Check both coordinates are near a road in the loaded map.")
					dur[g][h], dist[g][h] = d, m
		return MatrixResult(dur, dist, self.name)

	def geometry(self, coords, depart_at=None):
		if len(coords) < 2:
			return None
		url = f"{self._base()}/route/v1/{self._profile(None)}/{self._lnglat(coords)}?overview=full&geometries=geojson"
		data = self._get(url)
		return [(lat, lng) for lng, lat in data["routes"][0]["geometry"]["coordinates"]]
