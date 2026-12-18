import frappe
from frappe.utils import cint, flt

from .base import MatrixProvider, ProviderUnavailable
from .haversine import HaversineProvider
from .osrm import OSRMProvider
from .traffic_stub import NoTrafficProvider

BUILTIN = {"Haversine": HaversineProvider, "OSRM": OSRMProvider, "None": NoTrafficProvider}


def provider_classes() -> dict:
	"""Built-in providers plus any an installed app registers with `quantbit_routing_providers = {"Name": "dotted.path.Class"}`."""
	found = dict(BUILTIN)
	for hook in frappe.get_hooks("quantbit_routing_providers") or []:
		for name, path in (hook or {}).items():
			try:
				found[name] = frappe.get_attr(path)
			except Exception:
				frappe.log_error(title=f"Routing provider {name} could not be loaded")
	return found


def settings_dict() -> dict:
	s = frappe.get_cached_doc("Routing Settings")
	return {
		"osrm_base_url": s.osrm_base_url, "osrm_profile": s.osrm_profile, "osrm_timeout_seconds": cint(s.osrm_timeout_seconds),
		"osrm_matrix_chunk": cint(s.osrm_matrix_chunk), "detour_factor": flt(s.detour_factor), "avg_speed_kmph_fallback": flt(s.avg_speed_kmph_fallback),
		"traffic_api_base_url": s.traffic_api_base_url, "traffic_api_key": s.get_password("traffic_api_key", raise_exception=False),
	}


def provider_chain() -> list[MatrixProvider]:
	"""The order tried when planning: traffic (if switched on) -> chosen road provider -> Haversine (if allowed)."""
	s = frappe.get_cached_doc("Routing Settings")
	classes, cfg, chain = provider_classes(), settings_dict(), []
	if s.use_traffic_for == "Planning and ETA" and s.traffic_provider not in (None, "", "None") and s.traffic_provider in classes:
		chain.append(classes[s.traffic_provider](cfg))
	chain.append(classes.get(s.matrix_provider or "Haversine", HaversineProvider)(cfg))
	if cint(s.fallback_to_haversine) and not any(isinstance(p, HaversineProvider) for p in chain):
		chain.append(HaversineProvider(cfg))
	return chain


def get_matrix(coords, depart_at=None, vehicle_profile=None):
	"""Returns (MatrixResult, notes). notes lists each provider that failed before one answered."""
	notes = []
	for p in provider_chain():
		try:
			return p.matrix(coords, depart_at=depart_at, vehicle_profile=vehicle_profile), notes
		except ProviderUnavailable as e:
			notes.append(f"{p.name}: {e}")
	raise ProviderUnavailable("; ".join(notes) or "No matrix provider is available.")
