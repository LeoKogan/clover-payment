// Clover Transaction form: status colour and manager actions.
// All buttons call whitelisted server methods; the server re-checks roles and state.

const CLOVER_UNRESOLVED = ["Created", "Waiting on Terminal", "Unknown"];

frappe.ui.form.on("Clover Transaction", {
	refresh(frm) {
		const colours = {
			Approved: "green",
			Declined: "red",
			Failed: "red",
			Cancelled: "grey",
			Unknown: "orange",
			Voided: "grey",
			Refunded: "purple",
		};
		frm.page.set_indicator(__(frm.doc.status), colours[frm.doc.status] || "blue");

		if (frm.is_new()) return;

		const is_reversal = ["Refund", "Void"].includes(frm.doc.transaction_type);

		if (is_reversal && ["Failed", "Unknown"].includes(frm.doc.status)) {
			// Failed = Clover provably did nothing -> retry with a new key. Unknown = replay the same key.
			frm.add_custom_button(__("Retry"), () =>
				clover_txn_call(frm, "retry_reversal", {}, __("Retrying...")),
				__("Actions")
			);
		}

		if (CLOVER_UNRESOLVED.includes(frm.doc.status)) {
			frm.add_custom_button(__("Check status"), () =>
				clover_txn_call(frm, "recheck_transaction", {}, __("Asking Clover again...")),
				__("Actions")
			);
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

		if (frm.doc.status === "Approved" && !is_reversal) {
			frm.add_custom_button(__("Void"), () => {
				frappe.confirm(
					__("Void this payment? A void cancels the whole payment and Clover only allows it within about 25 minutes of the sale. For anything else use Refund."),
					() => clover_txn_call(frm, "void_transaction", {})
				);
			}, __("Actions"));
			frm.add_custom_button(__("Refund"), () => {
				frappe.prompt(
					{
						fieldname: "amount",
						fieldtype: "Currency",
						label: __("Refund amount (leave empty for everything still refundable)"),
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
