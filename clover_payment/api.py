"""Whitelisted server API used by the POS screen and by the Clover doctype forms.

Request flow for a card sale
----------------------------
1. Browser -> ``start_sale``: validates the draft invoice, writes a *Clover Transaction*
   (status ``Created``, with a fresh idempotency key) and queues ``run_sale``.
2. Worker -> ``run_sale``: pings the terminal, then calls Clover's blocking
   ``POST /connect/v1/payments``. It returns once the customer has paid/declined/cancelled
   (or the timeout hits) and the result is saved on the transaction.
3. Browser -> ``get_status`` every ~2 s until the status is final, then fills the payment row.
4. ``clover_payment.events.validate_clover_payment`` re-checks everything at submit time.

Why a background job: Clover's sale call blocks for as long as the customer takes at the
terminal (up to ``timeout_seconds``). A web worker must not be tied up that long.

The worker queue must be running (``bench worker`` / supervisor). If it is not, the
transaction stays ``Created`` and ``get_status`` reports a clear hint after 30 s.

Idempotency / money safety
--------------------------
* The key is stored *before* any HTTP call. A timeout never leads to a second charge: the
  transaction becomes ``Unknown`` and is resolved by replaying the SAME request + key.
* While a transaction on an invoice is ``Created`` / ``Waiting`` / ``Unknown`` a new sale on
  that invoice is refused.
"""

import json
import uuid

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime, time_diff_in_seconds

from clover_payment import clover_client as cc
from clover_payment.clover_client import CloverClient, CloverError
from clover_payment.utils import (
	UNRESOLVED_STATUSES,
	assert_manager,
	get_clover_transactions,
	get_device_name_for_profile,
	get_invoice_payable_total,
	sum_amount,
)

INVOICE_DOCTYPES = ("POS Invoice", "Sales Invoice")

# If a sale has been "Waiting" longer than timeout + this grace, the worker probably died.
WAITING_GRACE_SECONDS = 30
# If a transaction is still "Created" after this long, no worker picked it up.
QUEUE_STALL_HINT_SECONDS = 30
QUEUE_STALL_FAIL_SECONDS = 120


# --------------------------------------------------------------------------------------
# Config + connection test
# --------------------------------------------------------------------------------------


@frappe.whitelist()
def get_device_config(pos_profile):
	"""Non-secret Clover settings for a POS Profile, or ``None`` if Clover is not enabled there.

	The POS page calls this to decide whether to show the "Charge on Clover" button.
	"""
	name = get_device_name_for_profile(pos_profile)
	if not name:
		return None
	return frappe.db.get_value(
		"Clover Device",
		name,
		[
			"name",
			"enabled",
			"device_name",
			"device_model",
			"environment",
			"mode_of_payment",
			"allow_manual_fallback",
			"timeout_seconds",
		],
		as_dict=True,
	)


@frappe.whitelist()
def test_connection(device):
	"""Ping the terminal through Clover and report the result. **Never raises for expected failures.**

	With empty / wrong credentials this returns ``{"ok": False, "message": "..."}`` so the form can
	show a readable explanation instead of a stack trace. The outcome is also saved on the device
	(last test status / time / message) so other staff can see it.
	"""
	frappe.has_permission("Clover Device", "write", doc=device, throw=True)
	doc = frappe.get_doc("Clover Device", device)

	# RAID is required to *enable* the device, but a Test Connection without it is still useful:
	# it tells us whether the token is accepted by REST Pay Display at all. A private merchant
	# API token is rejected with HTTP 401 even when every other field is filled.
	missing = [item for item in _missing_credentials(doc) if item != _("Remote App ID (RAID)")]
	if missing:
		result = {
			"ok": False,
			"message": _("Cannot test yet. Please fill in: {0}. Then save and test again.").format(
				", ".join(missing)
			),
		}
		return _record_test(doc, result)

	try:
		client = CloverClient.from_device(doc)
		client.ping()
		result = {
			"ok": True,
			"message": _("Connected. Clover reached terminal {0} ({1}).").format(
				frappe.bold(doc.device_serial), doc.environment
			),
		}
	except CloverError as exc:
		result = {"ok": False, "message": _friendly_error(exc, doc)}
	except Exception:
		# Never let a test button crash with a traceback; log it for us, explain it for them.
		frappe.log_error(title="Clover test connection failed")
		result = {
			"ok": False,
			"message": _("Unexpected error while contacting Clover. It has been logged in Error Log."),
		}
	return _record_test(doc, result)


