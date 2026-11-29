"""Smoke test for v0.2.0 (OAuth, receipt_email, return refunds) that needs NO Clover device.

TEST SITES ONLY. Run on the test copy:

    bench --site crafted-pos.localhost execute clover_payment.tests.smoke_v020.run

* Every Clover HTTP call is replaced by an in-process fake (``requests.request`` / ``requests.post``
  are patched), so no real payment, refund or token request can leave the machine.
* It creates a temporary Clover Device on the "GLWH - POS" profile plus some Clover Transaction
  rows, and deletes them all at the end (also on failure). The real "TEST CFMW POS" device is
  never touched. Fake secrets only ("NOT-A-REAL-...").

``prepare_http_callback_test`` / ``cleanup_http_callback_test`` are a separate pair used to check
the REAL guest endpoint over HTTP with a fake code (see the README).
"""

import time
from contextlib import contextmanager
from unittest import mock

import frappe
from frappe.utils import add_to_date, get_datetime, now_datetime
from frappe.utils.password import get_decrypted_password

from clover_payment import api, events, oauth, reversals
from clover_payment import clover_client as cc

PROFILE = "GLWH - POS"  # an existing test profile with no Clover device of its own
DEVICE = PROFILE  # Clover Device is named after its POS Profile (autoname field:pos_profile)
DEVICE_NAME = "SMOKE V020 DEVICE"  # the temp device is recognised (and only deleted) by this title
DRAFT_INVOICE = "ACC-PSINV-2026-00001"  # draft POS Invoice on that profile
ORIGINAL_INVOICE = "ACC-PSINV-2026-00002"  # any existing invoice: only used as a link target
results = []


def check(name, condition, detail=""):
	results.append((name, bool(condition)))
	print(("PASS " if condition else "FAIL ") + name + (f"  [{detail}]" if detail and not condition else ""))


def _refuse_unless_test_site():
	site = frappe.local.site
	host = (frappe.conf.get("host_name") or "")
	if not site.endswith(".localhost") or "craftedgoods.ca" in host:
		raise RuntimeError(f"Refusing to run the smoke test on {site}: test sites only.")


class FakeClover:
	"""Stands in for Clover's REST + OAuth endpoints. ``script`` maps a substring of the URL to a
	list of responses (status, body) or exceptions, consumed in order; default is 200 {}."""

	def __init__(self):
		self.calls = []
		self.script = {}

	def _next(self, url):
		for needle, queue in self.script.items():
			if needle in url and queue:
				return queue.pop(0)
		return None

	def _respond(self, method, url, headers, json_body):
		self.calls.append({"method": method, "url": url, "key": (headers or {}).get("Idempotency-Key"), "json": json_body})
		item = self._next(url)
		if isinstance(item, Exception):
			raise item
		if item is None:
			item = (200, {"connected": True} if url.endswith("/ping") else {"id": "FAKE-OK"})
		status, body = item
		r = mock.Mock(status_code=status, text="")
		r.json.return_value = body
		return r

	def request(self, method, url, headers=None, json=None, timeout=None):
		return self._respond(method, url, headers, json)

	def post(self, url, json=None, headers=None, timeout=None):
		return self._respond("POST", url, headers, json)


@contextmanager
def fake_clover(fake):
	enqueued = []
	with mock.patch.object(cc.requests, "request", fake.request), mock.patch.object(
		cc.requests, "post", fake.post
	), mock.patch.object(frappe, "enqueue", lambda *a, **k: enqueued.append((a, k))):
		fake.enqueued = enqueued
		yield fake


def _drop_device():
	"""Delete the temp device, but never a real one that happens to sit on the same profile."""
	if frappe.db.exists("Clover Device", DEVICE):
		if frappe.db.get_value("Clover Device", DEVICE, "device_name") != DEVICE_NAME:
			raise RuntimeError(f"{DEVICE} is a real Clover Device, not the smoke-test one: refusing to touch it.")
		frappe.delete_doc("Clover Device", DEVICE, force=1, ignore_permissions=True)


