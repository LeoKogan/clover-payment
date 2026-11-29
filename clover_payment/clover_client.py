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
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlencode, urlparse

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


def interpret_payment_response(status_code: int, body: dict | None) -> PaymentResult:
	"""Map a REST Pay Display *sale* response to one of our statuses.

	The mapping is intentionally conservative: anything we cannot positively
	classify becomes ``Unknown`` (never ``Approved``, never silently ``Failed``).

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

	# Customer / cashier cancelled on the device.
	if status_code == 209 or "cancel" in message.lower():
		return PaymentResult(STATUS_CANCELLED, message or "Payment cancelled on the terminal.", **common)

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

	def void(self, payment_id: str, idempotency_key: str, body: dict | None = None) -> ClientResponse:
		"""Void a sale. Clover only allows this ~25 minutes after the sale; later it is processed as a refund.

		Clover's "Make a sale" doc says a void request lists a ``voidReason`` (its sample uses
		``USER_CANCEL``). ``body`` is built once by the caller and stored, so a replay re-sends the
		identical request with the identical key.
		"""
		body = body if body is not None else build_void_body()
		return self._call("POST", f"{PATH_PAYMENTS}/{payment_id}/void", json_body=body, idempotency_key=idempotency_key)

	def refund(
		self, payment_id: str, idempotency_key: str, amount_cents: int | None = None, body: dict | None = None
	) -> ClientResponse:
		"""Refund all (``amount_cents=None``) or part of a payment.

		Canada: an Interac refund needs the card inserted in the device (the device prompts the
		customer for card + PIN), so this call may block until they do. We therefore wait as long
		as for a sale (timeout + 20 s) instead of the 30 s used for quick calls.
		TODO(sandbox): confirm the refund endpoint honours ``X-Clover-Timeout``.
		"""
		if body is None:
			body = build_refund_body(amount_cents)
		return self._call(
			"POST",
			f"{PATH_PAYMENTS}/{payment_id}/refunds",
			json_body=body,
			idempotency_key=idempotency_key,
			clover_timeout=self.timeout_seconds,
			read_timeout=self.timeout_seconds + 20,
		)

	# TODO(sandbox): add get_payment_by_external_id() once the exact path is confirmed. Until then,
	# recovery after a lost connection is done by replaying ``sale`` with the stored body + key.


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def clean_email(value) -> str | None:
	"""Return a trimmed, plausible email address, or ``None`` if blank / not an email.

	Deliberately lenient: Clover is the one that delivers the receipt, we only avoid sending
	obvious junk (names, phone numbers) in the ``receipt_email`` field.
	"""
	value = (value or "").strip()
	if value and len(value) <= 254 and _EMAIL_RE.match(value):
		return value
	return None


def build_sale_body(amount, external_id, tax_amount=None, receipt_email=None) -> dict:
	"""Body for ``POST /connect/v1/payments`` as a closed (final) sale, amounts in cents.

	``final: true`` = closed, non-adjustable sale. Canada does not support auth/pre-auth, and
	``final`` also means no tip adjustment. ``externalPaymentId`` is our record key so Clover
	support (and a recovery lookup) can match the payment to the ERPNext invoice.

	``receipt_email`` (optional): Clover's Canada test #1 / #3 send the receipt to this address
	and the device skips its receipt-selection screen. Omitted when there is no valid address,
	in which case the customer chooses a receipt on the terminal as before.

	TODO(sandbox): confirm ``externalPaymentId`` is accepted in the request body, and the
	maximum length Clover allows (we use a 32-char uuid hex).
	"""
	body = {"amount": to_cents(amount), "final": True, "externalPaymentId": external_id}
	if tax_amount:
		body["taxAmount"] = to_cents(tax_amount)
	email = clean_email(receipt_email)
	if email:
		body["receipt_email"] = email
	return body


def build_void_body(reason: str = "USER_CANCEL") -> dict:
	"""Void request body. Clover's sample reason is ``USER_CANCEL``."""
	return {"voidReason": reason}


def build_refund_body(amount_cents: int | None) -> dict:
	"""``{"fullRefund": true}`` for a full refund, otherwise ``{"amount": <cents>}``."""
	return {"fullRefund": True} if amount_cents is None else {"amount": int(amount_cents)}


