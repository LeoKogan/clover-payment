"""Refunds and voids of Clover card payments, including those triggered by POS returns.

Business picture
----------------
A cashier takes a card payment on the Clover terminal (a *Sale* row in "Clover Transaction").
Later a customer returns goods. In ERPNext that is a **return invoice** (POS Invoice or Sales
Invoice with ``is_return`` and ``return_against`` = the original) whose CLOVER payment row is
negative. When that return is submitted we put the money back on the customer's card:

* the return is **never blocked or rolled back** because of Clover (the till must keep working);
  we only *queue* a reversal and tell the cashier what was queued;
* every attempt is its own "Clover Transaction" row (type ``Refund`` or ``Void``) linked to the
  original sale, with its own idempotency key stored BEFORE any HTTP call, so a dropped
  connection can be replayed safely and nothing is ever refunded twice;
* **void vs refund** (Clover "Make a sale" doc): a sale can only be voided within 25 minutes of
  being taken. We void only when the return covers the *whole* sale, nothing was returned
  before, and the sale is less than 20 minutes old (safety margin). Anything else is a refund
  (full or partial). Canada: Interac refunds need the card inserted into the terminal;
  voiding a refund is not supported.
* a sale can be returned in several partial returns: ``refunded_amount`` on the sale tracks the
  running total, and amounts still in flight count too, so a double click or a second return
  can never push refunds above what was charged.

The HTTP call runs in a background worker (``run_reversal``) because an Interac refund waits
for the customer to insert their card.
"""

import json
import uuid

import frappe
from frappe import _
from frappe.utils import flt, now_datetime, time_diff_in_seconds

from clover_payment import clover_client as cc
from clover_payment.clover_client import CloverError
from clover_payment.oauth import client_for
from clover_payment.utils import UNRESOLVED_STATUSES, friendly_error, get_device_name_for_profile, save_fields

REVERSAL_TYPES = ("Refund", "Void")
FINAL_OK = {"Refund": cc.STATUS_REFUNDED, "Void": cc.STATUS_VOIDED}
# Same rule as sales: only these HTTP answers prove Clover did NOT do it. Anything else
# (timeouts, 5xx, 429) may have been processed, so the row becomes Unknown and is replayed.
DEFINITIVE_REJECTIONS = (400, 401, 403, 404, 409, 422)


# --------------------------------------------------------------------------------------
# Queueing a reversal (shared by the Clover Transaction buttons and the POS-return hook)
# --------------------------------------------------------------------------------------


def _in_flight_cents(sale_name) -> int:
	rows = frappe.get_all(
		"Clover Transaction",
		filters={
			"original_transaction": sale_name,
			"transaction_type": ("in", REVERSAL_TYPES),
			"status": ("in", list(UNRESOLVED_STATUSES)),
		},
		pluck="amount",
	)
	return sum(cc.to_cents(a) for a in rows)


def refundable_cents(sale) -> int:
	"""What can still be returned on a sale: charged - refunded - currently being refunded."""
	return cc.to_cents(sale.amount) - cc.to_cents(sale.refunded_amount) - _in_flight_cents(sale.name)


