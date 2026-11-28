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
from clover_payment.utils import get_clover_transactions, get_device_name_for_profile, sum_amount


def _clover_rows(doc, mode_of_payment):
	return [p for p in (doc.get("payments") or []) if p.mode_of_payment == mode_of_payment and flt(p.amount) > 0]


def validate_clover_payment(doc, method=None):
	"""``before_submit`` on POS Invoice and POS-created Sales Invoice.

	Rules
	-----
	* Only applies when the invoice's POS Profile has an *enabled* Clover Device.
	  (If the device is disabled, Clover is keyed by hand exactly as before.)
	* Returns are skipped. TODO: automatic card refund on returns (see api.refund_transaction).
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


def warn_on_cancel(doc, method=None):
	"""``before_cancel``: remind staff that cancelling an invoice does NOT refund the card."""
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
