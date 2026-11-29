"""Thin, server-side client for the Clover **REST Pay Display API** (cloud connection).

Why this exists
---------------
ERPNext's standard POS has no card-terminal step. This module is the only place
that talks HTTP to Clover. Everything else (doctypes, POS button, submit guard)
calls it through ``clover_payment.api``.

Design rules (see /workspace/clover_app/plan.md in the planning notes)
----------------------------------------------------------------------
* Cloud connection only: Frappe server -> Clover cloud -> paired terminal that
  runs the *Cloud Pay Display* app. Tokens never reach the browser.
* Canada: SALE only (``final: true``). No auth / pre-auth / tip adjust, no
  offline payments, no manual closeout.
* Every money-moving call carries an ``Idempotency-Key`` that the caller has
  already persisted. After a timeout, the *same* request with the *same* key is
  replayed to learn the real outcome. Never retry with a new key until the
  first attempt is known to be dead.
* No card data is handled or stored here. Clover's terminal handles the card.

This module deliberately does not import ``frappe`` so it can be unit-tested
without a site (see ``clover_payment/tests/test_clover_client.py``).

Endpoint paths and response field names below come from Clover's public REST Pay
Display docs. Anything that only a real sandbox/production call can confirm is
marked ``TODO(sandbox)``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlparse

import requests

USER_AGENT = "clover_payment/0.1 (Crafted Goods; ERPNext POS)"

# Environment + region -> base URL.  Source: docs.clover.com "Clover developer
# environments". Sandbox is shared; production North America (incl. Canada) is
# api.clover.com.
DEFAULT_BASE_URLS = {
	("Sandbox", "Canada"): "https://apisandbox.dev.clover.com",
	("Production", "Canada"): "https://api.clover.com",
}

# Endpoint paths (REST Pay Display, cloud connection).
PATH_PING = "/connect/v1/device/ping"
PATH_CANCEL = "/connect/v1/device/cancel"
PATH_PAYMENTS = "/connect/v1/payments"
# GET /connect/v1/payments/{paymentId}; POST .../{paymentId}/void; POST .../{paymentId}/refunds

# Transaction status values stored on "Clover Transaction".
STATUS_CREATED = "Created"
STATUS_WAITING = "Waiting on Terminal"
STATUS_APPROVED = "Approved"
STATUS_DECLINED = "Declined"
STATUS_CANCELLED = "Cancelled"
STATUS_FAILED = "Failed"  # Rejected / never reached the card flow: NOT charged.
STATUS_UNKNOWN = "Unknown"  # Request was sent, outcome not known: MAY be charged.
STATUS_VOIDED = "Voided"
STATUS_PARTIALLY_REFUNDED = "Partially Refunded"
STATUS_REFUNDED = "Refunded"


def default_base_url(environment: str, region: str = "Canada") -> str | None:
	"""Return Clover's standard base URL for an environment/region pair."""
	return DEFAULT_BASE_URLS.get((environment, region))


def to_cents(amount) -> int:
	"""Convert a currency amount (e.g. 31.5) to integer cents (3150) without float drift."""
	return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class CloverError(Exception):
	"""Raised when a Clover call fails.

	``request_sent`` matters for money: ``False`` means the request provably never
	reached Clover (safe to treat as "not charged"); ``True`` means it may have.
	"""

	def __init__(self, message, *, status_code=None, code=None, body=None, request_sent=True):
		super().__init__(message)
		self.message = message
		self.status_code = status_code
		self.code = code
		self.body = body
		self.request_sent = request_sent


@dataclass
class ClientResponse:
	status_code: int
	body: dict
	text: str = ""


@dataclass
class PaymentResult:
	"""Normalised outcome of a sale / void / refund response."""

	status: str
	message: str = ""
	payment_id: str | None = None
	auth_code: str | None = None
	card_brand: str | None = None
	card_last4: str | None = None
	extra: dict = field(default_factory=dict)