def queue_reversal(sale_name, kind, amount_cents, invoice_doctype, invoice):
	"""Create a Refund/Void row for ``sale_name`` and queue its background job. Returns the row name.

	``kind`` is "Refund" or "Void". All safety checks run again here, under a row lock on the
	sale, so two simultaneous requests cannot both claim the same money.
	"""
	if kind not in REVERSAL_TYPES:
		frappe.throw(_("Unknown reversal type {0}.").format(kind))
	frappe.db.get_value("Clover Transaction", sale_name, "name", for_update=True)  # serialise per sale
	sale = frappe.get_doc("Clover Transaction", sale_name)

	if sale.status != cc.STATUS_APPROVED or not sale.clover_payment_id:
		frappe.throw(_("Only an Approved sale with a Clover payment id can be refunded or voided."))
	available = refundable_cents(sale)
	if amount_cents <= 0 or amount_cents > available:
		frappe.throw(
			_("Cannot return {0}: only {1} of this sale is still refundable.").format(
				frappe.format_value(amount_cents / 100, {"fieldtype": "Currency"}),
				frappe.format_value(max(available, 0) / 100, {"fieldtype": "Currency"}),
			)
		)
	sale_cents = cc.to_cents(sale.amount)
	if kind == "Void" and not (available == sale_cents and amount_cents == sale_cents):
		frappe.throw(_("A void cancels the whole payment; use a refund for part of it or after a refund."))

	if kind == "Void":
		body = cc.build_void_body()
	else:
		# fullRefund only when returning everything that was charged and nothing was refunded yet.
		body = cc.build_refund_body(None if (available == sale_cents and amount_cents == sale_cents) else amount_cents)

	key = uuid.uuid4().hex  # persisted below, before any HTTP call
	row = frappe.get_doc(
		{
			"doctype": "Clover Transaction",
			"transaction_type": kind,
			"original_transaction": sale.name,
			"invoice_doctype": invoice_doctype,
			"invoice": invoice,
			"pos_profile": sale.pos_profile,
			"clover_device": sale.clover_device,
			"amount": flt(amount_cents / 100, 2),
			"currency": sale.currency,
			"clover_payment_id": sale.clover_payment_id,  # the payment being reversed
			"idempotency_key": key,
			"external_id": key,
			"status": cc.STATUS_CREATED,
			"status_message": _("{0} queued. Sending to the Clover terminal...").format(_(kind)),
			"request_json": cc.dumps(body),
			"cashier": frappe.session.user,
		}
	).insert(ignore_permissions=True)

	frappe.enqueue(
		"clover_payment.reversals.run_reversal",
		queue="long",
		timeout=int(frappe.db.get_value("Clover Device", sale.clover_device, "timeout_seconds") or 120) + 120,
		enqueue_after_commit=True,
		transaction=row.name,
	)
	return row.name


# --------------------------------------------------------------------------------------
# POS return -> Clover refund / void
# --------------------------------------------------------------------------------------


def plan_return_refund(doc):
	"""DRY RUN: what Clover refunds would a submitted return invoice cause? No writes, no HTTP.

	Returns ``{"requested", "allocations": [{sale, amount, kind}], "shortfall", "notes"}``.
	Used by the submit hook and by the smoke test.
	"""
	plan = {"requested": 0.0, "allocations": [], "shortfall": 0.0, "notes": []}
	against = doc.get("return_against")
	if not (doc.get("is_return") and against):
		return plan

	sales = frappe.get_all(
		"Clover Transaction",
		filters={"invoice_doctype": doc.doctype, "invoice": against, "status": cc.STATUS_APPROVED},
		fields=["name", "amount", "refunded_amount", "completed_on", "creation", "clover_device", "clover_payment_id"],
		order_by="creation asc",
	)

	# Which payment mode means "Clover"? Prefer the device that took the original payment.
	device_name = sales[0].clover_device if sales else get_device_name_for_profile(doc.get("pos_profile"), enabled_only=False)
	mode = frappe.db.get_value("Clover Device", device_name, "mode_of_payment") if device_name else None
	if not mode:
		return plan

	# A return's payment rows are negative: -20.00 on CLOVER means "give $20.00 back on the card".
	requested = -sum(flt(p.amount) for p in (doc.get("payments") or []) if p.mode_of_payment == mode and flt(p.amount) < 0)
	plan["requested"] = flt(requested, 2)
	if plan["requested"] <= 0:
		return plan
	if not sales:
		plan["shortfall"] = plan["requested"]
		plan["notes"].append(_("No approved Clover payment was found on {0}; refund the card by hand.").format(against))
		return plan

	now = now_datetime()
	refundable = {}
	for s in sales:
		sale_doc = frappe.get_doc("Clover Transaction", s.name)
		refundable[s.name] = (sale_doc, refundable_cents(sale_doc))
	allocations, shortfall = cc.allocate_refund(
		[(name, cents) for name, (_doc, cents) in refundable.items()], cc.to_cents(plan["requested"])
	)
	for name, take in allocations:
		sale_doc, available = refundable[name]
		sale_cents = cc.to_cents(sale_doc.amount)
		age = time_diff_in_seconds(now, sale_doc.completed_on or sale_doc.creation)
		kind = cc.choose_reversal(sale_cents, sale_cents - available, take, age)
		plan["allocations"].append({"sale": name, "amount": flt(take / 100, 2), "kind": "Void" if kind == "void" else "Refund"})
	plan["shortfall"] = flt(shortfall / 100, 2)
	if shortfall:
		plan["notes"].append(
			_("{0} could not be refunded through Clover (more than was charged / already returned). Refund it by hand.").format(
				frappe.format_value(plan["shortfall"], {"fieldtype": "Currency"})
			)
		)
	return plan