def _missing_credentials(device):
	missing = []
	if not device.merchant_id:
		missing.append(_("Merchant ID"))
	if not device.device_serial:
		missing.append(_("Device Serial"))
	if not device.raid:
		missing.append(_("Remote App ID (RAID)"))
	if not device.get_password("access_token", raise_exception=False):
		missing.append(_("Access Token"))
	if not device.base_url:
		missing.append(_("Base URL"))
	return missing


def _friendly_error(exc, device):
	"""Plain-language explanation of a failed Clover call for cashiers/managers."""
	code = exc.status_code
	if code in (401, 403):
		# Confirmed 2026-11-28 against api.clover.com with a production merchant private API
		# token (the kind created under Account & Setup → API Tokens): every /connect/v1 call
		# returned HTTP 401 {"message": "Unauthorized", "type": "UNAUTHORIZED"}, including ping,
		# welcome, display and sale, with or without X-POS-Id. The same token returned HTTP 200
		# on GET /v3/merchants/...  Clover's docs require an OAuth token from a developer app
		# for REST Pay Display; the 401 is the merchant-token rejection, not a missing RAID.
		return _(
			"REST Pay Display rejected this access token (HTTP {0} Unauthorized). A private merchant "
			"API token (Account & Setup → API Tokens) can read merchant data, but Clover does not "
			"accept it for device or payment calls. Production needs an OAuth token from a Clover "
			"developer app that has REST Pay Display enabled, plus that app's Remote App ID (RAID)."
		).format(code)
	if code in (400, 404):
		return _(
			"Clover did not accept the request (HTTP {0}). Check the Device Serial, the Remote App ID (RAID) "
			"and that the Cloud Pay Display app is installed and open on the terminal. {1}"
		).format(code, exc.message or "")
	if exc.request_sent is False:
		return _("Could not reach Clover at {0}. Check the internet connection and the Base URL.").format(
			device.base_url
		)
	return exc.message or _("Clover did not respond as expected.")


def _record_test(device, result):
	device.db_set(
		{
			"last_test_status": "Connected" if result["ok"] else "Failed",
			"last_test_on": now_datetime(),
			"last_test_message": result["message"],
		},
		update_modified=False,
		commit=True,
	)
	return result


