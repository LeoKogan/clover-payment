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
		// OAuth: production REST Pay Display needs a token issued to our Clover app for this merchant.
		frm.add_custom_button(__("Connect to Clover"), () => clover_connect(frm), __("Clover"));
		frm.add_custom_button(__("Renew Tokens Now"), () => clover_refresh_now(frm), __("Clover"));

		// Back from Clover's approval page (see oauth.handle_callback's redirect).
		if (new URLSearchParams(window.location.search).get("clover_oauth") === "ok") {
			frappe.show_alert({ message: __("Connected to Clover."), indicator: "green" });
		}
		if (frm.doc.oauth_status) {
			const connected = (frm.doc.oauth_status || "").startsWith("Connected");
			frm.dashboard.add_comment(
				`<b>${__("OAuth")}:</b> ${frappe.utils.escape_html(frm.doc.oauth_status)}` +
					(frm.doc.access_token_expires_on
						? ` (${__("access token expires")} ${frappe.datetime.str_to_user(frm.doc.access_token_expires_on)})`
						: ""),
				connected ? "green" : "orange",
				true
			);
		}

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

async function clover_connect(frm) {
	// The server needs the saved App ID, so save first. It returns Clover's authorize URL, with a
	// one-time state that the callback checks. We show the redirect URI so it can be registered.
	if (frm.is_dirty()) {
		await frm.save();
	}
	const r = await frappe.call({
		method: "clover_payment.api.get_authorize_url",
		args: { device: frm.doc.name },
		type: "POST",
	});
	const info = r.message || {};
	frappe.confirm(
		__("You will be sent to Clover ({0}) to sign in as the merchant and approve the app.<br><br>Clover must be allowed to redirect to:<br><code>{1}</code>", [
			frappe.utils.escape_html(info.environment || ""),
			frappe.utils.escape_html(info.redirect_uri || ""),
		]),
		() => {
			window.location.href = info.url;
		}
	);
}

async function clover_refresh_now(frm) {
	frappe.dom.freeze(__("Renewing tokens..."));
	try {
		const r = await frappe.call({
			method: "clover_payment.api.refresh_tokens_now",
			args: { device: frm.doc.name },
			type: "POST",
		});
		const res = r.message || {};
		frappe.show_alert({ message: res.message || "", indicator: res.ok ? "green" : "red" });
		await frm.reload_doc();
	} finally {
		frappe.dom.unfreeze();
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