def _make_device(env="Sandbox"):
	_drop_device()
	doc = frappe.get_doc(
		{
			"doctype": "Clover Device",
			"pos_profile": PROFILE,
			"device_name": DEVICE_NAME,
			"enabled": 0,
			"mode_of_payment": "CLOVER",
			"environment": env,
			"region": "Canada",
			"merchant_id": "SMOKEMID",
			"device_serial": "SMOKESERIAL",
			"raid": "SMOKE.RAID",
			"app_id": "SMOKEAPP",
			"timeout_seconds": 60,
		}
	)
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return doc.name


def _tokens(access="NOT-A-REAL-ACCESS", refresh="NOT-A-REAL-REFRESH", a_in=3600, r_in=90 * 86400):
	now = int(time.time())
	return {
		"access_token": access,
		"access_token_expiration": now + a_in,
		"refresh_token": refresh,
		"refresh_token_expiration": now + r_in,
	}


def _device_dt(device, field):
	return frappe.db.get_value("Clover Device", device, field)


def _set_expiry(device, access_in, refresh_in=90 * 86400):
	frappe.db.set_value(
		"Clover Device",
		device,
		{
			"access_token_expires_on": add_to_date(now_datetime(), seconds=access_in),
			"refresh_token_expires_on": add_to_date(now_datetime(), seconds=refresh_in),
		},
		update_modified=False,
	)
	frappe.db.commit()


def _state_from_url(url):
	from urllib.parse import parse_qs, urlparse

	return parse_qs(urlparse(url).query)["state"][0]


def _reset_response():
	frappe.local.response = frappe._dict()