# --------------------------------------------------------------------------------------
# Sale
# --------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def start_sale(pos_profile, invoice_doctype, invoice, amount):
	"""Create a Clover Transaction for part/all of a draft POS invoice and queue the terminal sale."""
	if invoice_doctype not in INVOICE_DOCTYPES:
		frappe.throw(_("Unsupported invoice type {0}.").format(invoice_doctype))

	invoice_doc = frappe.get_doc(invoice_doctype, invoice)
	frappe.has_permission(invoice_doctype, "write", doc=invoice_doc, throw=True)

	device_name = get_device_name_for_profile(pos_profile)
	if not device_name:
		frappe.throw(_("Clover is not enabled for POS Profile {0}.").format(pos_profile))
	device = frappe.get_doc("Clover Device", device_name)

	# --- validate the invoice the money is for (server-side truth, not the browser's numbers)
	if invoice_doc.docstatus != 0:
		frappe.throw(_("The invoice is already submitted or cancelled."))
	if invoice_doc.get("pos_profile") != pos_profile:
		frappe.throw(_("The invoice belongs to a different POS Profile."))
	company_currency = frappe.get_cached_value("Company", invoice_doc.company, "default_currency")
	if invoice_doc.currency != "CAD" or company_currency != "CAD":
		# Interac and Clover Canada processing are CAD-only for this merchant.
		frappe.throw(_("Clover card payments are only available for CAD invoices."))

	amount = flt(amount, 2)
	if amount <= 0:
		frappe.throw(_("Enter an amount greater than zero."))

	# Lock the invoice row so two clicks (or two tabs) cannot both pass the "nothing in flight"
	# check below and start two sales on the same invoice. Held until this request commits.
	frappe.db.get_value(invoice_doctype, invoice, "name", for_update=True)

	existing = get_clover_transactions(invoice_doctype, invoice)
	blocking = [t for t in existing if t.status in UNRESOLVED_STATUSES]
	if blocking:
		frappe.throw(
			_(
				"Clover transaction {0} on this invoice is still {1}. Wait for it to finish, or use 'Check "
				"status'. Do not charge again until it is resolved."
			).format(blocking[0].name, blocking[0].status),
			title=_("Previous Clover payment unresolved"),
		)

	already_approved = sum_amount([t for t in existing if t.status == cc.STATUS_APPROVED])
	payable = get_invoice_payable_total(invoice_doc)
	if flt(amount + already_approved, 2) > flt(payable, 2) + 0.005:
		frappe.throw(
			_("Clover total {0} would exceed the invoice total {1}.").format(
				frappe.format_value(amount + already_approved, {"fieldtype": "Currency"}),
				frappe.format_value(payable, {"fieldtype": "Currency"}),
			)
		)

	missing = _missing_credentials(device)
	if missing:
		frappe.throw(
			_("Clover device {0} is not fully configured. Missing: {1}").format(device.name, ", ".join(missing))
		)

	# --- persist BEFORE any HTTP: the idempotency key + exact request body for safe replays.
	key = uuid.uuid4().hex  # 32 chars; also used as Clover's externalPaymentId
	body = cc.build_sale_body(amount, key, tax_amount=None)  # TODO: pass the GST portion if Clover wants taxAmount
	txn = frappe.get_doc(
		{
			"doctype": "Clover Transaction",
			"invoice_doctype": invoice_doctype,
			"invoice": invoice,
			"pos_profile": pos_profile,
			"clover_device": device.name,
			"amount": amount,
			"currency": invoice_doc.currency,
			"idempotency_key": key,
			"external_id": key,
			"status": cc.STATUS_CREATED,
			"status_message": _("Queued. Sending to the Clover terminal..."),
			"request_json": cc.dumps(body),
			"cashier": frappe.session.user,
		}
	).insert(ignore_permissions=True)

	frappe.enqueue(
		"clover_payment.api.run_sale",
		queue="long",
		timeout=_job_timeout(device.timeout_seconds),
		enqueue_after_commit=True,
		transaction=txn.name,
	)
	return {"transaction": txn.name, "status": txn.status}


def _job_timeout(timeout_seconds):
	"""RQ job limit: must outlast ping (10 s connect + 20 s read) + sale (10 s + timeout + 20 s)."""
	return (cint(timeout_seconds) or 120) + 120


# Statuses in which the sale request is (or may be) on its way to / at Clover.
IN_FLIGHT = (cc.STATUS_WAITING, cc.STATUS_UNKNOWN)


