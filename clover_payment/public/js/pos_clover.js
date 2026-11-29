/**
 * "Charge on Clover" for the standard ERPNext Point of Sale (/app/point-of-sale).
 *
 * Loaded through hooks.py:  page_js = {"point-of-sale": "public/js/pos_clover.js"}
 * No ERPNext core file is edited or monkey-patched. We only use two public extension points:
 *   1. ERPNext triggers the form event "after_payment_render" every time the payment screen is
 *      drawn, so frappe.ui.form.on(<POS invoice doctype>, "after_payment_render") is our entry.
 *   2. We add our own bar (.clover-pay-bar) inside the payment section, just above the
 *      "Complete Order" button, in a spot ERPNext does not re-render.
 *
 * Flow
 *   Cashier opens Payment, sees "Charge on Clover  $X"  ->  clicks it
 *   -> server start_sale (writes a Clover Transaction, queues the terminal sale)
 *   -> dialog polls get_status every 2 s while the customer taps/inserts the card
 *   -> on Approved we fill the CLOVER payment row (amount, reference_no, clover_* fields)
 *   -> cashier presses ERPNext's normal "Complete Order".
 *
 * The browser is NOT trusted. On submit the server (clover_payment.events) re-checks that an
 * approved Clover Transaction covers the CLOVER amount. This file is convenience, not control.
 *
 * Coexistence: runs alongside retail's Lightspeed-style restyle (retail/public/js/pos_lightspeed.js).
 * We use our own global guard flag and only "clover-" prefixed CSS classes.
 */