def _sale(amount, payment_id, minutes_old=1):
	row = frappe.get_doc(
		{
			"doctype": "Clover Transaction",
			"transaction_type": "Sale",
			"invoice_doctype": "POS Invoice",
			"invoice": ORIGINAL_INVOICE,
			"pos_profile": PROFILE,
			"clover_device": DEVICE,
			"amount": amount,
			"currency": "CAD",
			"status": "Approved",
			"clover_payment_id": payment_id,
			"idempotency_key": payment_id + "-key",
			"external_id": payment_id + "-key",
			"completed_on": add_to_date(now_datetime(), minutes=-minutes_old),
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()
	return row.name


def _return_doc(name_placeholder, amount):
	"""A stand-in for a submitted return invoice (the link target must be a real invoice name)."""
	return frappe._dict(
		doctype="POS Invoice",
		name=name_placeholder,
		is_return=1,
		return_against=ORIGINAL_INVOICE,
		pos_profile=PROFILE,
		payments=[frappe._dict(mode_of_payment="CLOVER", amount=-amount)],
	)


def _free():
	"""Re-point finished reversal rows at another invoice so the placeholder return name can be reused
	(the real hook is idempotent per return invoice name, which these scenarios would otherwise trip)."""
	for rr in frappe.get_all("Clover Transaction", filters={"invoice": DRAFT_INVOICE, "transaction_type": ["in", ["Refund", "Void"]]}, pluck="name"):
		frappe.db.set_value("Clover Transaction", rr, "invoice", ORIGINAL_INVOICE)
	frappe.db.commit()


def _delete_rows():
	for kind in ("Refund", "Void", "Sale"):  # reversal rows first (they link to sales)
		for name in frappe.get_all("Clover Transaction", filters={"clover_device": DEVICE, "transaction_type": kind}, pluck="name"):
			frappe.delete_doc("Clover Transaction", name, force=1, ignore_permissions=True)
	frappe.db.commit()


# --------------------------------------------------------------------------------------


def test_authorize_and_callback():
	print("\n== OAuth: authorize URL + callback ==")
	settings = frappe.get_single("Clover Settings")
	settings.sandbox_app_secret = "NOT-A-REAL-SECRET"
	settings.save(ignore_permissions=True)
	frappe.db.commit()
	device = _make_device()
	fake = FakeClover()

	# --- authorize URL
	info = api.get_authorize_url(device)
	state = _state_from_url(info["url"])
	check("authorize URL host is the sandbox host", info["url"].startswith("https://sandbox.dev.clover.com/oauth/v2/authorize?"))
	check("authorize URL carries client_id/redirect/state/response_type", all(x in info["url"] for x in ("client_id=SMOKEAPP", "response_type=code", "state=", "redirect_uri=")))
	check("redirect_uri is this site's oauth_callback", info["redirect_uri"].endswith("/api/method/clover_payment.api.oauth_callback"), info["redirect_uri"])
	stored = _device_dt(device, "oauth_state_hash")
	check("only the SHA-256 of the state is stored", stored == oauth.hash_state(state) and state not in str(stored))

	with fake_clover(fake):
		# --- bad callbacks (nothing must reach Clover)
		_reset_response(); oauth.handle_callback(code="x", state=None, merchant_id="SMOKEMID")
		check("callback without state is refused (400)", frappe.local.response.get("http_status_code") == 400)
		_reset_response(); oauth.handle_callback(code="x", state="not-a-state", merchant_id="SMOKEMID")
		check("callback with unknown state is refused (400)", frappe.local.response.get("http_status_code") == 400)
		check("no Clover call was made for bad callbacks", not fake.calls)

		# --- wrong merchant: refused, and the state is burned (cannot be replayed)
		_reset_response(); oauth.handle_callback(code="x", state=state, merchant_id="SOMEONE-ELSE", client_id="SMOKEAPP")
		check("callback for a different merchant is refused", frappe.local.response.get("http_status_code") == 400)
		check("state is single-use even after a refusal", not _device_dt(device, "oauth_state_hash"))
		check("still no Clover call", not fake.calls)
		_reset_response(); oauth.handle_callback(code="x", state=state, merchant_id="SMOKEMID")
		check("replaying the same state is refused", frappe.local.response.get("http_status_code") == 400 and not fake.calls)

		# --- expired state
		state2 = _state_from_url(api.get_authorize_url(device)["url"])
		frappe.db.set_value("Clover Device", device, "oauth_state_expires", add_to_date(now_datetime(), minutes=-1), update_modified=False)
		_reset_response(); oauth.handle_callback(code="x", state=state2, merchant_id="SMOKEMID")
		check("expired state is refused", frappe.local.response.get("http_status_code") == 400 and not fake.calls)

		# --- Clover rejects the code (fake / used code) -> graceful 502 page, nothing stored
		state3 = _state_from_url(api.get_authorize_url(device)["url"])
		fake.script["/oauth/v2/token"] = [(400, {"message": "Invalid authorization code"})]
		_reset_response(); oauth.handle_callback(code="FAKE-CODE", state=state3, merchant_id="SMOKEMID", client_id="SMOKEAPP")
		check("fake code is handled gracefully (502 page, no crash)", frappe.local.response.get("http_status_code") == 502)
		check("no token stored after a rejected code", not get_decrypted_password("Clover Device", device, "access_token", raise_exception=False))
		check("device shows why it failed", "Connect failed" in (_device_dt(device, "oauth_status") or ""))
		check("token request used the sandbox host + the secret from Settings", fake.calls[-1]["url"] == "https://apisandbox.dev.clover.com/oauth/v2/token" and fake.calls[-1]["json"]["client_secret"] == "NOT-A-REAL-SECRET")

		# --- Clover unreachable -> graceful too
		state4 = _state_from_url(api.get_authorize_url(device)["url"])
		fake.script["/oauth/v2/token"] = [cc.requests.exceptions.ConnectionError("NameResolutionError dns down")]
		_reset_response(); oauth.handle_callback(code="FAKE-CODE", state=state4, merchant_id="SMOKEMID")
		check("Clover unreachable is handled gracefully", frappe.local.response.get("http_status_code") == 502)

		# --- success
		state5 = _state_from_url(api.get_authorize_url(device)["url"])
		fake.script["/oauth/v2/token"] = [(200, _tokens("AT-ONE", "RT-ONE"))]
		_reset_response(); oauth.handle_callback(code="GOOD-CODE", state=state5, merchant_id="SMOKEMID", client_id="SMOKEAPP")
		check("success redirects to the Clover Device form", frappe.local.response.get("type") == "redirect" and "/desk/clover-device/" in frappe.local.response.get("location", ""))
		check("access token stored encrypted + readable server-side", get_decrypted_password("Clover Device", device, "access_token") == "AT-ONE")
		check("refresh token stored encrypted + readable server-side", get_decrypted_password("Clover Device", device, "refresh_token") == "RT-ONE")
		check("DB column never holds the plaintext token", "AT-ONE" not in str(frappe.db.get_value("Clover Device", device, ["access_token", "refresh_token"])))
		check("expiry datetimes saved", bool(_device_dt(device, "access_token_expires_on")) and bool(_device_dt(device, "refresh_token_expires_on")))
		ttl = (get_datetime(_device_dt(device, "access_token_expires_on")) - now_datetime()).total_seconds()
		check("expiry converted correctly (about 1 hour away)", 3400 < ttl < 3700, str(ttl))
		check("connected-on stamped", bool(_device_dt(device, "oauth_connected_on")))

		# --- merchant id is filled in when the device had none
		frappe.db.set_value("Clover Device", device, "merchant_id", "", update_modified=False)
		state6 = _state_from_url(api.get_authorize_url(device)["url"])
		fake.script["/oauth/v2/token"] = [(200, _tokens("AT-TWO", "RT-TWO"))]
		_reset_response(); oauth.handle_callback(code="GOOD-CODE", state=state6, merchant_id="MERCHANT-FROM-CLOVER")
		check("blank Merchant ID is filled from Clover", _device_dt(device, "merchant_id") == "MERCHANT-FROM-CLOVER")
		frappe.db.set_value("Clover Device", device, "merchant_id", "SMOKEMID", update_modified=False)
		frappe.db.commit()

	# --- the whitelisted function itself is guest-accessible and rate limited
	fn = frappe.get_attr("clover_payment.api.oauth_callback")
	check("oauth_callback is whitelisted for guests", fn in frappe.guest_methods and frappe.allowed_http_methods_for_whitelisted_func.get(fn) == ["GET"])
	return device


def test_refresh(device):
	print("\n== OAuth: refresh ==")
	fake = FakeClover()
	with fake_clover(fake):
		# fresh token: no call
		_set_expiry(device, access_in=3600)
		check("fresh token is not refreshed", oauth.refresh_device_tokens(device) is False and not fake.calls)

		# about to expire: refreshed on use, pair replaced
		_set_expiry(device, access_in=120)
		fake.script["/oauth/v2/refresh"] = [(200, _tokens("AT-NEW", "RT-NEW"))]
		client = oauth.client_for(frappe.get_doc("Clover Device", device))
		refresh_calls = [c for c in fake.calls if c["url"].endswith("/oauth/v2/refresh")]
		check("token near expiry is refreshed when used", len(refresh_calls) == 1)
		check("refresh sends client_id + the OLD refresh token only", refresh_calls[0]["json"] == {"client_id": "SMOKEAPP", "refresh_token": "RT-TWO"}, str(refresh_calls[0]["json"].keys()))
		check("refresh host is the sandbox host", refresh_calls[0]["url"] == "https://apisandbox.dev.clover.com/oauth/v2/refresh")
		check("new pair replaced the old one", get_decrypted_password("Clover Device", device, "access_token") == "AT-NEW" and get_decrypted_password("Clover Device", device, "refresh_token") == "RT-NEW")
		check("the client built after refresh uses the NEW access token", client.access_token == "AT-NEW")
		n = len(fake.calls)
		oauth.client_for(frappe.get_doc("Clover Device", device))
		check("second use does not refresh again", len([c for c in fake.calls[n:] if "refresh" in c["url"]]) == 0)

		# scheduler margin (20 min) picks up a token the on-use margin (5 min) would not
		_set_expiry(device, access_in=15 * 60)
		check("on-use margin leaves a 15-minute token alone", oauth.refresh_device_tokens(device) is False)
		fake.script["/oauth/v2/refresh"] = [(200, _tokens("AT-SCHED", "RT-SCHED"))]
		oauth.refresh_expiring_tokens()
		check("scheduler job renews a token expiring within 20 minutes", get_decrypted_password("Clover Device", device, "access_token") == "AT-SCHED")

		# Clover rejects the refresh token
		_set_expiry(device, access_in=60)
		fake.script["/oauth/v2/refresh"] = [(400, {"message": "invalid refresh token"})]
		raised = False
		try:
			oauth.refresh_device_tokens(device)
		except cc.CloverError:
			raised = True
		check("rejected refresh raises", raised)
		check("device flagged 'Reconnect required'", "Reconnect required" in (_device_dt(device, "oauth_status") or ""))
		check("existing tokens kept after a rejected refresh", get_decrypted_password("Clover Device", device, "access_token") == "AT-SCHED")

		# ensure_fresh_token: carries on while the access token still works, raises once it has expired
		_set_expiry(device, access_in=120)
		fake.script["/oauth/v2/refresh"] = [(503, {})]
		try:
			oauth.ensure_fresh_token(device)
			ok = True
		except cc.CloverError:
			ok = False
		check("refresh outage with a still-valid access token does not break the sale", ok)
		_set_expiry(device, access_in=-60)
		fake.script["/oauth/v2/refresh"] = [(503, {})]
		try:
			oauth.ensure_fresh_token(device)
			ok = False
		except cc.CloverError:
			ok = True
		check("refresh outage with an EXPIRED access token raises a clear error", ok)

		# dead refresh token
		_set_expiry(device, access_in=-60, refresh_in=-60)
		n = len(fake.calls)
		try:
			oauth.refresh_device_tokens(device)
			ok = False
		except cc.CloverError:
			ok = True
		check("expired refresh token -> reconnect required, no Clover call", ok and len(fake.calls) == n)

		# pasted sandbox merchant token (no expiry) is never refreshed
		frappe.db.set_value("Clover Device", device, {"access_token_expires_on": None, "refresh_token_expires_on": None}, update_modified=False)
		n = len(fake.calls)
		check("a hand-pasted token with no expiry is left alone", oauth.refresh_device_tokens(device) is False and len(fake.calls) == n)
	frappe.db.commit()


def test_scheduler_hook():
	print("\n== Hooks ==")
	cron = frappe.get_hooks("scheduler_events").get("cron", {})
	check("scheduler cron hook registered", any("clover_payment.oauth.refresh_expiring_tokens" in v for v in cron.values()), str(cron))
	ev = frappe.get_hooks("doc_events")
	check("on_submit return hook registered for POS Invoice + Sales Invoice", all("clover_payment.events.refund_return_on_submit" in (ev.get(dt, {}).get("on_submit") or []) for dt in ("POS Invoice", "Sales Invoice")) if isinstance(ev, dict) else False, str(ev)[:200])


def test_receipt_email(device):
	print("\n== receipt_email on sale ==")
	frappe.db.set_value("Clover Device", device, "enabled", 1, update_modified=False)
	frappe.db.commit()
	fake = FakeClover()
	names = []
	with fake_clover(fake):
		r = api.start_sale(PROFILE, "POS Invoice", DRAFT_INVOICE, 13.0, receipt_email="Customer.Name@Example.com")
		names.append(r["transaction"])
		txn = frappe.get_doc("Clover Transaction", r["transaction"])
		body = frappe.parse_json(txn.request_json)
		check("typed receipt email is sent to Clover", body.get("receipt_email") == "Customer.Name@Example.com", str(body))
		check("receipt email logged on the transaction", txn.receipt_email == "Customer.Name@Example.com")
		check("sale body keeps final+externalPaymentId", body.get("final") is True and body.get("externalPaymentId") == txn.external_id and body.get("amount") == 1300)
		frappe.db.set_value("Clover Transaction", txn.name, "status", "Cancelled")  # unblock the next attempt
		frappe.db.commit()

		r = api.start_sale(PROFILE, "POS Invoice", DRAFT_INVOICE, 13.0)
		names.append(r["transaction"])
		body = frappe.parse_json(frappe.db.get_value("Clover Transaction", r["transaction"], "request_json"))
		cust = frappe.db.get_value("POS Invoice", DRAFT_INVOICE, "contact_email") or frappe.db.get_value("Customer", frappe.db.get_value("POS Invoice", DRAFT_INVOICE, "customer"), "email_id")
		check("no typed address -> invoice/customer email used, or none sent", body.get("receipt_email") == cc.clean_email(cust))
		frappe.db.set_value("Clover Transaction", r["transaction"], "status", "Cancelled")
		frappe.db.commit()

		threw = False
		try:
			api.start_sale(PROFILE, "POS Invoice", DRAFT_INVOICE, 13.0, receipt_email="not an email")
		except frappe.ValidationError:
			threw = True
		check("a typed junk address is rejected before anything is queued", threw)
		check("start_sale queued run_sale jobs (not executed)", len(fake.enqueued) == 2 and not [c for c in fake.calls if "/payments" in c["url"]])
	for n in names:
		frappe.delete_doc("Clover Transaction", n, force=1, ignore_permissions=True)
	frappe.db.set_value("Clover Device", device, "enabled", 0, update_modified=False)
	frappe.db.commit()


def test_returns(device):
	print("\n== POS return -> Clover refund / void ==")
	fake = FakeClover()
	with fake_clover(fake):
		# A) full, recent return -> VOID, dry run writes nothing
		sale = _sale(13, "SMOKEPAY1", minutes_old=2)
		plan = reversals.plan_return_refund(_return_doc(DRAFT_INVOICE, 13))
		check("dry run: full return of a fresh sale plans a Void", [(a["kind"], a["amount"]) for a in plan["allocations"]] == [("Void", 13.0)], str(plan))
		check("dry run wrote no rows and made no calls", frappe.db.count("Clover Transaction", {"transaction_type": ["in", ["Refund", "Void"]], "clover_device": DEVICE}) == 0 and not fake.calls)

		# B) hook end to end (queues, never runs Clover inline)
		doc = _return_doc(DRAFT_INVOICE, 13)
		events.refund_return_on_submit(doc)
		rows = frappe.get_all("Clover Transaction", filters={"clover_device": DEVICE, "transaction_type": "Void"}, fields=["name", "status", "idempotency_key", "request_json", "original_transaction"])
		check("hook queued exactly one Void row (status Created) with a stored key", len(rows) == 1 and rows[0].status == "Created" and len(rows[0].idempotency_key) == 32)
		check("void body carries voidReason", frappe.parse_json(rows[0].request_json) == {"voidReason": "USER_CANCEL"})
		check("return was not blocked and Clover was not called inline", not fake.calls and len(fake.enqueued) == 1)
		events.refund_return_on_submit(doc)
		check("running the hook again does not queue a second refund (idempotent)", frappe.db.count("Clover Transaction", {"clover_device": DEVICE, "transaction_type": "Void"}) == 1)

		# worker: void succeeds
		fake.script["/void"] = [(200, {"paymentId": "SMOKEPAY1", "voidStatus": "SENT_TO_SERVER"})]
		reversals.run_reversal(rows[0].name)
		row = frappe.get_doc("Clover Transaction", rows[0].name)
		sale_doc = frappe.get_doc("Clover Transaction", sale)
		void_call = [c for c in fake.calls if c["url"].endswith("/connect/v1/payments/SMOKEPAY1/void")]
		check("worker posted to /payments/{id}/void with the stored Idempotency-Key", len(void_call) == 1 and void_call[0]["key"] == row.idempotency_key)
		check("void row Voided, sale closed out as Voided", row.status == "Voided" and sale_doc.status == "Voided" and sale_doc.refunded_amount == 13)
		check("device was pinged before the void", any(c["url"].endswith("/device/ping") for c in fake.calls))

		# C) partial returns of one sale, refunded in two steps
		_free()
		fake.calls.clear(); fake.enqueued.clear()
		sale = _sale(13, "SMOKEPAY2", minutes_old=2)
		events.refund_return_on_submit(_return_doc(DRAFT_INVOICE, 5))
		r1 = frappe.get_all("Clover Transaction", filters={"original_transaction": sale}, fields=["name", "request_json", "transaction_type"])
		check("partial return of a fresh sale is a Refund (never a Void)", len(r1) == 1 and r1[0].transaction_type == "Refund" and frappe.parse_json(r1[0].request_json) == {"amount": 500})
		# a 2nd return while the 1st is still in flight can only take what is left
		plan = reversals.plan_return_refund(_return_doc("ACC-PSINV-2026-00002", 20))
		check("in-flight refunds reduce what is refundable (shortfall reported)", plan["shortfall"] == 12.0 and plan["allocations"][0]["amount"] == 8.0, str(plan))
		fake.script["/refunds"] = [(200, {"id": "RF1"})]
		reversals.run_reversal(r1[0].name)
		sale_doc = frappe.get_doc("Clover Transaction", sale)
		check("partial refund recorded, sale stays Approved with refunded=5", sale_doc.status == "Approved" and sale_doc.refunded_amount == 5)
		ref_call = [c for c in fake.calls if c["url"].endswith("/connect/v1/payments/SMOKEPAY2/refunds")][0]
		check("refund body is {amount: 500}", ref_call["json"] == {"amount": 500})

		# D) a dropped connection -> Unknown -> replay with the SAME key -> refunded once
		_free()
		doc2 = _return_doc(DRAFT_INVOICE, 8)
		fake.enqueued.clear()
		plan = reversals.queue_return_refund(doc2)
		r2 = plan["queued"][0]
		fake.script["/refunds"] = [cc.requests.exceptions.ReadTimeout("device busy")]
		reversals.run_reversal(r2)
		check("connection dropped after send -> Unknown (may have been refunded)", frappe.db.get_value("Clover Transaction", r2, "status") == "Unknown")
		key_before = frappe.db.get_value("Clover Transaction", r2, "idempotency_key")
		fake.script["/refunds"] = [(200, {"id": "RF2"})]
		reversals.run_reversal(r2, replay=True)
		replay_call = [c for c in fake.calls if c["url"].endswith("/SMOKEPAY2/refunds")][-1]
		check("replay re-sent the same Idempotency-Key", replay_call["key"] == key_before)
		sale_doc = frappe.get_doc("Clover Transaction", sale)
		check("replay succeeded: refunded once (13 total) and sale closed as Refunded", frappe.db.get_value("Clover Transaction", r2, "status") == "Refunded" and sale_doc.refunded_amount == 13 and sale_doc.status == "Refunded", f"{sale_doc.refunded_amount} {sale_doc.status}")
		n = len(fake.calls)
		reversals.run_reversal(r2, replay=True)
		check("a finished refund cannot be replayed again", len(fake.calls) == n and frappe.get_doc("Clover Transaction", sale).refunded_amount == 13)

		# E) Clover refuses -> Failed -> Retry uses a NEW key
		sale3 = _sale(20, "SMOKEPAY3", minutes_old=180)
		_free()
		doc3 = _return_doc(DRAFT_INVOICE, 20)
		plan = reversals.queue_return_refund(doc3)
		r3 = plan["queued"][0]
		check("old sale (3 h) fully returned -> Refund with fullRefund", frappe.parse_json(frappe.db.get_value("Clover Transaction", r3, "request_json")) == {"fullRefund": True} and plan["allocations"][0]["kind"] == "Refund")
		fake.script["/refunds"] = [(400, {"message": "Interac card not presented"})]
		reversals.run_reversal(r3)
		check("Clover refusal -> Failed with the reason", frappe.db.get_value("Clover Transaction", r3, "status") == "Failed" and "Interac" in frappe.db.get_value("Clover Transaction", r3, "status_message"))
		old_key = frappe.db.get_value("Clover Transaction", r3, "idempotency_key")
		reversals.retry_reversal(r3)
		new_key = frappe.db.get_value("Clover Transaction", r3, "idempotency_key")
		check("retry after a definitive failure uses a NEW key and re-queues", new_key != old_key and frappe.db.get_value("Clover Transaction", r3, "status") == "Created")
		fake.script["/refunds"] = [(200, {"id": "RF3"})]
		reversals.run_reversal(r3)
		check("retry succeeded", frappe.db.get_value("Clover Transaction", r3, "status") == "Refunded" and frappe.get_doc("Clover Transaction", sale3).status == "Refunded")

		# F) cash return (no CLOVER row) and returns with no Clover sale do nothing / explain
		cash = frappe._dict(doctype="POS Invoice", name=DRAFT_INVOICE, is_return=1, return_against=ORIGINAL_INVOICE, pos_profile=PROFILE, payments=[frappe._dict(mode_of_payment="CASH", amount=-5)])
		check("a cash refund on a return queues nothing", reversals.plan_return_refund(cash)["allocations"] == [])
		other = _return_doc(DRAFT_INVOICE, 5)
		other.return_against = "DOES-NOT-EXIST"
		plan = reversals.plan_return_refund(other)
		check("return against an invoice with no Clover payment explains itself", plan["allocations"] == [] and plan["notes"])

		# G) cannot over-refund via the manager buttons
		sale4 = _sale(10, "SMOKEPAY4", minutes_old=180)
		threw = False
		try:
			api.refund_transaction(sale4, 10.01)
		except frappe.ValidationError:
			threw = True
		check("manual refund above the charged amount is refused", threw)
		out = api.refund_transaction(sale4, 4)
		check("manual refund is queued (not run inline)", out["reversal"] and not [c for c in fake.calls if c["url"].endswith("/SMOKEPAY4/refunds")])
		threw = False
		try:
			api.void_transaction(sale4)
		except frappe.ValidationError:
			threw = True
		check("void refused while a refund is in flight on that sale", threw)


def run():
	_refuse_unless_test_site()
	frappe.set_user("Administrator")
	device = None
	try:
		device = test_authorize_and_callback()
		test_refresh(device)
		test_scheduler_hook()
		test_receipt_email(device)
		test_returns(device)
	finally:
		frappe.db.rollback()
		_delete_rows()
		_drop_device()
		settings = frappe.get_single("Clover Settings")
		settings.sandbox_app_secret = ""
		settings.save(ignore_permissions=True)
		frappe.db.commit()
	failed = [n for n, ok in results if not ok]
	print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
	if failed:
		print("FAILED:", failed)
		raise SystemExit(1)


# --------------------------------------------------------------------------------------
# Real HTTP check of the guest endpoint (fake code, real server, real outbound request)
# --------------------------------------------------------------------------------------


def prepare_http_callback_test(state_file="/tmp/clover_smoke_state.txt"):
	"""Create the temp device + a live state, write the state to ``state_file`` (not printed)."""
	_refuse_unless_test_site()
	frappe.set_user("Administrator")
	settings = frappe.get_single("Clover Settings")
	settings.sandbox_app_secret = "NOT-A-REAL-SECRET"
	settings.save(ignore_permissions=True)
	device = _make_device()
	info = api.get_authorize_url(device)
	with open(state_file, "w") as fh:
		fh.write(_state_from_url(info["url"]))
	frappe.db.commit()
	print("prepared; authorize url host:", info["url"].split("/oauth")[0])


def cleanup_http_callback_test():
	_refuse_unless_test_site()
	print("device status after HTTP callback:", frappe.db.get_value("Clover Device", DEVICE, "oauth_status"))
	print("access token stored:", bool(get_decrypted_password("Clover Device", DEVICE, "access_token", raise_exception=False)))
	_drop_device()
	settings = frappe.get_single("Clover Settings")
	settings.sandbox_app_secret = ""
	settings.save(ignore_permissions=True)
	frappe.db.commit()
