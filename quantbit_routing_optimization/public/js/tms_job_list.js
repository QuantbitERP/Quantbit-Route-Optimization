// Added by quantbit_routing_optimization. Loaded only for the Transport Job list.
frappe.listview_settings["Transport Job"] = Object.assign(frappe.listview_settings["Transport Job"] || {}, {
	onload(listview) {
		listview.page.add_action_item(__("Plan Routes"), () => {
			const jobs = listview.get_checked_items(true);
			if (!jobs.length) return frappe.msgprint(__("Tick the jobs to plan first."));
			// quantbit_plan_routes comes from tms_job.js, which loads with the Transport Job form script.
			if (window.quantbit_plan_routes) return window.quantbit_plan_routes(jobs);
			frappe.call({ method: "quantbit_routing_optimization.api.plan_from_jobs", args: { jobs }, freeze: true,
				callback: (r) => {
					const m = r.message || {};
					if (m.name) return frappe.set_route("Form", "Route Plan Run", m.name);
					if (m.conflicts) frappe.msgprint(__("Already planned: {0}. Open the Transport Job and use Planning → Plan Route to confirm a new plan.", [Object.entries(m.conflicts).map(([j, ps]) => `${j} (${ps.map((p) => p.plan).join(", ")})`).join("; ")]));
				} });
		});
	},
});
