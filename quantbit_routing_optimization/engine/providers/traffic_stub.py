"""Where a traffic source plugs in.

Nothing here calls a traffic API yet. To add one (Google, HERE, TomTom, Mapbox, or OSRM fed with segment-speed files):

1. Subclass MatrixProvider, set `supports_traffic = True`, and use `depart_at` in matrix() and eta().
2. Return MatrixResult(..., traffic_applied=True).
3. Register it from any app's hooks.py:
       quantbit_routing_providers = {"Google Traffic": "my_app.routing.GoogleTrafficProvider"}
4. Choose it in Routing Settings > Traffic. No solver or TMS change is needed.

Until then, asking for traffic raises ProviderUnavailable and planning falls back to the road provider.
"""
from .base import MatrixProvider, ProviderUnavailable


class NoTrafficProvider(MatrixProvider):
	name = "None"
	supports_traffic = True

	def matrix(self, coords, depart_at=None, vehicle_profile=None):
		raise ProviderUnavailable("No traffic provider is installed. Planning uses free-flow times.")
