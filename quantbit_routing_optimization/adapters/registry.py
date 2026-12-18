import frappe

from .generic import GenericAdapter
from .tms import TMSAdapter

BUILTIN = {"TMS": TMSAdapter, "Generic": GenericAdapter}


def adapter_classes() -> dict:
	"""Built-in adapters plus any an installed app registers with `quantbit_routing_adapters = {"Name": "dotted.path.Class"}`."""
	found = dict(BUILTIN)
	for hook in frappe.get_hooks("quantbit_routing_adapters") or []:
		for name, path in (hook or {}).items():
			try:
				found[name] = frappe.get_attr(path)
			except Exception:
				frappe.log_error(title=f"Routing adapter {name} could not be loaded")
	return found


def available_adapters() -> list[str]:
	return [n for n, c in adapter_classes().items() if c.available()]


def get_adapter(name):
	cls = adapter_classes().get(name)
	if not cls or not cls.available():
		frappe.throw(f"The {name} adapter is not available on this site (its app or DocTypes are missing).")
	return cls()
