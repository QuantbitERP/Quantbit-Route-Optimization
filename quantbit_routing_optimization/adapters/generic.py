from .base import Adapter


class GenericAdapter(Adapter):
	"""For plans typed or imported by hand: the rows already carry coordinates, and accepting only locks the plan."""
	name = "Generic"

	def accept(self, run):
		return []