def _find_first(obj, keys):
	"""Depth-first search of nested dict/list for the first non-empty value of any key in ``keys``."""
	if isinstance(obj, dict):
		for k in keys:
			if obj.get(k) not in (None, ""):
				return obj[k]
		for v in obj.values():
			found = _find_first(v, keys)
			if found not in (None, ""):
				return found
	elif isinstance(obj, list):
		for v in obj:
			found = _find_first(v, keys)
			if found not in (None, ""):
				return found
	return None


def interpret_payment_response(status_code: int, body: dict | None, replay: bool = False) -> PaymentResult:
	"""Map a REST Pay Display *sale* response to one of our statuses.

	The mapping is intentionally conservative: anything we cannot positively
	classify becomes ``Unknown`` (never ``Approved``, never silently ``Failed``).

	``replay=True`` means this answers a re-send of an earlier request with the same idempotency
	key. The first attempt may already have charged the card, so a rejection of the *replay*
	(e.g. HTTP 409 "request with this key is in progress", or a token revoked since) says nothing
	about the original and must stay ``Unknown``, never ``Failed``.

	TODO(sandbox): confirm the exact success/decline shape on a real device. The
	documented success body looks like ``{"id", "amount", "paid": true,
	"outcome": {"type": "authorized"}, "source": {"brand", "last4"}}`` and a device
	cancel returns HTTP 209 or ``{"code": "processing_error", "message": "The
	payment request was canceled"}``. The auth-code field name is unconfirmed, so
	we search for several likely names.
	"""
	body = body if isinstance(body, dict) else {}
	message = str(body.get("message") or "")
	code = str(body.get("code") or "")
	outcome = body.get("outcome") if isinstance(body.get("outcome"), dict) else {}
	source = body.get("source") if isinstance(body.get("source"), dict) else {}

	payment_id = body.get("id") or body.get("paymentId")
	auth_code = _find_first(body, ("authCode", "auth_code", "authorizationCode", "authorization_code"))
	card_brand = source.get("brand") or _find_first(body, ("cardType", "card_brand"))
	last4 = source.get("last4") or _find_first(body, ("last4", "last4Digits"))
	common = dict(
		payment_id=payment_id,
		auth_code=str(auth_code) if auth_code else None,
		card_brand=str(card_brand) if card_brand else None,
		card_last4=str(last4) if last4 else None,
	)

	# Customer / cashier cancelled on the device. A "cancel" message is only trusted on a definite
	# (non-5xx, non-429) answer that does not say the payment was made; a 5xx stays Unknown below.
	if status_code == 209:
		return PaymentResult(STATUS_CANCELLED, message or "Payment cancelled on the terminal.", **common)
	if (
		"cancel" in message.lower()
		and status_code < 500
		and status_code != 429
		and body.get("paid") is not True
		and not (replay and status_code == 409)  # 409 on replay = key still in use, not a cancel
	):
		return PaymentResult(STATUS_CANCELLED, message, **common)

	if status_code in (200, 201):
		outcome_type = str(outcome.get("type") or "").lower()
		result_field = str(body.get("result") or "").upper()
		if body.get("paid") is True or outcome_type == "authorized" or result_field in ("SUCCESS", "APPROVED"):
			return PaymentResult(STATUS_APPROVED, "Approved", **common)
		if body.get("paid") is False or outcome_type in ("issuer_declined", "declined", "blocked"):
			reason = outcome.get("network_status") or outcome.get("seller_message") or message
			return PaymentResult(STATUS_DECLINED, f"Card declined{': ' + str(reason) if reason else ''}", **common)
		# 200 but we cannot tell: do not guess.
		return PaymentResult(STATUS_UNKNOWN, "Clover answered but the result was not recognised.", **common)

	if status_code == 402:
		return PaymentResult(STATUS_DECLINED, message or "Card declined.", **common)

	if replay and 400 <= status_code < 500:
		return PaymentResult(
			STATUS_UNKNOWN,
			message or f"Clover rejected the status check (HTTP {status_code}); the original payment is still not known.",
			**common,
		)

	if status_code in (400, 401, 403, 404, 409, 422):
		# Clover rejected the request itself (bad token, bad device id, duplicate
		# key, validation). The card flow never completed, so nothing was charged.
		return PaymentResult(STATUS_FAILED, message or f"Clover rejected the request (HTTP {status_code}).", **common)

	# 5xx, 429, anything else: the request may have been processed.
	return PaymentResult(
		STATUS_UNKNOWN, message or f"Clover returned HTTP {status_code}; the result is not known.", **common
	)


