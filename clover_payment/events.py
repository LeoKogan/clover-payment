"""Document-event hooks wired in hooks.py (``doc_events``).

The submit guard is the *real* control. The POS button is only convenience: even
if the JavaScript is bypassed, broken, or the cashier edits the amount afterwards,
ERPNext will not submit a POS invoice that claims a CLOVER payment unless an
approved Clover Transaction covers that exact amount.
"""

import frappe
from frappe import _
from frappe.utils import flt

from clover_payment.clover_client import STATUS_APPROVED
from clover_payment.utils import (
	get_clover_transactions,
	get_clover_transactions_by_type,
	get_device_name_for_profile,
	sum_amount,
)


def _clover_rows(doc, mode_of_payment):
	return [p for p in (doc.get("payments") or []) if p.mode_of_payment == mode_of_payment and flt(p.amount) > 0]


def validate_clover_payment(doc, method=None):
	"""``before_submit`` on POS Invoice and POS-created Sales Invoice.

	Rules
	-----
	* Only applies when the invoice's POS Profile has an *enabled* Clover Device.
	  (If the device is disabled, Clover is keyed by hand exactly as before.)
	* Returns are skipped here (they take money OUT, so there is no payment to prove). Their card
	  refund is queued by ``refund_return_on_submit`` below.
	* Consolidated Sales Invoices (made by POS Closing Entry from already-guarded POS Invoices)
	  are skipped, otherwise closing would fail.
	* If the device has "Allow Manual Key Fallback", the cashier may submit without a Clover
	  Transaction (they keyed the amount on the terminal themselves).
	* Otherwise the CLOVER row total must equal the total of Approved Clover Transactions.
	"""
	if doc.doctype == "Sales Invoice" and (not doc.get("is_pos") or doc.get("is_consolidated")):
		return
	if doc.get("is_return"):
		return

	device_name = get_device_name_for_profile(doc.get("pos_profile"))
	if not device_name:
		return
	device = frappe.db.get_value(
		"Clover Device", device_name, ["mode_of_payment", "allow_manual_fallback"], as_dict=True
	)

	rows = _clover_rows(doc, device.mode_of_payment)
	if not rows:
		return

	clover_amount = flt(sum(flt(r.amount) for r in rows), 2)
	approved = get_clover_transactions(doc.doctype, doc.name, [STATUS_APPROVED])

	if device.allow_manual_fallback and not approved:
		# Fallback path: nothing to verify. The cashier keyed the card manually on the terminal.
		return

	approved_total = sum_amount(approved)
	if abs(approved_total - clover_amount) > 0.005:
		frappe.throw(
			_(
				"{0} payment of {1} is not covered by an approved Clover transaction (approved: {2}). "
				"Use 'Charge on Clover' on the payment screen, or change the {0} amount to match."
			).format(
				frappe.bold(device.mode_of_payment),
				frappe.format_value(clover_amount, {"fieldtype": "Currency"}),
				frappe.format_value(approved_total, {"fieldtype": "Currency"}),
			),
			title=_("Clover payment not approved"),
		)

	_stamp_payment_row(rows[-1], approved)


def _stamp_payment_row(row, approved):
	"""Copy the Clover references onto the payment row on the server.

	The browser normally fills these in, but doing it here too means the audit trail on the
	invoice is correct even if the browser did not (and it is what POS Closing/reports read).
	"""
	last = approved[-1]
	row.clover_transaction = last.name
	row.clover_payment_id = last.clover_payment_id
	row.clover_auth_code = last.auth_code
	row.clover_card = " ".join(filter(None, [last.card_brand, f"****{last.card_last4}" if last.card_last4 else ""]))
	# reference_no is a standard field shown in the invoice and in ERPNext reports.
	row.reference_no = ", ".join(a.clover_payment_id for a in approved if a.clover_payment_id)[:140]


def refund_return_on_submit(doc, method=None):
	"""``on_submit`` of a return invoice: queue the Clover refund (or void) for the card money.

	When a customer returns goods that were paid on the Clover terminal, ERPNext creates a return
	invoice whose CLOVER payment row is negative. We queue a reversal on the original sale(s)
	(see ``clover_payment.reversals``). The return itself is NEVER blocked or rolled back by a
	Clover problem: if anything goes wrong we undo only our own work (savepoint) and tell the
	cashier to refund by hand, because the invoice is already a legal record of the return.
	"""
	if not (doc.get("is_return") and doc.get("return_against")):
		return
	# Consolidated Sales Invoices (made by POS Closing Entry) summarise POS Invoices whose returns
	# were already handled one by one; non-POS Sales Invoice returns have no card payment row.
	if doc.doctype == "Sales Invoice" and (not doc.get("is_pos") or doc.get("is_consolidated")):
		return

	# Imported here so loading hooks never pulls in the Clover HTTP client.
	from clover_payment import reversals

	frappe.db.savepoint("clover_return_refund")
	try:
		plan = reversals.queue_return_refund(doc)
	except Exception:
		frappe.db.rollback(save_point="clover_return_refund")
		frappe.log_error(title=f"Clover return refund could not be queued: {doc.name}")
		frappe.msgprint(
			_("The return was saved but the Clover refund could NOT be queued automatically. Refund the card from the original Clover Transaction."),
			title=_("Card refund needed"),
			indicator="red",
		)
		return

	if plan.get("queued"):
		lines = ", ".join(
			f"{frappe.format_value(a['amount'], {'fieldtype': 'Currency'})} ({_(a['kind'])})" for a in plan["allocations"]
		)
		frappe.msgprint(
			_("Clover refund queued: {0}. Interac cards must be inserted into the terminal when it asks. Follow progress in the Clover Transaction list.").format(lines),
			title=_("Card refund"),
			indicator="green",
		)
	for note in plan.get("notes") or []:
		frappe.msgprint(note, title=_("Card refund needed"), indicator="orange")


def warn_on_cancel(doc, method=None):
	"""``before_cancel``: remind staff that cancelling an invoice does NOT refund the card."""
	if doc.get("is_return"):
		done = get_clover_transactions_by_type(doc.doctype, doc.name)
		if done:
			frappe.msgprint(
				_("This return has Clover refund record(s): {0}. Cancelling the return does not put the money back on the card.").format(
					", ".join(done)
				),
				title=_("Card refund already sent"),
				indicator="orange",
			)
		return
	approved = get_clover_transactions(doc.doctype, doc.name, [STATUS_APPROVED])
	if approved:
		frappe.msgprint(
			_(
				"This invoice has {0} approved Clover payment(s). Cancelling the invoice does not return the "
				"money. Void or refund them from the Clover Transaction record: {1}"
			).format(len(approved), ", ".join(a.name for a in approved)),
			title=_("Card payment still charged"),
			indicator="orange",
		)
