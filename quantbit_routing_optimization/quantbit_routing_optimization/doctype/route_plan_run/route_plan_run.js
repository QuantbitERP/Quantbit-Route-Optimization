frappe.ui.form.on("Route Plan Run", {
	setup(frm) {
		frappe.realtime.on("route_plan_done", (d) => { if (d.name === frm.doc.name) frm.reload_doc(); });
		// The job list shows only jobs that can be planned, and never one already on this plan.
		frm.set_query("transport_job", "jobs", (doc, cdt, cdn) => ({
			query: "quantbit_routing_optimization.api.job_query",
			filters: { company: doc.company, taken: (doc.jobs || []).filter((r) => r.name !== cdn && r.transport_job).map((r) => r.transport_job), plan: doc.name },
		}));
		// The driver list is rebuilt every time it opens: it leaves out drivers already chosen on other rows and drivers who cannot work that day.
		frm.set_query("driver", "vehicles", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			return {
				query: "quantbit_routing_optimization.api.driver_query",
				filters: {
					plan_start: doc.plan_start, company: doc.company, adapter: doc.adapter, vehicle: row.vehicle,
					taken: (doc.vehicles || []).filter((r) => r.name !== row.name && r.driver).map((r) => r.driver),
				},
			};
		});
	},
	refresh(frm) {
		frm.disable_save_on = null;
		const st = frm.doc.status;
		if (frm.is_new()) return;
		render_board(frm);
		if (st !== "Accepted") {
			frm.add_custom_button(__("Load Open Jobs"), () => call(frm, "load_jobs"), __("Load"));
			frm.add_custom_button(__("Load Available Vehicles"), () => call(frm, "load_vehicles"), __("Load"));
			frm.add_custom_button(__("Suggest Drivers"), () => {
				frappe.call({ method: "quantbit_routing_optimization.api.suggest_drivers", args: { name: frm.doc.name }, freeze: true,
					callback: (r) => { frappe.show_alert({ message: __("{0} driver(s) filled", [r.message]), indicator: "green" }); frm.reload_doc(); } });
			}, __("Load"));
			frm.add_custom_button(__("Solve"), () => {
				frappe.call({ method: "quantbit_routing_optimization.api.solve_plan", args: { name: frm.doc.name }, freeze: true, freeze_message: __("Optimising routes..."),
					callback: (r) => { if (r.message && r.message.queued) frappe.show_alert(__("Planning in the background. This page refreshes when done.")); frm.reload_doc(); } });
			}).addClass("btn-primary");
		}
		if (st === "Solved") {
			frm.add_custom_button(__("Accept Plan"), () => {
				const go = () => frappe.call({ method: "quantbit_routing_optimization.api.accept_plan", args: { name: frm.doc.name }, freeze: true,
					callback: (r) => { frappe.show_alert({ message: __("Created {0} document(s)", [(r.message || []).length]), indicator: "green" }); frm.reload_doc(); } });
				frappe.call({ method: "quantbit_routing_optimization.api.other_plans", args: { jobs: (frm.doc.jobs || []).map((r) => r.transport_job), exclude: frm.doc.name },
					callback: (o) => {
						const c = o.message || {};
						if (Object.keys(c).length) ask_conflicts(__("Some jobs are already planned"), c, __("Accept anyway"), go);
						else frappe.confirm(__("Create the draft documents for this plan?"), go);
					} });
			}).addClass("btn-primary");
		}
		frm.dashboard.clear_headline();
		if (st === "Solved" || st === "Accepted") {
			const un = frm.doc.jobs_unassigned || 0;
			frm.dashboard.set_headline(__("{0} job(s) planned on {1} vehicle(s), {2} km, {3} min. {4} not planned. Roads from: {5}",
				[frm.doc.jobs_assigned, frm.doc.vehicles_used, frm.doc.total_distance_km, frm.doc.total_duration_minutes, un, frm.doc.matrix_provider_used || "-"]), un ? "orange" : "green");
		}
	},
});