def run_sale(transaction, replay=False):
	"""Background job: talk to Clover and store the outcome. Not whitelisted.

	``replay=True`` re-sends the *stored* request with the *stored* key to find out what happened
	to a sale whose outcome is Unknown (Clover returns the finished payment, or the in-progress one).

	Every status change goes through ``_save_if``: if a cancel, the stall watchdog, a manager or a
	second replay changed the status first, this job stops instead of overwriting it. No row lock is
	held while talking to Clover.
	"""
	allowed = (cc.STATUS_UNKNOWN,) if replay else (cc.STATUS_CREATED,)
	txn = frappe.get_doc("Clover Transaction", transaction)
	if txn.status not in allowed:
		return
	device = frappe.get_doc("Clover Device", txn.clover_device)

	try:
		client = CloverClient.from_device(device)
		client.ping()  # cheap pre-flight so an offline terminal fails fast and clearly
	except CloverError as exc:
		if replay:
			_save_if(
				txn,
				allowed,
				status_message=_("Still cannot reach Clover, the result is still unknown. {0}").format(
					_friendly_error(exc, device)
				),
			)
		else:
			_save_if(
				txn,
				allowed,
				status=cc.STATUS_FAILED,
				status_message=_("Terminal not reachable, nothing was charged. {0}").format(
					_friendly_error(exc, device)
				),
				completed_on=now_datetime(),
			)
		return

	# Claim the transaction. If it was cancelled / failed by the watchdog / claimed by another replay
	# while we were pinging, nothing is sent.
	if not _save_if(
		txn,
		allowed,
		status=cc.STATUS_WAITING,
		sent_on=now_datetime(),
		status_message=_("Waiting for the customer to pay on the Clover terminal."),
	):
		return

	try:
		resp = client.sale(json.loads(txn.request_json), txn.idempotency_key)
	except CloverError as exc:
		if exc.request_sent or replay:
			# Sent and then lost, or a replay that could not be sent: the ORIGINAL sale may have
			# charged the card, so this must stay Unknown, never Failed.
			_save_if(
				txn,
				IN_FLIGHT,
				status=cc.STATUS_UNKNOWN,
				status_message=_(
					"Lost the connection to Clover. The card may have been charged. "
					"Do not charge again. Use 'Check status'."
				),
			)
		else:
			_save_if(
				txn,
				IN_FLIGHT,
				status=cc.STATUS_FAILED,
				status_message=_("Could not reach Clover, nothing was charged."),
				completed_on=now_datetime(),
			)
		return

	_apply_result(txn, cc.interpret_payment_response(resp.status_code, resp.body, replay=replay), resp)


def _apply_result(txn, result, resp):
	values = {
		"status": result.status,
		"status_message": result.message,
		"response_json": cc.dumps({"http_status": resp.status_code, "body": resp.body}),
	}
	if result.payment_id:
		values["clover_payment_id"] = result.payment_id
	if result.auth_code:
		values["auth_code"] = result.auth_code
	if result.card_brand:
		values["card_brand"] = result.card_brand
	if result.card_last4:
		values["card_last4"] = result.card_last4
	if result.status != cc.STATUS_UNKNOWN:
		values["completed_on"] = now_datetime()

	allowed = IN_FLIGHT
	if result.status == cc.STATUS_APPROVED:
		# Clover saying the card WAS charged beats an earlier local guess (a manager's "not charged"
		# after an Unknown, etc.). Recording it is what lets someone see and refund it.
		allowed = (*IN_FLIGHT, cc.STATUS_FAILED, cc.STATUS_CANCELLED)
		current = frappe.db.get_value("Clover Transaction", txn.name, "status")
		if current in (cc.STATUS_FAILED, cc.STATUS_CANCELLED):
			values["status_message"] = _(
				"Approved by Clover AFTER this was recorded as {0}. The customer WAS charged: check the "
				"invoice for a second payment and refund if needed."
			).format(current)
	_save_if(txn, allowed, **values)


def _save(txn, **values):
	"""Persist fields on the transaction and commit so the polling browser sees them immediately."""
	txn.db_set(values, commit=True)


def _save_if(txn, allowed_statuses, **values):
	"""Like ``_save``, but only if the stored status is still one of ``allowed_statuses``.

	Locks the row, re-reads the status and compares, so concurrent writers (worker, replay, cancel,
	watchdog, manager) cannot overwrite each other's result. Returns True if the values were written.
	"""
	current = frappe.db.get_value("Clover Transaction", txn.name, "status", for_update=True)
	if current not in allowed_statuses:
		frappe.db.rollback()
		return False
	_save(txn, **values)
	return True