(() => {
	if (window.__clover_payment_pos_init) {
		return;
	}
	window.__clover_payment_pos_init = true;

	const API = "clover_payment.api.";
	const POLL_MS = 2000;
	const CONFIG_TTL_MS = 60 * 1000;
	const FINAL_STATUSES = ["Approved", "Declined", "Cancelled", "Failed", "Voided", "Partially Refunded", "Refunded"];
	const NOT_CHARGED_STATUSES = ["Declined", "Cancelled", "Failed"];
	// After "Check status", how long to keep polling while the replay job has not picked it up yet.
	const RECHECK_WAIT_MS = 30 * 1000;

	// pos_profile -> {at, promise}. Config holds no secrets (see api.get_device_config).
	const config_cache = {};

	function fetch_config(pos_profile) {
		const hit = config_cache[pos_profile];
		if (hit && Date.now() - hit.at < CONFIG_TTL_MS) {
			return hit.promise;
		}
		const promise = frappe
			.call({ method: API + "get_device_config", args: { pos_profile }, type: "POST" })
			.then((r) => r.message || null)
			.catch(() => {
				// Do not cache a failed lookup: a network blip would hide the button for a minute.
				delete config_cache[pos_profile];
				return null;
			});
		config_cache[pos_profile] = { at: Date.now(), promise };
		return promise;
	}

	// ---- small helpers --------------------------------------------------------------

	function esc(text) {
		return frappe.utils.escape_html(text == null ? "" : String(text));
	}

	function clover_row(frm, cfg) {
		return (frm.doc.payments || []).find((p) => p.mode_of_payment === cfg.mode_of_payment);
	}

	/** The total ERPNext's POS asks the customer to pay (same rule as pos_payment.js). */
	function payable_total(doc) {
		return cint(doc.disable_rounded_total)
			? flt(doc.grand_total)
			: flt(doc.rounded_total || doc.grand_total);
	}

	/** Amount to send to the terminal: what is typed on the CLOVER row, else what is still unpaid. */
	function amount_to_charge(frm, row) {
		const typed = flt(row.amount);
		if (typed > 0.004) {
			return typed;
		}
		const paid_elsewhere = flt(frm.doc.paid_amount) - typed;
		return Math.max(flt(payable_total(frm.doc) - paid_elsewhere, 2), 0);
	}

	function money(frm, value) {
		return format_currency(value, frm.doc.currency);
	}

	// ---- the "Charge on Clover" bar -------------------------------------------------

	async function render_bar(frm) {
		const pos = window.cur_pos;
		if (!pos || !pos.payment || !frm.doc.pos_profile) {
			return;
		}
		const $payment = pos.payment.$component;
		const cfg = await fetch_config(frm.doc.pos_profile);

		let $bar = $payment.find(".clover-pay-bar");
		const row = cfg && cfg.enabled ? clover_row(frm, cfg) : null;
		if (!row) {
			// Clover not enabled for this profile (or CLOVER not on the profile): show nothing.
			$bar.remove();
			return;
		}

		if (!$bar.length) {
			$bar = $(`
				<div class="clover-pay-bar">
					<button class="btn btn-primary clover-charge-btn" type="button"></button>
					<div class="clover-pay-hint text-muted"></div>
				</div>`);
			$payment.find(".submit-order-btn").before($bar);
			// Re-read the config at click time (cached), not the one from when the bar was first drawn.
			$bar.find(".clover-charge-btn").on("click", async () =>
				on_charge_click(frm, await fetch_config(frm.doc.pos_profile), $bar.find(".clover-charge-btn"))
			);
		}

		const $btn = $bar.find(".clover-charge-btn");
		const $hint = $bar.find(".clover-pay-hint");

		if (row.clover_transaction && flt(row.amount) > 0) {
			// Already approved: show the receipt-ish summary, block a second charge.
			$btn.prop("disabled", true).text(__("Paid on Clover") + " " + money(frm, row.amount));
			$hint.text(row.clover_card || "");
			return;
		}

		const amount = amount_to_charge(frm, row);
		$btn.prop("disabled", amount <= 0.004).text(__("Charge on Clover") + " " + money(frm, amount));
		$hint.text(
			cfg.allow_manual_fallback
				? __("Terminal offline? Key the card on the terminal and enter the amount manually.")
				: ""
		);
	}

	let charging = false;

	async function on_charge_click(frm, cfg, $btn) {
		// One sale at a time: ignore double clicks while start_sale is in flight.
		if (charging || !cfg || !cfg.enabled) {
			return;
		}
		const row = clover_row(frm, cfg);
		if (!row) {
			return;
		}
		if (frm.doc.__islocal || String(frm.doc.name || "").startsWith("new-")) {
			frappe.show_alert({ message: __("Save the sale first (go to Payment from the cart)."), indicator: "orange" });
			return;
		}
		const amount = amount_to_charge(frm, row);
		if (amount <= 0.004) {
			frappe.show_alert({ message: __("Nothing left to pay."), indicator: "orange" });
			return;
		}

		charging = true;
		$btn && $btn.prop("disabled", true);

		let started;
		try {
			// Put the amount on the CLOVER row so ERPNext's totals show it while the customer pays.
			// (Cleared again if the card is declined / cancelled / fails, see clear_payment_row.)
			await frappe.model.set_value(row.doctype, row.name, "amount", amount);
			const r = await frappe.call({
				method: API + "start_sale",
				args: {
					pos_profile: frm.doc.pos_profile,
					invoice_doctype: frm.doc.doctype,
					invoice: frm.doc.name,
					amount,
				},
				type: "POST",
			});
			started = r.message;
		} catch (e) {
			// frappe.call already shows the server's message (e.g. "terminal not configured").
			await clear_payment_row(frm, cfg);
			render_bar(frm);
			return;
		} finally {
			charging = false;
		}
		open_terminal_dialog(frm, cfg, started.transaction, amount);
	}

	// ---- waiting dialog --------------------------------------------------------------

	function open_terminal_dialog(frm, cfg, txn_name, amount) {
		const dialog = new frappe.ui.Dialog({
			title: __("Clover terminal") + (cfg.device_name ? ` \u2013 ${cfg.device_name}` : ""),
			static: true, // cashier can't dismiss it by clicking away while a card payment is live
			fields: [{ fieldtype: "HTML", fieldname: "body" }],
		});
		dialog.$wrapper.find(".modal-footer").hide();
		const $body = dialog.fields_dict.body.$wrapper;
		let timer = null;
		let polling = false;
		let recheck_until = 0; // while > now, keep polling an "Unknown" (the replay job is starting)

		function stop() {
			if (timer) {
				clearInterval(timer);
				timer = null;
			}
		}

		function close() {
			stop();
			dialog.hide();
			render_bar(frm);
		}

		function view(s) {
			const status = s.status;
			let tone = "info";
			let title = __("Waiting for the customer");
			let actions = `<button class="btn btn-default btn-sm clover-act-cancel">${__("Cancel payment")}</button>`;
			if (status === "Approved") {
				tone = "success";
				title = __("Payment approved");
				actions = "";
			} else if (["Declined", "Failed", "Cancelled"].includes(status)) {
				tone = "danger";
				title = status === "Declined" ? __("Card declined") : status === "Cancelled" ? __("Payment cancelled") : __("Payment did not go through");
				actions = `<button class="btn btn-primary btn-sm clover-act-close">${__("Close")}</button>`;
			} else if (status === "Unknown") {
				tone = "warning";
				title = __("Result not confirmed");
				actions = `
					<button class="btn btn-primary btn-sm clover-act-recheck">${__("Check status")}</button>
					<button class="btn btn-default btn-sm clover-act-close">${__("Close")}</button>`;
			}
			$body.html(`
				<div class="clover-status clover-${tone}">
					<div class="clover-status-title">${esc(title)}</div>
					<div class="clover-status-amount">${esc(money(frm, s.amount || amount))}</div>
					<div class="clover-status-msg">${esc(s.message || "")}</div>
					${s.hint ? `<div class="clover-status-hint text-muted">${esc(s.hint)}</div>` : ""}
					${status === "Unknown" ? `<div class="clover-status-warn">${__("The card may already have been charged. Do NOT charge again. Press Check status; if it stays unknown ask a manager to look at the Clover dashboard.")}</div>` : ""}
					${s.card_summary && status === "Approved" ? `<div class="text-muted">${esc(s.card_summary)}</div>` : ""}
					<div class="clover-status-actions">${actions}</div>
				</div>`);
			$body.find(".clover-act-close").on("click", close);
			$body.find(".clover-act-cancel").on("click", async () => {
				$body.find(".clover-act-cancel").prop("disabled", true);
				await frappe.call({ method: API + "cancel_sale", args: { transaction: txn_name }, type: "POST" });
			});
			$body.find(".clover-act-recheck").on("click", async () => {
				$body.find(".clover-act-recheck").prop("disabled", true);
				try {
					await frappe.call({ method: API + "recheck_transaction", args: { transaction: txn_name }, type: "POST" });
				} catch (e) {
					$body.find(".clover-act-recheck").prop("disabled", false);
					return;
				}
				recheck_until = Date.now() + RECHECK_WAIT_MS;
				start_polling();
			});
		}

		async function poll() {
			if (polling) {
				return;
			}
			polling = true;
			try {
				const r = await frappe.call({ method: API + "get_status", args: { transaction: txn_name }, type: "POST", freeze: false });
				const s = r.message;
				view(s);
				if (s.status === "Approved") {
					stop();
					await fill_payment_row(frm, cfg, s);
					setTimeout(close, 1200);
				} else if (FINAL_STATUSES.includes(s.status)) {
					stop();
					if (NOT_CHARGED_STATUSES.includes(s.status)) {
						// Nothing was charged: do not leave the amount on the CLOVER row.
						await clear_payment_row(frm, cfg);
					}
				} else if (s.status === "Unknown") {
					if (Date.now() >= recheck_until) {
						stop(); // wait for the cashier to press Check status
					}
				} else {
					recheck_until = 0; // the replay has started (Waiting): normal polling from here
				}
			} catch (e) {
				// Network blip in the browser: keep polling; the server job is unaffected.
			} finally {
				polling = false;
			}
		}

		function start_polling() {
			stop();
			timer = setInterval(poll, POLL_MS);
			poll();
		}

		view({ status: "Waiting on Terminal", amount, message: __("Ask the customer to tap, insert or swipe their card.") });
		dialog.show();
		start_polling();
	}

	/** Remove the amount put on the CLOVER row for a charge that did not happen. */
	async function clear_payment_row(frm, cfg) {
		const row = clover_row(frm, cfg);
		if (!row || row.clover_transaction) {
			return; // an earlier approved charge owns this row; leave it alone
		}
		await frappe.model.set_value(row.doctype, row.name, "amount", 0);
	}

	/** Copy the approved result onto the CLOVER payment row (the server stamps it again on submit). */
	async function fill_payment_row(frm, cfg, s) {
		const row = clover_row(frm, cfg);
		if (!row) {
			return;
		}
		await frappe.model.set_value(row.doctype, row.name, {
			amount: flt(s.amount),
			reference_no: s.clover_payment_id || "",
			clover_transaction: s.name,
			clover_payment_id: s.clover_payment_id || "",
			clover_auth_code: s.auth_code || "",
			clover_card: s.card_summary || "",
		});
		frappe.show_alert({ message: __("Clover payment approved. Press Complete Order."), indicator: "green" });
		frappe.utils.play_sound("submit");
	}

	// ---- hook into ERPNext's POS --------------------------------------------------------

	// The POS runs on POS Invoice by default, or Sales Invoice if POS Settings says so.
	["POS Invoice", "Sales Invoice"].forEach((doctype) => {
		frappe.ui.form.on(doctype, {
			after_payment_render(frm) {
				render_bar(frm);
			},
			// Totals change as amounts are typed: refresh the button label.
			paid_amount(frm) {
				if (window.cur_pos && window.cur_pos.payment && window.cur_pos.payment.$component.is(":visible")) {
					render_bar(frm);
				}
			},
		});
	});
})();