function call(frm, method) {
	frappe.call({ method: `quantbit_routing_optimization.api.${method}`, args: { name: frm.doc.name }, freeze: true,
		callback: (r) => {
			const m = r.message, n = m && typeof m === "object" ? m.added : m, skipped = (m && m.skipped) || [];
			frappe.show_alert({ message: __("{0} row(s) loaded", [n]), indicator: "green" }, 6);
			if (skipped.length) frappe.msgprint({ title: __("Jobs left out"), indicator: "blue",
				message: __("{0} job(s) were not added because they are already on another plan: {1}. Add one by hand if you really want it on this plan too.", [skipped.length, skipped.join(", ")]) });
			const clash = (m && m.same_vehicle_other_trip) || [];
			if (clash.length) frappe.msgprint({ title: __("Plan these separately"), indicator: "blue",
				message: __("{0} job(s) were not added because their draft trip uses a vehicle that is already on another draft trip in this plan: {1}.", [clash.length, clash.join(", ")]) });
			frm.reload_doc();
		} });
}

// A job that is already on another plan (being worked on, or accepted with a live trip): say so and let the planner decide.
function conflict_html(job, plans) {
	const e = frappe.utils.escape_html;
	return plans.map((p) => `<div style="margin:4px 0"><b>${e(job)}</b> ${__("is on plan")} <a href="/app/route-plan-run/${e(p.plan)}" target="_blank">${e(p.plan)}</a> (${e(__(p.status))}${p.owner ? ", " + e(p.owner) : ""})${p.trip ? ` ${__("and its trip")} <a href="/app/transport-trip/${e(p.trip)}" target="_blank">${e(p.trip)}</a>` : ""}.</div>`).join("");
}
function ask_conflicts(title, conflicts, proceed_label, proceed, cancel) {
	const html = Object.entries(conflicts).map(([j, p]) => conflict_html(j, p)).join("");
	const accepted = Object.values(conflicts).some((ps) => ps.some((p) => p.trip));
	const d = new frappe.ui.Dialog({ title, indicator: "orange",
		fields: [{ fieldtype: "HTML", fieldname: "h", options: `${html}<div class="text-muted" style="margin-top:10px">${accepted
			? __("Accepting a second plan for a job that already has a draft trip re-sequences that trip: its stop order changes, and no second trip is made.")
			: __("Two open plans for the same job can pull it in different directions. It is usually better to continue in the existing plan.")}</div>` }],
		primary_action_label: proceed_label, primary_action() { d.hide(); proceed(); },
		secondary_action_label: __("Cancel"), secondary_action() { d.hide(); cancel && cancel(); } });
	d.onhide = () => {};
	d.show();
}

// When a driver is picked: hard problems (licence, leave, double-booking) clear the cell; a rest or driving-hours warning asks the planner
// whether to continue anyway (with a reason, kept on the row and on the trip) or choose another driver.
// Picking a Transport Job fills the rest of its row: customer, locations, load, windows, sharing rule, and the trip it is already on.
frappe.ui.form.on("Route Plan Job", {
	transport_job(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.transport_job) return;
		if ((frm.doc.jobs || []).some((r) => r.name !== row.name && r.transport_job === row.transport_job)) {
			frappe.msgprint(__("Job {0} is already on this plan.", [row.transport_job]));
			return frappe.model.set_value(cdt, cdn, "transport_job", "");
		}
		frappe.call({
			method: "quantbit_routing_optimization.api.job_details",
			args: { job: row.transport_job, plan_start: frm.doc.plan_start, company: frm.doc.company },
			callback: (r) => {
				const v = r.message;
				if (!v) return;
				frappe.model.set_value(cdt, cdn, v);
				frappe.call({ method: "quantbit_routing_optimization.api.other_plans", args: { jobs: [v.transport_job || row.transport_job], exclude: frm.doc.name },
					callback: (o) => {
						if (o.message && Object.keys(o.message).length)
							ask_conflicts(__("{0} is already planned", [row.transport_job]), o.message, __("Add to this plan anyway"), () => {}, () => frappe.model.set_value(cdt, cdn, "transport_job", ""));
					} });
				const no_coords = [["pickup", v.pickup_location], ["delivery", v.delivery_location]].filter(([k, loc]) => loc && !(v[`${k}_lat`] && v[`${k}_lng`])).map(([, loc]) => loc);
				if (no_coords.length) {
					const links = [...new Set(no_coords)].map((l) => `<a href="/app/logistics-location/${encodeURIComponent(l)}" target="_blank">${l}</a>`).join(", ");
					frappe.msgprint({ title: __("Job cannot be routed yet"), indicator: "orange",
						message: __("{0} has no latitude and longitude, so the planner cannot place it on a route. Add the coordinates on the Logistics Location ({1}), then solve. Until then it will be listed as not planned.", [v.transport_job, links]) });
				} else if (v.locked_on_trip) {
					frappe.msgprint({ title: __("Job cannot be re-planned"), indicator: "orange",
						message: __("{0} is already on trip {1} ({2}), which can no longer be changed. It will be left out of the plan.", [v.transport_job, v.existing_trip, v.trip_status]) });
				} else if (v.existing_trip) {
					frappe.show_alert({ message: __("{0} is on draft trip {1}. Saving adds the trip's other jobs and vehicle, and Accept re-sequences that trip.", [v.transport_job, v.existing_trip]), indicator: "blue" }, 8);
				}
			},
		});
	},
});