# --------------------------------------------------------------------------------------
# OAuth v2 (high-trust "auth code" flow with the app secret) + expiring tokens
# Docs: docs.clover.com/dev/docs/high-trust-app-auth-flow,
#       .../generate-expiring-tokens-using-v2-oauth-flow,
#       .../use-refresh-token-to-generate-new-expiring-token
# --------------------------------------------------------------------------------------

# environment -> (authorize host, token/refresh host). North America (US + Canada).
OAUTH_HOSTS = {
	"Sandbox": ("https://sandbox.dev.clover.com", "https://apisandbox.dev.clover.com"),
	"Production": ("https://www.clover.com", "https://api.clover.com"),
}

# Token states returned by token_state().
TOKEN_FRESH = "fresh"  # access token valid for longer than the margin
TOKEN_STALE = "stale"  # access token expired / about to; refresh token still good -> refresh now
TOKEN_REFRESH_SOON = "refresh_soon"  # access fine but the refresh token itself nears expiry -> rotate
TOKEN_DEAD = "dead"  # refresh token expired: the merchant must reconnect
TOKEN_UNMANAGED = "unmanaged"  # no expiry info (a pasted sandbox merchant token): never refreshed

ACCESS_MARGIN_ON_USE = 5 * 60  # refresh a token that expires within 5 min when we are about to use it
ACCESS_MARGIN_SCHEDULER = 20 * 60  # the 10-minute scheduler refreshes anything expiring within 20 min
REFRESH_ROTATE_MARGIN = 14 * 24 * 3600  # rotate a refresh token that has < 14 days left


def oauth_hosts(environment: str) -> tuple[str, str]:
	"""(authorize_host, token_host) for a device environment."""
	try:
		return OAUTH_HOSTS[environment]
	except KeyError:
		raise CloverError(f"Unknown Clover environment {environment!r}.", request_sent=False) from None


