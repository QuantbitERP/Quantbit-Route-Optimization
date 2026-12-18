// Added by quantbit_routing_optimization. Plan the route for the job being viewed.
frappe.ui.form.on("Transport Job", {
	refresh(frm) {
		if (frm.is_new() || frm.doc.docstatus !== 1 || !["Open", "Planned"].includes(frm.doc.operational_status)) return;
		if (!frappe.model.can_create("Route Plan Run")) return;
		frm.add_custom_button(__("Plan Route"), () => quantbit_plan_routes([frm.doc.name]), __("Planning"));
	},
});

// Shared with the list view. A job already on another plan is shown to the planner first, who can open that plan or carry on.
window.quantbit_plan_routes = function (jobs) {
	const make = (force) => frappe.call({ method: "quantbit_routing_optimization.api.plan_from_jobs", args: { jobs, force: force ? 1 : 0 }, freeze: true, freeze_message: __("Preparing the plan..."),
		callback: (r) => {
			const m = r.message || {};
			if (m.name) return frappe.set_route("Form", "Route Plan Run", m.name);
			if (!m.conflicts) return;
			const e = frappe.utils.escape_html;
			const rows = Object.entries(m.conflicts).map(([j, ps]) => ps.map((p) => `<div style="margin:4px 0"><b>${e(j)}</b> ${__("is on plan")} <a href="/app/route-plan-run/${e(p.plan)}" target="_blank">${e(p.plan)}</a> (${e(__(p.status))})${p.trip ? ` ${__("and its trip")} <a href="/app/transport-trip/${e(p.trip)}" target="_blank">${e(p.trip)}</a>` : ""}.</div>`).join("")).join("");
			const d = new frappe.ui.Dialog({ title: __("Already planned"), indicator: "orange",
				fields: [{ fieldtype: "HTML", options: `${rows}<div class="text-muted" style="margin-top:10px">${__("A new plan for the same job can pull it in different directions, and accepting it re-sequences a trip that already exists. It is usually better to continue in the existing plan.")}</div>` }],
				primary_action_label: __("Make a new plan anyway"), primary_action() { d.hide(); make(true); },
				secondary_action_label: __("Cancel"), secondary_action() { d.hide(); } });
			d.show();
		} });
	make(false);
};