frappe.ui.form.on("Route Plan Vehicle", {
	driver(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		frappe.model.set_value(cdt, cdn, { driver_override: 0, override_reason: "" });
		if (!row.driver) return;
		frappe.call({
			method: "quantbit_routing_optimization.api.check_driver",
			args: { driver: row.driver, plan_start: frm.doc.plan_start, company: frm.doc.company, adapter: frm.doc.adapter },
			callback: (r) => {
				const res = r.message || {};
				if (res.status === "blocked") {
					frappe.msgprint({ title: __("Driver cannot be used"), message: res.message, indicator: "red" });
					frappe.model.set_value(cdt, cdn, "driver", "");
				} else if (res.status === "warn") {
					ask_about_warning(frm, cdt, cdn, row.driver, res.message);
				}
			},
		});
	},
});

function ask_about_warning(frm, cdt, cdn, driver, message) {
	let chose = false;
	const d = new frappe.ui.Dialog({
		title: __("Check driver {0}", [driver]),
		fields: [
			{ fieldtype: "HTML", fieldname: "info", options: `<div class="alert alert-warning">${message}</div><p class="text-muted">${__("You can continue anyway, or choose another driver. TMS still applies its own dispatch check (S18) later.")}</p>` },
			{ fieldtype: "Small Text", fieldname: "reason", label: __("Reason for continuing"), description: __("Needed only if you continue with this driver.") },
		],
		primary_action_label: __("Continue anyway"),
		primary_action(values) {
			if (!(values.reason || "").trim()) return frappe.msgprint(__("Give a reason to continue with this driver."));
			chose = true;
			frappe.model.set_value(cdt, cdn, { driver_override: 1, override_reason: values.reason.trim() });
			d.hide();
		},
		secondary_action_label: __("Choose another driver"),
		secondary_action() { d.hide(); },
	});
	// closing the dialog any way other than "Continue anyway" means: change the driver
	d.onhide = () => { if (!chose) frappe.model.set_value(cdt, cdn, "driver", ""); };
	d.show();
}


// ---- Review board: one card per vehicle, jobs left out with their fix, and a summary strip ----
function render_board(frm) {
	const field = frm.fields_dict.review_board;
	if (!field) return;
	if (!["Solved", "Accepted"].includes(frm.doc.status)) { field.$wrapper.empty(); return; }
	frappe.call({ method: "quantbit_routing_optimization.api.board", args: { name: frm.doc.name }, callback: (r) => r.message && draw_board(frm, field.$wrapper, r.message) });
}