def queue_return_refund(doc):
	"""Queue the Clover refund(s) for a submitted return invoice. Idempotent per return invoice.

	Returns the plan plus ``queued`` (names of the Clover Transaction rows created).
	"""
	already = frappe.get_all(
		"Clover Transaction",
		filters={"invoice_doctype": doc.doctype, "invoice": doc.name, "transaction_type": ("in", REVERSAL_TYPES)},
		pluck="name",
	)
	if already:  # the hook ran before for this return: never queue a second refund
		return {"queued": [], "already": already, "notes": [], "allocations": [], "requested": 0.0, "shortfall": 0.0}

	plan = plan_return_refund(doc)
	queued = []
	for a in plan["allocations"]:
		queued.append(queue_reversal(a["sale"], a["kind"], cc.to_cents(a["amount"]), doc.doctype, doc.name))
	plan["queued"] = queued
	return plan


# --------------------------------------------------------------------------------------
# Background job
# --------------------------------------------------------------------------------------


def run_reversal(transaction, replay=False):
	"""Background job: send the stored refund/void to Clover and record the outcome.

	``replay=True`` re-sends the SAME stored body with the SAME idempotency key to learn what
	happened to a request whose connection dropped (Clover answers with the finished result).
	"""
	allowed = (cc.STATUS_WAITING, cc.STATUS_UNKNOWN) if replay else (cc.STATUS_CREATED,)
	status = frappe.db.get_value("Clover Transaction", transaction, "status", for_update=True)
	if status not in allowed:
		frappe.db.rollback()
		return

	txn = frappe.get_doc("Clover Transaction", transaction)
	sale = frappe.get_doc("Clover Transaction", txn.original_transaction)
	device = frappe.get_doc("Clover Device", txn.clover_device)

	try:
		client = client_for(device)
		client.ping()  # fail fast and clearly if the terminal is offline
	except CloverError as exc:
		if replay:
			save_fields(txn, status_message=_("Still cannot reach Clover: {0}").format(friendly_error(exc, device)))
		else:
			save_fields(
				txn,
				status=cc.STATUS_FAILED,
				status_message=_("Terminal not reachable, nothing was returned. {0}").format(friendly_error(exc, device)),
				completed_on=now_datetime(),
			)
		return

	save_fields(
		txn,
		status=cc.STATUS_WAITING,
		sent_on=now_datetime(),
		status_message=_("Sent to the terminal. For Interac the customer must insert their card."),
	)
	body = json.loads(txn.request_json)
	try:
		if txn.transaction_type == "Void":
			resp = client.void(sale.clover_payment_id, txn.idempotency_key, body)
		else:
			resp = client.refund(sale.clover_payment_id, txn.idempotency_key, body=body)
	except CloverError as exc:
		if exc.request_sent:
			save_fields(
				txn,
				status=cc.STATUS_UNKNOWN,
				status_message=_("Lost the connection after the {0} was sent. It may have gone through. Use 'Check status'.").format(_(txn.transaction_type)),
			)
		else:
			save_fields(
				txn,
				status=cc.STATUS_FAILED,
				status_message=_("Could not reach Clover, nothing was returned."),
				completed_on=now_datetime(),
			)
		return

	_apply_reversal_result(txn, sale, resp)


