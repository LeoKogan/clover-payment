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
		timeout=cint(device.timeout_seconds) + 120,
		enqueue_after_commit=True,
		transaction=txn.name,
	)
	return {"transaction": txn.name, "status": txn.status}


def run_sale(transaction, replay=False):
	"""Background job: talk to Clover and store the outcome. Not whitelisted.

	``replay=True`` re-sends the *stored* request with the *stored* key to find out what happened
	to a sale whose connection dropped (Clover returns the finished payment, or the in-progress one).
	"""
	allowed = (cc.STATUS_WAITING, cc.STATUS_UNKNOWN) if replay else (cc.STATUS_CREATED,)
	# Row lock so two workers (or the stall watchdog) cannot both start the same transaction.
	status = frappe.db.get_value("Clover Transaction", transaction, "status", for_update=True)
	if status not in allowed:
		frappe.db.rollback()
		return

	txn = frappe.get_doc("Clover Transaction", transaction)
	device = frappe.get_doc("Clover Device", txn.clover_device)

	try:
		client = CloverClient.from_device(device)
		client.ping()  # cheap pre-flight so an offline terminal fails fast and clearly
	except CloverError as exc:
		if replay:
			_save(txn, status_message=_("Still cannot reach Clover: {0}").format(_friendly_error(exc, device)))
		else:
			_save(
				txn,
				status=cc.STATUS_FAILED,
				status_message=_("Terminal not reachable, nothing was charged. {0}").format(
					_friendly_error(exc, device)
				),
				completed_on=now_datetime(),
			)
		return

	_save(
		txn,
		status=cc.STATUS_WAITING,
		sent_on=now_datetime(),
		status_message=_("Waiting for the customer to pay on the Clover terminal."),
	)

	try:
		resp = client.sale(json.loads(txn.request_json), txn.idempotency_key)
	except CloverError as exc:
		if exc.request_sent:
			# Connection dropped after sending. The customer MAY have been charged.
			_save(
				txn,
				status=cc.STATUS_UNKNOWN,
				status_message=_(
					"Lost the connection to Clover after the payment was sent. The card may have been charged. "
					"Do not charge again. Use 'Check status'."
				),
			)
		else:
			_save(
				txn,
				status=cc.STATUS_FAILED,
				status_message=_("Could not reach Clover, nothing was charged."),
				completed_on=now_datetime(),
			)
		return

	_apply_result(txn, cc.interpret_payment_response(resp.status_code, resp.body), resp)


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
	_save(txn, **values)


def _save(txn, **values):
	"""Persist fields on the transaction and commit so the polling browser sees them immediately."""
	txn.db_set(values, commit=True)


