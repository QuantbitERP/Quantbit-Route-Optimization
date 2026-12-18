"""The contract every distance/time source follows. The solver sees only this, so a traffic-aware source is a new subclass and nothing else."""
from dataclasses import dataclass
from datetime import datetime


class ProviderUnavailable(Exception):
	"""The source cannot answer now (down, not configured, over quota). The caller may fall back to the next one."""


@dataclass
class MatrixResult:
	durations_s: list[list[float]]
	distances_m: list[list[float]]
	provider: str
	traffic_applied: bool = False


class MatrixProvider:
	name = "base"
	supports_traffic = False

	def __init__(self, settings: dict | None = None):
		self.settings = settings or {}

	def matrix(self, coords: list[tuple[float, float]], depart_at: datetime | None = None, vehicle_profile: str | None = None) -> MatrixResult:
		"""coords are (lat, lng). depart_at and vehicle_profile are passed for providers that use them; others ignore them."""
		raise NotImplementedError

	def geometry(self, coords: list[tuple[float, float]], depart_at: datetime | None = None) -> list[tuple[float, float]] | None:
		"""Road polyline through the ordered coords for a map preview, or None if this provider cannot draw one."""
		return None

	def eta(self, coords: list[tuple[float, float]], depart_at: datetime | None = None) -> list[float] | None:
		"""Seconds from the first coord to each later one, with traffic if the provider has it. None = not supported (use matrix())."""
		return None
