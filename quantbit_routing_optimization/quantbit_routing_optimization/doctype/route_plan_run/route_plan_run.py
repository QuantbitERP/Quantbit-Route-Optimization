import frappe
from frappe import _
from frappe.model.document import Document


class RoutePlanRun(Document):
	def validate(self):
		self.title = f"{self.plan_date} {self.company or ''}".strip()
		if not self.plan_start:
			self.plan_start = f"{self.plan_date} 06:00:00"
		self.check_jobs()
		self.check_resources()
		before = self.get_doc_before_save()
		if before and before.status == "Accepted" and self.status == "Accepted" and not self.flags.get("allow_accepted_edit"):
			frappe.throw(_("An accepted plan cannot be edited. Duplicate it to plan again."))

	def check_jobs(self):
		"""Each Transport Job once. A job on a draft trip brings that trip's other jobs, vehicle and driver into the plan."""
		if self.status == "Accepted":
			return
		seen = {}
		for r in self.jobs:
			if not r.transport_job:
				continue
			if r.transport_job in seen:
				frappe.throw(_("Row {0}: job {1} is already on row {2}.").format(r.idx, r.transport_job, seen[r.transport_job]))
			seen[r.transport_job] = r.idx
		if self.adapter:
			from quantbit_routing_optimization.adapters.registry import get_adapter
			for note in get_adapter(self.adapter).expand_rows(self):
				frappe.msgprint(note, indicator="blue", alert=True)

	def check_resources(self):
		"""One vehicle and one driver per row, and every driver able to work the plan day. Runs on every save, so a stale pick is caught."""
		if self.status == "Accepted":
			return
		for field, label in (("vehicle", _("vehicle")), ("driver", _("driver"))):
			seen = {}
			for r in self.vehicles:
				v = r.get(field)
				if not v:
					continue
				if v in seen:
					frappe.throw(_("Row {0}: {1} {2} is already on row {3}. Each {1} can be used once on a plan.").format(r.idx, label, v, seen[v]))
				seen[v] = r.idx
		drivers = [r for r in self.vehicles if r.driver]
		if drivers and self.adapter:
			from quantbit_routing_optimization.adapters.registry import get_adapter
			ad = get_adapter(self.adapter)
			for r in drivers:
				state = ad.driver_state(r.driver, self, override=bool(r.driver_override), exclude_trip=r.existing_trip)
				if not state.get("ok", True):
					frappe.throw(_("Row {0}: {1}").format(r.idx, state["reason"]))
				if state.get("soft") and not r.driver_override:
					frappe.throw(_("Row {0}: {1} Choose another driver, or continue anyway and give a reason.").format(r.idx, " ".join(state["soft"])))
				if r.driver_override and not (r.override_reason or "").strip():
					frappe.throw(_("Row {0}: give a reason for continuing with driver {1}.").format(r.idx, r.driver))