@frappe.whitelist(methods=["POST"])
def get_status(transaction):
	"""Current state for the POS to poll. Also runs two safety watchdogs (see inline comments)."""
	txn = _get_txn_for_pos_user(transaction)
	device_timeout = cint(frappe.db.get_value("Clover Device", txn.clover_device, "timeout_seconds")) or 120
	hint = ""

	if txn.status == cc.STATUS_CREATED:
		age = time_diff_in_seconds(now_datetime(), txn.creation)
		if age > QUEUE_STALL_FAIL_SECONDS:
			# No worker ever started it, so nothing was sent to Clover. Safe to fail.
			frappe.db.get_value("Clover Transaction", txn.name, "status", for_update=True)
			if frappe.db.get_value("Clover Transaction", txn.name, "status") == cc.STATUS_CREATED:
				_save(
					txn,
					status=cc.STATUS_FAILED,
					status_message=_("The payment was never started (background worker not running). Nothing was charged."),
					completed_on=now_datetime(),
				)
		elif age > QUEUE_STALL_HINT_SECONDS:
			hint = _("Still queued. If this does not start, the background worker may not be running.")

	elif txn.status == cc.STATUS_WAITING and txn.sent_on:
		if time_diff_in_seconds(now_datetime(), txn.sent_on) > device_timeout + WAITING_GRACE_SECONDS:
			# The sale call should have returned by now. Treat as unknown (it MAY have been charged).
			_save(
				txn,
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
	if txn.status not in (cc.STATUS_CREATED, cc.STATUS_WAITING):
		return {"status": txn.status, "message": _("Nothing to cancel.")}

	if txn.status == cc.STATUS_CREATED:
		# Not sent yet: just stop it. run_sale only starts transactions that are still "Created".
		_save(txn, status=cc.STATUS_CANCELLED, status_message=_("Cancelled before it was sent."), completed_on=now_datetime())
		return {"status": cc.STATUS_CANCELLED, "message": txn.status_message}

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
	"""Replay the stored sale (same body + same key) to learn the real outcome of an Unknown sale."""
	txn = _get_txn_for_pos_user(transaction)
	if txn.status not in (cc.STATUS_WAITING, cc.STATUS_UNKNOWN):
		return {"status": txn.status}
	frappe.enqueue(
		"clover_payment.api.run_sale",
		queue="long",
		timeout=120,
		enqueue_after_commit=True,
		transaction=txn.name,
		replay=True,
	)
	return {"status": txn.status, "message": _("Checking with Clover...")}


@frappe.whitelist(methods=["POST"])
def mark_not_charged(transaction, reason):
	"""Manager override: after checking the Clover dashboard that the customer was NOT charged."""
	assert_manager()
	if not (reason or "").strip():
		frappe.throw(_("Please say how you confirmed the customer was not charged."))
	txn = frappe.get_doc("Clover Transaction", transaction)
	if txn.status not in UNRESOLVED_STATUSES:
		frappe.throw(_("Only an unresolved transaction can be marked as not charged."))
	_save(
		txn,
		status=cc.STATUS_FAILED,
		status_message=_("Marked as NOT charged by {0}: {1}").format(frappe.session.user, reason.strip()),
		completed_on=now_datetime(),
	)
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
	txn = frappe.get_doc("Clover Transaction", transaction)
	_assert_reversible(txn)
	return _reverse(txn, "Void", None)


@frappe.whitelist(methods=["POST"])
def refund_transaction(transaction, amount=None):
	"""Refund an Approved sale (all, or ``amount``). Interac refunds need the card inserted.

	TODO(sandbox): confirm refund body fields (``fullRefund`` / ``amount``) and the refund id key
	in the response. TODO(product): hook this to POS returns so the cashier refunds from the POS.
	"""
	assert_manager()
	txn = frappe.get_doc("Clover Transaction", transaction)
	_assert_reversible(txn)
	amount = flt(amount, 2) if amount not in (None, "", 0) else None
	if amount is not None and amount > flt(txn.amount, 2) + 0.005:
		frappe.throw(_("Refund cannot exceed the original amount."))
	return _reverse(txn, "Refund", amount)


def _assert_reversible(txn):
	if txn.status != cc.STATUS_APPROVED or not txn.clover_payment_id:
		frappe.throw(_("Only an Approved transaction with a Clover payment id can be voided or refunded."))


def _reverse(txn, kind, amount):
	device = frappe.get_doc("Clover Device", txn.clover_device)
	client = CloverClient.from_device(device)
	key = uuid.uuid4().hex
	# Persist the key before the call, same rule as sales.
	txn.db_set({"reversal_type": kind, "reversal_idempotency_key": key, "reversal_amount": amount or txn.amount}, commit=True)
	try:
		if kind == "Void":
			resp = client.void(txn.clover_payment_id, key)
		else:
			resp = client.refund(txn.clover_payment_id, key, cc.to_cents(amount) if amount else None)
	except CloverError as exc:
		frappe.throw(_("{0} failed: {1}").format(kind, _friendly_error(exc, device)))

	if 200 <= resp.status_code < 300:
		_save(
			txn,
			status=cc.STATUS_VOIDED if kind == "Void" else cc.STATUS_REFUNDED,
			reversal_id=resp.body.get("id") or "",
			reversal_on=now_datetime(),
			reversal_response_json=cc.dumps({"http_status": resp.status_code, "body": resp.body}),
		)
		return {"status": txn.status, "message": _("{0} completed.").format(kind)}

	frappe.throw(
		_("Clover refused the {0} (HTTP {1}): {2}").format(kind, resp.status_code, resp.body.get("message") or "")
	)