def build_authorize_url(environment: str, client_id: str, redirect_uri: str, state: str) -> str:
	"""URL the merchant is sent to so Clover can ask them to approve the app.

	``state`` is echoed back unchanged on the redirect; we use a random one-time value to bind
	the callback to the device that started the flow (CSRF protection).
	"""
	authorize_host, _ = oauth_hosts(environment)
	query = urlencode(
		{"client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "state": state}
	)
	return f"{authorize_host}/oauth/v2/authorize?{query}"


@dataclass
class OAuthTokens:
	"""An expiring token pair. Expiries are Unix timestamps (seconds), or ``None`` if Clover omitted them."""

	access_token: str
	refresh_token: str | None
	access_expires_at: int | None
	refresh_expires_at: int | None

	def __repr__(self):  # never leak secrets into logs / tracebacks
		return "OAuthTokens(<redacted>)"


def parse_token_response(status_code: int, body: dict | None) -> OAuthTokens:
	"""Turn a /oauth/v2/token or /oauth/v2/refresh response into ``OAuthTokens``.

	Raises ``CloverError`` for anything that is not a clear success. The error message and
	``body`` never contain token values (Clover error bodies carry none).
	"""
	body = body if isinstance(body, dict) else {}
	if status_code == 200 and body.get("access_token"):

		def _ts(key):
			try:
				return int(body[key]) if body.get(key) not in (None, "") else None
			except (TypeError, ValueError):
				return None

		return OAuthTokens(
			access_token=str(body["access_token"]),
			refresh_token=str(body["refresh_token"]) if body.get("refresh_token") else None,
			access_expires_at=_ts("access_token_expiration"),
			refresh_expires_at=_ts("refresh_token_expiration"),
		)
	message = str(body.get("message") or body.get("error_description") or body.get("error") or "")
	raise CloverError(
		message or f"Clover did not issue tokens (HTTP {status_code}).",
		status_code=status_code,
		code=body.get("code") or body.get("error"),
		body={k: v for k, v in body.items() if k in ("message", "code", "error", "error_description", "type")},
		request_sent=True,
	)


def _post_oauth(url: str, payload: dict) -> OAuthTokens:
	try:
		resp = requests.post(
			url,
			json=payload,
			headers={"Accept": "application/json", "User-Agent": USER_AGENT},
			timeout=(10, 30),
		)
	except requests.exceptions.RequestException as exc:
		raise CloverError(
			f"Could not reach Clover ({exc.__class__.__name__}).", request_sent=not _is_pre_send_failure(exc)
		) from exc
	try:
		body = resp.json()
	except ValueError:
		body = {}
	return parse_token_response(resp.status_code, body)


def exchange_code(environment: str, client_id: str, client_secret: str, code: str) -> OAuthTokens:
	"""Swap the one-time authorization ``code`` for an access + refresh token pair (high-trust app)."""
	_, token_host = oauth_hosts(environment)
	return _post_oauth(
		f"{token_host}/oauth/v2/token",
		{"client_id": client_id, "client_secret": client_secret, "code": code},
	)


def refresh_tokens(environment: str, client_id: str, refresh_token: str) -> OAuthTokens:
	"""Swap a refresh token for a NEW pair. The old refresh token is invalid immediately after.

	Clover's refresh tokens are single-use, so the caller must persist the returned pair before
	doing anything else (see ``clover_payment.oauth.refresh_device_tokens``).
	"""
	_, token_host = oauth_hosts(environment)
	return _post_oauth(
		f"{token_host}/oauth/v2/refresh", {"client_id": client_id, "refresh_token": refresh_token}
	)


def token_state(
	access_expires_at, refresh_expires_at, now_ts, access_margin=ACCESS_MARGIN_ON_USE, has_refresh_token=True
) -> str:
	"""Classify a stored token pair (pure function: all times are Unix seconds).

	* no expiry recorded -> ``unmanaged`` (e.g. a sandbox merchant token pasted by hand)
	* refresh token expired (or missing while the access token is stale) -> ``dead``
	* access token expiring within ``access_margin`` -> ``stale``
	* refresh token expiring within 14 days -> ``refresh_soon``
	* otherwise ``fresh``
	"""
	if access_expires_at is None and refresh_expires_at is None:
		return TOKEN_UNMANAGED
	access_stale = access_expires_at is not None and access_expires_at - now_ts <= access_margin
	if refresh_expires_at is not None and refresh_expires_at <= now_ts:
		return TOKEN_DEAD
	if access_stale:
		return TOKEN_STALE if has_refresh_token else TOKEN_DEAD
	if has_refresh_token and refresh_expires_at is not None and refresh_expires_at - now_ts <= REFRESH_ROTATE_MARGIN:
		return TOKEN_REFRESH_SOON
	return TOKEN_FRESH


# --------------------------------------------------------------------------------------
# Refund / void planning (pure functions, unit-tested without a site)
# --------------------------------------------------------------------------------------

# Clover: a sale can only be voided within 25 minutes. Stay inside it with a safety margin so a
# slow worker never sends a void that Clover will reject.
VOID_WINDOW_SECONDS = 20 * 60


def choose_reversal(sale_cents: int, already_refunded_cents: int, requested_cents: int, age_seconds) -> str:
	"""``"void"`` or ``"refund"`` for returning ``requested_cents`` of one approved sale.

	A void cancels the whole payment before settlement, so it is only right when the return
	covers the ENTIRE sale, nothing was refunded before, and the sale is younger than the void
	window. Everything else (partial return, older sale) is a refund.
	"""
	if (
		already_refunded_cents == 0
		and requested_cents == sale_cents
		and age_seconds is not None
		and 0 <= age_seconds <= VOID_WINDOW_SECONDS
	):
		return "void"
	return "refund"


def allocate_refund(sales: list[tuple[str, int]], requested_cents: int) -> tuple[list[tuple[str, int]], int]:
	"""Spread ``requested_cents`` over approved sales, oldest first.

	``sales`` = ``[(name, refundable_cents), ...]`` (refundable = amount - refunded - in flight).
	Returns ``(allocations, shortfall_cents)`` where shortfall is what no sale could absorb
	(it must be refunded by hand).
	"""
	left = int(requested_cents)
	allocations = []
	for name, refundable in sales:
		if left <= 0:
			break
		take = min(left, max(int(refundable), 0))
		if take > 0:
			allocations.append((name, take))
			left -= take
	return allocations, max(left, 0)


def dumps(obj) -> str:
	"""Pretty JSON for audit fields."""
	return json.dumps(obj, indent=2, sort_keys=True, default=str)