def _is_pre_send_failure(exc: Exception) -> bool:
	"""True if ``exc`` means the request never left this server (DNS/connect failure)."""
	if isinstance(exc, requests.exceptions.ConnectTimeout):
		return True
	if isinstance(exc, requests.exceptions.ConnectionError):
		text = str(exc)
		return any(
			marker in text
			for marker in ("NewConnectionError", "NameResolutionError", "Name or service not known", "Failed to establish")
		)
	return False


class CloverClient:
	"""One instance per Clover Device (terminal)."""

	def __init__(self, *, base_url, access_token, device_serial, pos_id, timeout_seconds=120):
		self.base_url = self._validate_base_url(base_url)
		self.access_token = access_token
		self.device_serial = device_serial
		self.pos_id = pos_id  # X-POS-Id; Clover docs say this is the Remote App ID (RAID).
		self.timeout_seconds = int(timeout_seconds or 120)

	@classmethod
	def from_device(cls, device) -> CloverClient:
		"""Build a client from a "Clover Device" document (reads the Password field)."""
		return cls(
			base_url=device.base_url,
			access_token=device.get_password("access_token", raise_exception=False),
			device_serial=device.device_serial,
			pos_id=device.raid,
			timeout_seconds=device.timeout_seconds,
		)

	@staticmethod
	def _validate_base_url(base_url):
		"""Card traffic must be HTTPS (PCI). Plain HTTP is allowed only for localhost mocks in tests."""
		if not base_url:
			raise CloverError("No Clover base URL is set on the device.", request_sent=False)
		parsed = urlparse(base_url)
		if parsed.scheme == "https":
			return base_url.rstrip("/")
		if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"):
			return base_url.rstrip("/")
		raise CloverError("The Clover base URL must start with https://", request_sent=False)

	# -- transport -----------------------------------------------------------------

	def _headers(self, idempotency_key=None, clover_timeout=None):
		headers = {
			"Accept": "application/json",
			"Content-Type": "application/json",
			"Authorization": f"Bearer {self.access_token}",
			"X-Clover-Device-Id": self.device_serial,
			"X-POS-Id": self.pos_id,
			"User-Agent": USER_AGENT,
		}
		if idempotency_key:
			headers["Idempotency-Key"] = idempotency_key
		if clover_timeout is not None:
			headers["X-Clover-Timeout"] = str(int(clover_timeout))
		return headers

	def _call(self, method, path, *, json_body=None, idempotency_key=None, clover_timeout=None, read_timeout=30):
		url = f"{self.base_url}{path}"
		try:
			resp = requests.request(
				method,
				url,
				headers=self._headers(idempotency_key, clover_timeout),
				json=json_body,
				# (connect, read). Read timeout must outlast the customer's time on the device.
				timeout=(10, read_timeout),
			)
		except requests.exceptions.RequestException as exc:
			sent = not _is_pre_send_failure(exc)
			raise CloverError(
				f"Could not complete the request to Clover ({exc.__class__.__name__}).", request_sent=sent
			) from exc

		try:
			body = resp.json()
			if not isinstance(body, dict):
				body = {"value": body}
		except ValueError:
			body = {"raw": (resp.text or "")[:2000]}
		return ClientResponse(resp.status_code, body, resp.text or "")

	# -- device ----------------------------------------------------------------------

	def ping(self) -> dict:
		"""Verify the cloud connection to this device. Raises ``CloverError`` if unreachable.

		Confirmed 2026-11-28 on production (api.clover.com): a private merchant API token is
		rejected on this endpoint with HTTP 401 {"message": "Unauthorized", "type": "UNAUTHORIZED"},
		with or without X-POS-Id. The same token works on GET /v3/merchants/.... Production
		requires an OAuth token from a Clover developer app (and that app's RAID in X-POS-Id).
		TODO(sandbox): confirm whether a sandbox *merchant test* token is accepted on ping/sale.
		"""
		resp = self._call("GET", PATH_PING, read_timeout=20)
		if resp.status_code == 200 and resp.body.get("connected") is not False:
			return resp.body
		raise CloverError(
			resp.body.get("message") or f"Clover answered HTTP {resp.status_code}.",
			status_code=resp.status_code,
			code=resp.body.get("code"),
			body=resp.body,
			request_sent=True,
		)

	def cancel(self) -> ClientResponse:
		"""Cancel whatever is in flight on the device (``POST /connect/v1/device/cancel``)."""
		return self._call("POST", PATH_CANCEL, read_timeout=20)

	# -- payments --------------------------------------------------------------------

	def sale(self, request_body: dict, idempotency_key: str) -> ClientResponse:
		"""Start a sale. **This call blocks** until the customer finishes or Clover times out.

		``request_body`` is built once by the caller (see ``build_sale_body``) and stored, so a
		replay after a dropped connection sends byte-for-byte the same request and key.
		"""
		return self._call(
			"POST",
			PATH_PAYMENTS,
			json_body=request_body,
			idempotency_key=idempotency_key,
			clover_timeout=self.timeout_seconds,
			read_timeout=self.timeout_seconds + 20,
		)

	def get_payment(self, payment_id: str) -> ClientResponse:
		return self._call("GET", f"{PATH_PAYMENTS}/{payment_id}")

	def void(self, payment_id: str, idempotency_key: str) -> ClientResponse:
		"""Void a sale. Clover only allows this ~25 minutes after the sale; later it is processed as a refund."""
		return self._call("POST", f"{PATH_PAYMENTS}/{payment_id}/void", json_body={}, idempotency_key=idempotency_key)

	def refund(self, payment_id: str, idempotency_key: str, amount_cents: int | None = None) -> ClientResponse:
		"""Refund all (``amount_cents=None``) or part of a payment.

		Canada: an Interac refund needs the card inserted in the device, so the cashier must
		be at the terminal with the customer.
		"""
		body = {"fullRefund": True} if amount_cents is None else {"amount": int(amount_cents)}
		return self._call("POST", f"{PATH_PAYMENTS}/{payment_id}/refunds", json_body=body, idempotency_key=idempotency_key)

	# TODO(sandbox): add get_payment_by_external_id() once the exact path is confirmed. Until then,
	# recovery after a lost connection is done by replaying ``sale`` with the stored body + key.


def build_sale_body(amount, external_id, tax_amount=None) -> dict:
	"""Body for ``POST /connect/v1/payments`` as a closed (final) sale, amounts in cents.

	``final: true`` = closed, non-adjustable sale. Canada does not support auth/pre-auth, and
	``final`` also means no tip adjustment. ``externalPaymentId`` is our record key so Clover
	support (and a recovery lookup) can match the payment to the ERPNext invoice.

	TODO(sandbox): confirm ``externalPaymentId`` is accepted in the request body, and the
	maximum length Clover allows (we use a 32-char uuid hex).
	"""
	body = {"amount": to_cents(amount), "final": True, "externalPaymentId": external_id}
	if tax_amount:
		body["taxAmount"] = to_cents(tax_amount)
	return body


def dumps(obj) -> str:
	"""Pretty JSON for audit fields."""
	return json.dumps(obj, indent=2, sort_keys=True, default=str)
