import frappe


def execute():
	"""Jobs table rows used to name their Transport Job in reference_name. The row is now keyed by the transport_job link."""
	if not frappe.db.has_column("Route Plan Job", "reference_name") or not frappe.db.has_column("Route Plan Job", "transport_job"):
		return
	frappe.db.sql("""update `tabRoute Plan Job` set transport_job = reference_name
		where ifnull(transport_job, '') = '' and ifnull(reference_name, '') != '' and reference_doctype = 'Transport Job'""")