@frappe.whitelist(methods=["POST"])
def get_status(transaction):
	"""Current state for the POS to poll. Also runs two safety watchdogs (see inline comments)."""
	txn = _get_txn_for_pos_user(transaction)
	device_timeout = cint(frappe.db.get_value("Clover Device", txn.clover_device, "timeout_seconds")) or 120
	hint = ""

	if txn.status == cc.STATUS_CREATED:
		age = time_diff_in_seconds(now_datetime(), txn.creation)
		if age > QUEUE_STALL_FAIL_SECONDS:
			# No worker sent it. If a worker is pinging right now, it will see Failed and not send.
			_save_if(
				txn,
				(cc.STATUS_CREATED,),
				status=cc.STATUS_FAILED,
				status_message=_("The payment was never started (background worker not running). Nothing was charged."),
				completed_on=now_datetime(),
			)
		elif age > QUEUE_STALL_HINT_SECONDS:
			hint = _("Still queued. If this does not start, the background worker may not be running.")

	elif txn.status == cc.STATUS_WAITING and txn.sent_on:
		if time_diff_in_seconds(now_datetime(), txn.sent_on) > device_timeout + WAITING_GRACE_SECONDS:
			# The sale call should have returned by now. Treat as unknown (it MAY have been charged).
			_save_if(
				txn,
				(cc.STATUS_WAITING,),
				status=cc.STATUS_UNKNOWN,
				status_message=_("No answer from Clover within the timeout. The card may have been charged."),
			)

	txn.reload()
	card = " ".join(filter(None, [txn.card_brand, f"****{txn.card_last4}" if txn.card_last4 else ""]))
	return {
		"name": txn.name,
		"status": txn.status,
		"message": txn.status_message or "",
		"hint": hint,
		"amount": txn.amount,
		"clover_payment_id": txn.clover_payment_id,
		"auth_code": txn.auth_code,
		"card_summary": card,
		"final": txn.status not in UNRESOLVED_STATUSES,
	}


@frappe.whitelist(methods=["POST"])
def cancel_sale(transaction):
	"""Cancel the in-flight sale on the terminal (cashier pressed Cancel)."""
	txn = _get_txn_for_pos_user(transaction)

	if txn.status == cc.STATUS_CREATED:
		# Not sent yet: just stop it. run_sale only sends if it can move the status off "Created".
		if _save_if(
			txn,
			(cc.STATUS_CREATED,),
			status=cc.STATUS_CANCELLED,
			status_message=_("Cancelled before it was sent."),
			completed_on=now_datetime(),
		):
			return {"status": cc.STATUS_CANCELLED, "message": _("Cancelled before it was sent.")}
		txn.reload()  # the worker claimed it first: fall through and cancel on the terminal

	if txn.status != cc.STATUS_WAITING:
		return {"status": txn.status, "message": _("Nothing to cancel.")}

	device = frappe.get_doc("Clover Device", txn.clover_device)
	txn.db_set("cancel_requested", 1, commit=True)
	try:
		CloverClient.from_device(device).cancel()
	except CloverError as exc:
		return {"status": txn.status, "message": _friendly_error(exc, device)}
	# run_sale will receive Clover's "cancelled" answer and set the final status.
	return {"status": txn.status, "message": _("Cancel sent to the terminal.")}


@frappe.whitelist(methods=["POST"])
def recheck_transaction(transaction):
	"""Replay the stored sale (same body + same key) to learn the real outcome of an Unknown sale.

	Only from Unknown: while a sale is Waiting, the original request is still running and a replay
	would race it.
	"""
	txn = _get_txn_for_pos_user(transaction)
	if txn.status != cc.STATUS_UNKNOWN:
		message = _("Still waiting on the terminal.") if txn.status == cc.STATUS_WAITING else ""
		return {"status": txn.status, "message": message}
	device_timeout = frappe.db.get_value("Clover Device", txn.clover_device, "timeout_seconds")
	frappe.enqueue(
		"clover_payment.api.run_sale",
		queue="long",
		timeout=_job_timeout(device_timeout),
		enqueue_after_commit=True,
		transaction=txn.name,
		replay=True,
	)
	return {"status": txn.status, "message": _("Checking with Clover...")}