function draw_board(frm, $w, b) {
	const e = frappe.utils.escape_html, t = (d) => (d ? frappe.datetime.str_to_user(d).slice(-5) || "" : ""), hm = (m) => `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
	const hm_time = (d) => (d ? String(d).slice(11, 16) : "");
	const locked = b.accepted;
	const s = b.summary;
	let h = `<style>
		.rb-strip{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
		.rb-chip{border:1px solid var(--border-color);border-radius:8px;padding:6px 12px;background:var(--control-bg)}
		.rb-chip b{display:block;font-size:var(--text-lg)} .rb-chip span{color:var(--text-muted);font-size:var(--text-xs)}
		.rb-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px}
		.rb-card{border:1px solid var(--border-color);border-radius:10px;padding:12px;background:var(--card-bg)}
		.rb-card h5{margin:0 0 2px} .rb-sub{color:var(--text-muted);font-size:var(--text-xs);margin-bottom:8px}
		.rb-bar{height:6px;border-radius:3px;background:var(--gray-200);margin:4px 0 8px;overflow:hidden} .rb-bar i{display:block;height:100%;background:var(--green-500)}
		.rb-bar i.hi{background:var(--orange-500)} .rb-stops{margin:8px 0 0;padding-left:0;list-style:none;font-size:var(--text-sm)}
		.rb-stops li{padding:2px 0;border-top:1px dashed var(--border-color)} .rb-stops .tm{color:var(--text-muted);display:inline-block;width:44px}
		.rb-un{border:1px solid var(--orange-200);background:var(--orange-50);border-radius:8px;padding:10px;margin-top:8px}
		.rb-note{font-size:var(--text-xs);color:var(--text-muted)}</style>`;
	h += `<div class="rb-strip">
		<div class="rb-chip"><b>${s.assigned} / ${s.assigned + s.unassigned}</b><span>${__("jobs planned")}</span></div>
		<div class="rb-chip"><b>${s.vehicles_used}</b><span>${__("vehicles used")}</span></div>
		<div class="rb-chip"><b>${s.km_one_way} km</b><span>${__("distance")}${s.km !== s.km_one_way ? " " + __("(excluding return to start)") : ""}</span></div>
		${s.km !== s.km_one_way ? `<div class="rb-chip"><b>${s.km} km</b><span>${__("incl. return to start")}</span></div>` : ""}
		<div class="rb-chip"><b>${hm(s.minutes)}</b><span>${__("total time")}</span></div>
		<div class="rb-chip"><b>${e(s.provider || "-")}</b><span>${__("road distances from")}${s.traffic ? " + " + __("traffic") : ""}</span></div></div>`;
	if (/haversine/i.test(s.provider || "")) h += `<div class="rb-note" style="margin:-6px 0 12px">${__("Distances are straight-line estimates until an OSRM server is connected.")}</div>`;
	h += `<div id="rb-map" style="height:380px;border:1px solid var(--border-color);border-radius:10px;margin-bottom:6px"></div><div class="rb-legend rb-note" style="margin-bottom:14px"></div>`;
	h += `<div class="rb-cards">`;
	b.cards.forEach((c, i) => {
		const hi = c.util && c.util > 90;
		h += `<div class="rb-card" data-vehicle="${e(c.vehicle)}" style="border-left:5px solid ${ROUTE_COLOURS[i % ROUTE_COLOURS.length]};cursor:pointer"><h5>${e(c.vehicle)}</h5>
			<div class="rb-sub">${c.driver ? `${__("Driver")}: ${e(c.driver_name || c.driver)}${c.override ? " (" + __("rest overridden") + ")" : ""}` : __("No driver chosen")}${c.existing_trip ? ` · <a href="/app/transport-trip/${e(c.existing_trip)}">${e(c.existing_trip)}</a>` : ""}</div>
			<div>${c.km_one_way} km · ${hm(c.minutes)} · ${hm_time(c.start)}–${hm_time(c.end)}${c.cost ? ` · ${format_currency(c.cost)}` : ""}</div>
			${c.capacity ? `<div class="rb-bar"><i class="${hi ? "hi" : ""}" style="width:${Math.min(c.util, 100)}%"></i></div><div class="rb-note">${__("Peak load")} ${c.peak_load} / ${c.capacity} kg (${c.util}%)</div>` : ""}
			<ul class="rb-stops">${c.stops.filter((x) => x.type !== "Start").map((x) => `<li><span class="tm">${hm_time(x.arrival)}</span>${x.type === "End" ? `<span class="text-muted">${__("Return to")} ${e(x.location)} (${x.km} km)</span>` : `<b>${e(x.type)}</b> ${e(x.location)}${x.job ? ` <a href="/app/transport-job/${e(x.job)}" class="text-muted">${e(x.job)}</a>` : ""}`}</li>`).join("")}</ul>
			${c.note ? `<div class="rb-note" style="margin-top:6px">${e(c.note)}</div>` : ""}
			${locked ? "" : `<div style="margin-top:8px">${c.jobs.filter((j) => !c.existing_trip).map((j) => `<button class="btn btn-xs btn-default rb-move" data-job="${e(j.job)}">${__("Move")} ${e(j.job.slice(-5))}…</button>`).join(" ")}</div>`}</div>`;
	});
	h += `</div>`;
	if (b.unused_vehicles.length) h += `<div class="rb-note" style="margin-top:10px">${__("Not used")}: ${b.unused_vehicles.map((v) => e(v.vehicle)).join(", ")}</div>`;
	if (b.unassigned.length) {
		h += `<h6 style="margin-top:16px">${__("Not planned")} (${b.unassigned.length})</h6>`;
		b.unassigned.forEach((u) => {
			const f = u.fix || {};
			let fix = "";
			if (f.kind === "coordinates") fix = (f.locations.length ? f.locations : [""]).map((l) => (l ? `<a class="btn btn-xs btn-warning" target="_blank" href="/app/logistics-location/${encodeURIComponent(l)}">${__("Add coordinates to")} ${e(l)}</a>` : "")).join(" ") + ` <span class="rb-note">${__("then Solve again")}</span>`;
			else if (f.kind === "capacity") fix = `<span class="rb-note">${__("Add a larger vehicle (Load Available Vehicles) or split the job, then Solve again.")}</span>`;
			if (!locked && f.kind !== "coordinates") fix += ` <button class="btn btn-xs btn-default rb-move" data-job="${e(u.job)}">${__("Try on a vehicle…")}</button>`;
			h += `<div class="rb-un"><a href="/app/transport-job/${e(u.job)}"><b>${e(u.job)}</b></a> <span class="text-muted">${e(u.group || "")}</span><div>${e(u.reason)}</div><div style="margin-top:6px">${fix}</div></div>`;
		});
	}
	$w.html(h);
	$w.find(".rb-move").on("click", function (ev) { ev.stopPropagation(); move_dialog(frm, $(this).data("job"), b); });
	draw_map($w, b);
}

function move_dialog(frm, job, b) {
	const d = new frappe.ui.Dialog({
		title: __("Put {0} on a vehicle", [job]),
		fields: [{ fieldname: "vehicle", fieldtype: "Select", label: __("Vehicle"), options: ["", ...b.vehicles_for_move].join("\n"), reqd: 0,
			description: __("The plan is solved again with this job on the chosen vehicle. The rules (capacity, sharing, unloading order, driver hours) are re-checked. Leave blank to let the planner decide.") }],
		primary_action_label: __("Move and Solve"),
		primary_action(v) {
			d.hide();
			frappe.call({ method: "quantbit_routing_optimization.api.move_job", args: { name: frm.doc.name, job, vehicle: v.vehicle || "" }, freeze: true, freeze_message: __("Solving again..."),
				callback: (r) => {
					const m = r.message || {};
					const delta = (m.after.km - m.before.km).toFixed(1);
					frappe.msgprint({ title: __("Plan updated"), indicator: m.placed_on ? "green" : "orange",
						message: m.placed_on ? __("{0} is now on {1}. Total distance {2} km → {3} km ({4}{5} km).", [job, m.placed_on, m.before.km, m.after.km, delta > 0 ? "+" : "", delta])
							: __("{0} could not be planned there: {1}", [job, m.reason || __("no reason given")]) });
					frm.reload_doc();
				} });
		},
	});
	d.show();
}


const ROUTE_COLOURS = ["#2563eb", "#dc2626", "#16a34a", "#9333ea", "#ea580c", "#0891b2", "#be185d", "#65a30d"];

// Leaflet ships with Frappe. Lines join the stops in order; with Haversine they are straight lines, not roads.
function draw_map($w, b) {
	const el = $w.find("#rb-map")[0];
	if (!el) return;
	const pts = b.cards.flatMap((c) => c.stops).filter((s) => s.lat && s.lng);
	if (!pts.length) { el.outerHTML = `<div class="rb-note">${__("No coordinates to draw.")}</div>`; return; }
	Promise.all([frappe.require("leaflet.bundle.js"), frappe.require("leaflet.bundle.css")]).then(() => {
		const e = frappe.utils.escape_html, tm = (d) => (d ? String(d).slice(11, 16) : "");
		const map = L.map(el, { scrollWheelZoom: false });
		const tile = (frappe.utils.map_defaults && frappe.utils.map_defaults.tiles && frappe.utils.map_defaults.tiles.default_tile) || { url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png", options: { maxZoom: 18, attribution: "&copy; OpenStreetMap contributors" } };
		L.tileLayer(tile.url, tile.options).addTo(map);
		const groups = {}, all = [];
		b.cards.forEach((c, i) => {
			const col = ROUTE_COLOURS[i % ROUTE_COLOURS.length], g = L.featureGroup().addTo(map), real = c.stops.filter((s) => s.lat && s.lng);
			L.polyline(real.map((s) => [s.lat, s.lng]), { color: col, weight: 4, opacity: 0.85 }).addTo(g);
			let n = 0;
			real.forEach((s) => {
				if (s.type === "Start" || s.type === "End") return;
				n += 1;
				const icon = L.divIcon({ className: "", iconSize: [26, 26], iconAnchor: [13, 13],
					html: `<div style="background:${col};color:#fff;border-radius:${s.type === "Pickup" ? "50%" : "4px"};width:26px;height:26px;line-height:26px;text-align:center;font-weight:600;font-size:12px;border:2px solid #fff;box-shadow:0 0 3px #0006">${n}</div>` });
				L.marker([s.lat, s.lng], { icon }).bindPopup(`<b>${e(c.vehicle)}</b><br>${e(s.type)} ${e(s.location)}${s.job ? "<br>" + e(s.job) : ""}<br>${tm(s.arrival)}`).addTo(g);
			});
			const st = real.find((s) => s.type === "Start");
			if (st) L.circleMarker([st.lat, st.lng], { radius: 6, color: col, fillColor: "#fff", fillOpacity: 1, weight: 3 }).bindPopup(`${e(c.vehicle)}: ${__("starts here")} (${e(st.location)})`).addTo(g);
			groups[c.vehicle] = g;
			real.forEach((s) => all.push([s.lat, s.lng]));
		});
		map.fitBounds(all, { padding: [30, 30], maxZoom: 13 });
		setTimeout(() => map.invalidateSize(), 200);
		$w.find(".rb-legend").html(b.cards.map((c, i) => `<span style="margin-right:14px"><i style="display:inline-block;width:12px;height:12px;border-radius:2px;background:${ROUTE_COLOURS[i % ROUTE_COLOURS.length]}"></i> ${e(c.vehicle)}</span>`).join("") + `<br>${__("Round marker = pickup, square = delivery, numbers give the order. Click a vehicle card to zoom to its route.")}${/haversine/i.test(b.summary.provider || "") ? " " + __("Lines are straight between stops, not roads, until OSRM is connected.") : ""}`);
		$w.find(".rb-card").on("click", function () { const g = groups[$(this).data("vehicle")]; if (g) map.fitBounds(g.getBounds(), { padding: [40, 40], maxZoom: 14 }); });
	});
}
