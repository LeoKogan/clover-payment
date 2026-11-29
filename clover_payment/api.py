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

OAuth, refunds and voids (v0.2.0)
---------------------------------
* ``get_authorize_url`` / ``oauth_callback`` / ``refresh_tokens_now``: Clover OAuth v2 connect
  flow and token renewal (logic in ``clover_payment.oauth``; the callback is the only guest endpoint).
* ``void_transaction`` / ``refund_transaction`` / ``retry_reversal``: queue a reversal of an
  Approved sale (logic in ``clover_payment.reversals``). POS returns call the same code from
  ``events.refund_return_on_submit``. Reversals are logged as Clover Transaction rows of type
  Void/Refund and are idempotent (stored body + key, replayed after a lost connection).
* ``start_sale`` accepts an optional ``receipt_email`` (Clover emails the receipt).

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
from frappe.rate_limiter import rate_limit
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime, time_diff_in_seconds

from clover_payment import clover_client as cc
from clover_payment.clover_client import CloverError
from clover_payment import oauth, reversals
from clover_payment.oauth import client_for
from clover_payment.utils import (
	UNRESOLVED_STATUSES,
	assert_manager,
	friendly_error,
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
		client = client_for(doc)
		client.ping()
		result = {
			"ok": True,
			"message": _("Connected. Clover reached terminal {0} ({1}).").format(
				frappe.bold(doc.device_serial), doc.environment
			),
		}
	except CloverError as exc:
		result = {"ok": False, "message": friendly_error(exc, doc)}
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
def start_sale(pos_profile, invoice_doctype, invoice, amount, receipt_email=None):
	"""Create a Clover Transaction for part/all of a draft POS invoice and queue the terminal sale.

	``receipt_email`` is optional: an address typed by the cashier, otherwise the invoice's
	contact email, otherwise the Customer's email. When one is found it is sent to Clover as
	``receipt_email`` (Clover emails the receipt and skips the on-screen receipt choice, as in
	Clover's Canada test flows). With no address the customer picks a receipt on the terminal.
	"""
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
	email = _resolve_receipt_email(invoice_doc, receipt_email)

	key = uuid.uuid4().hex  # 32 chars; also used as Clover's externalPaymentId
	body = cc.build_sale_body(amount, key, tax_amount=None, receipt_email=email)  # TODO: pass the GST portion if Clover wants taxAmount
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
			"transaction_type": "Sale",
			"receipt_email": email,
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


def _resolve_receipt_email(invoice_doc, typed):
	"""Pick the address for Clover's emailed receipt: cashier-typed > invoice contact > customer."""
	if (typed or "").strip():
		email = cc.clean_email(typed)
		if not email:
			frappe.throw(_("{0} is not a valid email address for the receipt.").format(frappe.bold(typed)))
		return email
	for candidate in (
		invoice_doc.get("contact_email"),
		frappe.db.get_value("Customer", invoice_doc.get("customer"), "email_id") if invoice_doc.get("customer") else None,
	):
		email = cc.clean_email(candidate)
		if email:
			return email
	return None  # optional: the customer chooses a receipt on the terminal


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
		client = client_for(device)
		client.ping()  # cheap pre-flight so an offline terminal fails fast and clearly
	except CloverError as exc:
		if replay:
			_save(txn, status_message=_("Still cannot reach Clover: {0}").format(friendly_error(exc, device)))
		else:
			_save(
				txn,
				status=cc.STATUS_FAILED,
				status_message=_("Terminal not reachable, nothing was charged. {0}").format(
					friendly_error(exc, device)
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
		client_for(device).cancel()
	except CloverError as exc:
		return {"status": txn.status, "message": friendly_error(exc, device)}
	# run_sale will receive Clover's "cancelled" answer and set the final status.
	return {"status": txn.status, "message": _("Cancel sent to the terminal.")}


@frappe.whitelist(methods=["POST"])
def recheck_transaction(transaction):
	"""Replay the stored sale (same body + same key) to learn the real outcome of an Unknown sale."""
	txn = _get_txn_for_pos_user(transaction)
	if txn.status not in (cc.STATUS_WAITING, cc.STATUS_UNKNOWN):
		return {"status": txn.status}
	if txn.transaction_type in reversals.REVERSAL_TYPES:
		# a refund/void row: replay it through the reversal job (same body, same key)
		frappe.enqueue(
			"clover_payment.reversals.run_reversal",
			queue="long",
			timeout=240,
			enqueue_after_commit=True,
			transaction=txn.name,
			replay=True,
		)
		return {"status": txn.status, "message": _("Checking with Clover...")}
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
# OAuth: Connect to Clover (see clover_payment/oauth.py for the whole story)
# --------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def get_authorize_url(device):
	"""Start 'Connect to Clover' for a device: returns the Clover URL to send the merchant to."""
	frappe.has_permission("Clover Device", "write", doc=device, throw=True)
	assert_manager()
	return oauth.start_authorization(device)


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=30, seconds=60)
def oauth_callback(code=None, state=None, merchant_id=None, client_id=None, error=None, **kwargs):
	"""Clover redirects the merchant's browser here after they approve the app.

	Guest-accessible on purpose (Clover's redirect carries no Frappe session), so everything is
	verified from the one-time ``state`` and the ``merchant_id``; see ``oauth.handle_callback``.
	Register ``https://<site>/api/method/clover_payment.api.oauth_callback`` in the Clover app.
	"""
	return oauth.handle_callback(code=code, state=state, merchant_id=merchant_id, client_id=client_id, error=error)


@frappe.whitelist(methods=["POST"])
def refresh_tokens_now(device):
	"""Manager button: renew the device's OAuth token pair right now."""
	frappe.has_permission("Clover Device", "write", doc=device, throw=True)
	assert_manager()
	try:
		did = oauth.refresh_device_tokens(device, force=True)
	except CloverError as exc:
		return {"ok": False, "message": exc.message}
	return {"ok": True, "message": _("Tokens renewed.") if did else _("Nothing to renew for this device.")}


# --------------------------------------------------------------------------------------
# Void / refund (managers, from the Clover Transaction form). Queued, then run in a worker.
# POS returns use the same machinery automatically: see clover_payment/reversals.py.
# --------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def void_transaction(transaction):
	"""Void an Approved sale (whole payment; only valid ~25 min after the sale)."""
	assert_manager()
	sale = frappe.get_doc("Clover Transaction", transaction)
	name = reversals.queue_reversal(sale.name, "Void", cc.to_cents(sale.amount), sale.invoice_doctype, sale.invoice)
	return {"status": sale.status, "message": _("Void queued ({0}).").format(name), "reversal": name}


@frappe.whitelist(methods=["POST"])
def refund_transaction(transaction, amount=None):
	"""Refund an Approved sale: all that is still refundable, or ``amount``. Interac needs the card inserted."""
	assert_manager()
	sale = frappe.get_doc("Clover Transaction", transaction)
	if amount in (None, "", 0, "0"):
		cents = reversals.refundable_cents(sale)
	else:
		cents = cc.to_cents(flt(amount, 2))
	name = reversals.queue_reversal(sale.name, "Refund", cents, sale.invoice_doctype, sale.invoice)
	return {"status": sale.status, "message": _("Refund queued ({0}).").format(name), "reversal": name}


@frappe.whitelist(methods=["POST"])
def retry_reversal(transaction):
	"""Manager: retry a Failed refund/void (new key) or re-check an Unknown one (same key)."""
	assert_manager()
	return reversals.retry_reversal(transaction)