@frappe.whitelist(methods=["POST"])
def mark_not_charged(transaction, reason):
	"""Manager override: after checking the Clover dashboard that the customer was NOT charged.

	Not allowed while the sale is Waiting on the terminal: the customer could still pay.
	"""
	assert_manager()
	if not (reason or "").strip():
		frappe.throw(_("Please say how you confirmed the customer was not charged."))
	txn = frappe.get_doc("Clover Transaction", transaction)
	allowed = (cc.STATUS_CREATED, cc.STATUS_UNKNOWN)
	if txn.status not in allowed:
		frappe.throw(
			_(
				"Only an Unknown (or never started) transaction can be marked as not charged. A sale that is "
				"still waiting on the terminal must finish or time out first."
			)
		)
	if not _save_if(
		txn,
		allowed,
		status=cc.STATUS_FAILED,
		status_message=_("Marked as NOT charged by {0}: {1}").format(frappe.session.user, reason.strip()),
		completed_on=now_datetime(),
	):
		frappe.throw(_("The transaction changed while you were confirming. Reload it and check again."))
	return {"status": cc.STATUS_FAILED}


def _get_txn_for_pos_user(transaction):
	"""Load a transaction, allowing the cashier who has write access to its invoice."""
	txn = frappe.get_doc("Clover Transaction", transaction)
	if not frappe.has_permission("Clover Transaction", "read", doc=txn):
		frappe.has_permission(txn.invoice_doctype, "write", doc=txn.invoice, throw=True)
	return txn


# --------------------------------------------------------------------------------------
# Void / refund (managers, from the Clover Transaction form)
# --------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def void_transaction(transaction):
	"""Void an Approved sale on the terminal's processor (only valid ~25 min after the sale).

	TODO(sandbox): confirm the void response shape and that Clover auto-converts a late void to a
	refund as documented. Success here = any 2xx answer.
	"""
	assert_manager()
	return _reverse(transaction, "Void", None)


@frappe.whitelist(methods=["POST"])
def refund_transaction(transaction, amount=None):
	"""Refund an Approved sale (everything that is left, or ``amount``). Interac refunds need the card inserted.

	TODO(sandbox): confirm refund body fields (``fullRefund`` / ``amount``) and the refund id key
	in the response. TODO(product): hook this to POS returns so the cashier refunds from the POS.
	"""
	assert_manager()
	if amount in (None, ""):
		amount = None
	else:
		amount = flt(amount, 2)
		if amount <= 0:
			frappe.throw(_("Enter a refund amount greater than zero, or leave it empty to refund everything that is left."))
	return _reverse(transaction, "Refund", amount)


def _money(value):
	return frappe.format_value(value, {"fieldtype": "Currency"})


