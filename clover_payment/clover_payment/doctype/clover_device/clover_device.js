// Clover Device form: Test Connection button + automatic Base URL.
//
// Business intent: staff at each stall (or an admin) enter the Clover ids for the terminal,
// press "Test Connection" to prove the terminal answers, then tick Enabled.

const CLOVER_DEFAULT_URLS = {
	Sandbox: "https://apisandbox.dev.clover.com",
	Production: "https://api.clover.com",
};

frappe.ui.form.on("Clover Device", {
	setup(frm) {
		// Only offer payment modes that are switched on.
		frm.set_query("mode_of_payment", () => ({ filters: { enabled: 1 } }));
	},

	refresh(frm) {
		if (frm.is_new()) {
			frm.set_intro(
				__("Fill in the Clover details for this stall's terminal, save, then press Test Connection."),
				"blue"
			);
			return;
		}

		frm.add_custom_button(__("Test Connection"), () => clover_test_connection(frm)).addClass("btn-primary");

		if (frm.doc.environment === "Production") {
			frm.set_intro(__("Production: real card payments."), "orange");
		} else {
			frm.set_intro(__("Sandbox: Clover test merchant. No real money moves."), "blue");
		}

		if (frm.doc.last_test_status) {
			frm.dashboard.add_comment(
				`<b>${__("Last test")}:</b> ${frappe.utils.escape_html(frm.doc.last_test_status)} ` +
					`(${frappe.datetime.str_to_user(frm.doc.last_test_on || "")}). ` +
					frappe.utils.escape_html(frm.doc.last_test_message || ""),
				frm.doc.last_test_status === "Connected" ? "green" : "red",
				true
			);
		}
	},

	environment(frm) {
		clover_sync_base_url(frm);
	},
	region(frm) {
		clover_sync_base_url(frm);
	},
});

function clover_sync_base_url(frm) {
	// Replace the URL only if it is blank or one of our known defaults (never overwrite a custom one).
	const current = frm.doc.base_url;
	const known = Object.values(CLOVER_DEFAULT_URLS);
	if (!current || known.includes(current)) {
		frm.set_value("base_url", CLOVER_DEFAULT_URLS[frm.doc.environment] || "");
	}
}

async function clover_test_connection(frm) {
	// Test the SAVED values (the server reads the stored token), so save first if needed.
	if (frm.is_dirty()) {
		await frm.save();
	}
	frappe.dom.freeze(__("Contacting Clover..."));
	try {
		const r = await frappe.call({
			method: "clover_payment.api.test_connection",
			args: { device: frm.doc.name },
			type: "POST",
		});
		const res = r.message || {};
		frappe.msgprint({
			title: res.ok ? __("Clover terminal reachable") : __("Clover connection failed"),
			indicator: res.ok ? "green" : "red",
			message: res.message || "",
		});
		await frm.reload_doc();
	} finally {
		frappe.dom.unfreeze();
	}
}
