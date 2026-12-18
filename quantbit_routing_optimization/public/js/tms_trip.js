// Added by quantbit_routing_optimization. Shows where a trip's route came from.
frappe.ui.form.on("Transport Trip", {
	refresh(frm) {
		if (frm.doc.route_plan_run) {
			frm.dashboard.add_comment(__("Stops sequenced by route plan {0}.", [`<a href="/app/route-plan-run/${frm.doc.route_plan_run}">${frm.doc.route_plan_run}</a>`]), "blue", true);
		}
	},
});