def _reverse(transaction, kind, amount):
	"""Send a void/refund with an idempotency key that is persisted first and REUSED until resolved.

	If a previous attempt was sent but its outcome was lost (timeout, 5xx), ``reversal_pending`` stays
	set and pressing the button again re-sends the same request with the same key, so Clover reports
	the original outcome instead of reversing twice.
	"""
	# Row lock: two clicks must not both decide "no reversal pending" and mint two keys.
	frappe.db.get_value("Clover Transaction", transaction, "name", for_update=True)
	txn = frappe.get_doc("Clover Transaction", transaction)
	total = flt(txn.amount, 2)
	refunded = flt(txn.refunded_amount, 2)
	remaining = flt(total - refunded, 2)

	if not txn.clover_payment_id:
		frappe.throw(_("This transaction has no Clover payment id, so it cannot be voided or refunded."))
	if kind == "Void":
		if txn.status != cc.STATUS_APPROVED or refunded > 0:
			frappe.throw(_("Only an Approved transaction that has not been refunded can be voided."))
		amount = total
	else:
		if txn.status not in (cc.STATUS_APPROVED, cc.STATUS_PARTIALLY_REFUNDED):
			frappe.throw(_("Only an Approved or Partially Refunded transaction can be refunded."))
		if amount is None:
			amount = remaining
		if amount > remaining + 0.005:
			frappe.throw(_("Refund cannot exceed what is left on this payment ({0}).").format(_money(remaining)))

	device = frappe.get_doc("Clover Device", txn.clover_device)
	try:
		client = CloverClient.from_device(device)
	except CloverError as exc:
		frappe.throw(_("{0} failed, nothing was sent: {1}").format(kind, _friendly_error(exc, device)))

	if cint(txn.reversal_pending):
		if txn.reversal_type != kind or abs(flt(txn.reversal_amount) - amount) > 0.005:
			frappe.throw(
				_(
					"A {0} of {1} was sent earlier and its result is not confirmed. Repeat that {0} with the "
					"same amount first; it re-sends the same request so nothing is reversed twice."
				).format(_(txn.reversal_type), _money(txn.reversal_amount))
			)
		key = txn.reversal_idempotency_key
	else:
		key = uuid.uuid4().hex
		# Persist the key before the call, same rule as sales.
		txn.db_set(
			{"reversal_type": kind, "reversal_idempotency_key": key, "reversal_amount": amount, "reversal_pending": 1},
			commit=True,
		)

	try:
		if kind == "Void":
			resp = client.void(txn.clover_payment_id, key)
		else:
			# First refund of the whole amount: fullRefund. Otherwise an explicit amount. Both are
			# fixed by (amount, refunded), which cannot change while this attempt is pending.
			full = refunded <= 0.004 and abs(amount - total) <= 0.005
			resp = client.refund(txn.clover_payment_id, key, None if full else cc.to_cents(amount))
	except CloverError as exc:
		if not exc.request_sent:
			txn.db_set("reversal_pending", 0, commit=True)
			frappe.throw(_("{0} failed, nothing was sent: {1}").format(kind, _friendly_error(exc, device)))
		frappe.throw(
			_(
				"{0} result not confirmed ({1}). It MAY have gone through. Press {0} again with the same amount: "
				"the same request is re-sent and Clover reports what happened, without reversing twice."
			).format(kind, _friendly_error(exc, device))
		)

	response_json = cc.dumps({"http_status": resp.status_code, "body": resp.body})
	if 200 <= resp.status_code < 300:
		values = {
			"reversal_pending": 0,
			"reversal_id": resp.body.get("id") or "",
			"reversal_on": now_datetime(),
			"reversal_response_json": response_json,
		}
		if kind == "Void":
			values["status"] = cc.STATUS_VOIDED
		else:
			new_refunded = flt(refunded + amount, 2)
			values["refunded_amount"] = new_refunded
			values["status"] = (
				cc.STATUS_REFUNDED if new_refunded >= total - 0.005 else cc.STATUS_PARTIALLY_REFUNDED
			)
		_save(txn, **values)
		return {"status": values["status"], "message": _("{0} completed.").format(kind)}

	if resp.status_code >= 500 or resp.status_code in (409, 429):
		# May have been processed, or an earlier attempt with this key is still running: keep the key.
		txn.db_set("reversal_response_json", response_json, commit=True)
		frappe.throw(
			_(
				"Clover did not confirm the {0} (HTTP {1}). It MAY have gone through. Press {0} again with the "
				"same amount to check; the same request is re-sent."
			).format(kind, resp.status_code)
		)

	txn.db_set({"reversal_pending": 0, "reversal_response_json": response_json}, commit=True)
	frappe.throw(
		_("Clover refused the {0} (HTTP {1}): {2}").format(kind, resp.status_code, resp.body.get("message") or "")
	)
