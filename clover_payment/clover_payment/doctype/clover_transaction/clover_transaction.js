// Clover Transaction form: status colour and manager actions.
// All buttons call whitelisted server methods; the server re-checks roles and state.

frappe.ui.form.on("Clover Transaction", {
	refresh(frm) {
		const colours = {
			Approved: "green",
			Declined: "red",
			Failed: "red",
			Cancelled: "grey",
			Unknown: "orange",
			Voided: "grey",
			"Partially Refunded": "purple",
			Refunded: "purple",
		};
		frm.page.set_indicator(__(frm.doc.status), colours[frm.doc.status] || "blue");

		if (frm.is_new()) return;

		if (frm.doc.reversal_pending) {
			frm.dashboard.set_headline_alert(
				__("A {0} of {1} was sent but not confirmed. Press {0} again with the same amount to check; it re-sends the same request.", [
					__(frm.doc.reversal_type),
					format_currency(frm.doc.reversal_amount, frm.doc.currency),
				]),
				"orange"
			);
		}

		// Check status replays the sale, so only once the original request has ended (Unknown).
		if (frm.doc.status === "Unknown") {
			frm.add_custom_button(__("Check status"), () =>
				clover_txn_call(frm, "recheck_transaction", {}, __("Asking Clover again...")),
				__("Actions")
			);
		}
		// Not while Waiting on Terminal: the customer could still be paying.
		if (["Created", "Unknown"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Mark as not charged"), () => {
				frappe.prompt(
					{
						fieldname: "reason",
						fieldtype: "Small Text",
						label: __("How did you confirm the customer was NOT charged?"),
						reqd: 1,
					},
					(v) => clover_txn_call(frm, "mark_not_charged", { reason: v.reason }),
					__("Mark as not charged"),
					__("Confirm")
				);
			}, __("Actions"));
		}

		if (frm.doc.status === "Approved" && !flt(frm.doc.refunded_amount)) {
			frm.add_custom_button(__("Void"), () => {
				frappe.confirm(
					__("Void this payment? Clover only allows a void shortly after the sale (about 25 minutes); later it becomes a refund."),
					() => clover_txn_call(frm, "void_transaction", {})
				);
			}, __("Actions"));
		}

		if (["Approved", "Partially Refunded"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Refund"), () => {
				frappe.prompt(
					{
						fieldname: "amount",
						fieldtype: "Currency",
						label: __("Refund amount (leave empty for everything that is left)"),
					},
					(v) => clover_txn_call(frm, "refund_transaction", { amount: v.amount || null }),
					__("Refund on Clover"),
					__("Refund")
				);
			}, __("Actions"));
		}
	},
});

async function clover_txn_call(frm, method, args, freeze_message) {
	frappe.dom.freeze(freeze_message || __("Working..."));
	try {
		const r = await frappe.call({
			method: `clover_payment.api.${method}`,
			args: Object.assign({ transaction: frm.doc.name }, args),
			type: "POST",
		});
		if (r.message && r.message.message) {
			frappe.show_alert({ message: r.message.message, indicator: "green" });
		}
		await frm.reload_doc();
	} finally {
		frappe.dom.unfreeze();
	}
}