def _apply_reversal_result(txn, sale, resp):
	"""Record Clover's answer on the reversal row AND the running total on the sale, in one commit."""
	raw = cc.dumps({"http_status": resp.status_code, "body": resp.body})
	if 200 <= resp.status_code < 300:
		# Lock the sale so concurrent reversals add up correctly.
		frappe.db.get_value("Clover Transaction", sale.name, "name", for_update=True)
		sale.reload()
		refunded = flt(sale.refunded_amount) + flt(txn.amount)
		reversal_id = (resp.body.get("id") or resp.body.get("refundId") or "") if isinstance(resp.body, dict) else ""
		sale_values = {
			"refunded_amount": flt(refunded, 2),
			# legacy "Void / Refund" section on the sale shows the latest reversal
			"reversal_type": txn.transaction_type,
			"reversal_amount": txn.amount,
			"reversal_id": reversal_id,
			"reversal_on": now_datetime(),
			"reversal_idempotency_key": txn.idempotency_key,
			"reversal_response_json": raw,
		}
		if refunded >= flt(sale.amount) - 0.005:  # everything returned: the sale itself is closed out
			sale_values["status"] = FINAL_OK[txn.transaction_type]
		frappe.db.set_value("Clover Transaction", sale.name, sale_values)
		txn.db_set(
			{
				"status": FINAL_OK[txn.transaction_type],
				"status_message": _("{0} completed.").format(_(txn.transaction_type)),
				"reversal_id": reversal_id,
				"response_json": raw,
				"completed_on": now_datetime(),
			}
		)
		frappe.db.commit()
		return

	if resp.status_code in DEFINITIVE_REJECTIONS:
		msg = (resp.body.get("message") if isinstance(resp.body, dict) else "") or ""
		save_fields(
			txn,
			status=cc.STATUS_FAILED,
			status_message=_("Clover refused the {0} (HTTP {1}): {2}").format(_(txn.transaction_type), resp.status_code, msg),
			response_json=raw,
			completed_on=now_datetime(),
		)
		return
	save_fields(
		txn,
		status=cc.STATUS_UNKNOWN,
		status_message=_("Clover answered HTTP {0}; the result is not known. Use 'Check status'.").format(resp.status_code),
		response_json=raw,
	)


def retry_reversal(transaction):
	"""Manager action on a Refund/Void row that Failed or is Unknown. Returns a message dict.

	* Unknown -> replay the SAME request with the SAME key (it may already have worked).
	* Failed  -> Clover provably did nothing, so re-queue it with a NEW key (after re-checking
	  that the sale still has that much refundable).
	"""
	txn = frappe.get_doc("Clover Transaction", transaction)
	if txn.transaction_type not in REVERSAL_TYPES:
		frappe.throw(_("Only a Refund or Void row can be retried."))
	if txn.status == cc.STATUS_UNKNOWN:
		frappe.enqueue(
			"clover_payment.reversals.run_reversal", queue="long", timeout=240,
			enqueue_after_commit=True, transaction=txn.name, replay=True,
		)
		return {"status": txn.status, "message": _("Checking with Clover...")}
	if txn.status != cc.STATUS_FAILED:
		frappe.throw(_("Only a Failed or Unknown {0} can be retried.").format(_(txn.transaction_type)))

	sale = frappe.get_doc("Clover Transaction", txn.original_transaction)
	if cc.to_cents(txn.amount) > refundable_cents(sale):
		frappe.throw(_("This sale no longer has that much left to return."))
	key = uuid.uuid4().hex
	txn.db_set(
		{
			"idempotency_key": key,
			"external_id": key,
			"reversal_idempotency_key": key,
			"status": cc.STATUS_CREATED,
			"status_message": _("Retry queued."),
			"completed_on": None,
		},
		commit=True,
	)
	frappe.enqueue(
		"clover_payment.reversals.run_reversal", queue="long", timeout=240,
		enqueue_after_commit=True, transaction=txn.name,
	)
	return {"status": txn.status, "message": _("Retry queued.")}
