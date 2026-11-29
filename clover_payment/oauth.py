"""Clover OAuth v2 for the Frappe site: connect a device to a merchant, keep its tokens fresh.

Business picture
----------------
Clover's REST Pay Display will only talk to a POS that holds an **OAuth token issued to our
Clover app for that merchant**. (A private merchant API token is rejected with HTTP 401.)

1. A manager presses **Connect to Clover** on a Clover Device. We send them to Clover with a
   random one-time ``state`` (stored only as a SHA-256 hash on the device).
2. The merchant signs in at Clover and approves the app. Clover redirects the browser to
   ``/api/method/clover_payment.api.oauth_callback?code=...&merchant_id=...&state=...``.
3. The callback (guest-accessible, because Clover's redirect is not a logged-in API call)
   proves the request is ours via ``state`` + ``merchant_id``, swaps the ``code`` for an
   access + refresh token pair using the **App Secret** (Clover Settings), and stores the pair
   encrypted on the device.
4. Tokens expire. Before each Clover call, and every 10 minutes from the scheduler, we renew
   any pair that is close to expiring. **Refresh tokens are single-use**: the moment Clover
   hands out a new pair the old one is dead, so the new pair is saved and committed before
   anything else, under a row lock so two workers can never both spend the same refresh token.

Security rules kept here
------------------------
* Tokens and the app secret are only ever in Password fields (encrypted) and never logged,
  returned to the browser, or put in error messages.
* ``state`` is single-use and expires after 10 minutes; ``merchant_id`` must match the device.
"""

import hashlib
import hmac
import secrets
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, get_system_timezone, get_url, now_datetime
from frappe.utils.password import get_decrypted_password, set_encrypted_password

from clover_payment import clover_client as cc
from clover_payment.clover_client import CloverError

CALLBACK_PATH = "/api/method/clover_payment.api.oauth_callback"
STATE_TTL_MINUTES = 10

# Definitive "Clover said no" answers to a refresh: the refresh token is spent / revoked / expired.
_REFRESH_REJECTED = (400, 401, 403, 404, 409, 422)


# --------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------


def hash_state(state: str) -> str:
	return hashlib.sha256((state or "").encode()).hexdigest()


def epoch_to_site_datetime(ts):
	"""Unix seconds -> naive datetime in the site's timezone (how Frappe stores Datetime)."""
	if ts in (None, ""):
		return None
	return datetime.fromtimestamp(int(ts), ZoneInfo(get_system_timezone())).replace(tzinfo=None)


def site_datetime_to_epoch(value):
	"""Naive site-timezone Datetime -> Unix seconds (``None`` if empty)."""
	if not value:
		return None
	return int(get_datetime(value).replace(tzinfo=ZoneInfo(get_system_timezone())).timestamp())


def get_redirect_uri() -> str:
	"""The URL Clover redirects to after approval. Must be under the Site URL registered in the Clover app."""
	override = (frappe.db.get_single_value("Clover Settings", "redirect_uri_override") or "").strip()
	return override or (get_url().rstrip("/") + CALLBACK_PATH)


def get_app_secret(environment: str):
	"""The app secret for an environment, or ``None``. Server-side only."""
	field = "production_app_secret" if environment == "Production" else "sandbox_app_secret"
	return get_decrypted_password("Clover Settings", "Clover Settings", field, raise_exception=False)


def _set_status(device_name, message, commit=True):
	frappe.db.set_value("Clover Device", device_name, "oauth_status", message[:400], update_modified=False)
	if commit:
		frappe.db.commit()


def store_tokens(device_name: str, tokens: cc.OAuthTokens):
	"""Persist a token pair on the device (encrypted) and COMMIT immediately.

	Password fields are written with ``set_encrypted_password`` (not ``db_set``, which would store
	plaintext). ``update_modified=False`` so an open Device form does not get a timestamp clash.
	"""
	set_encrypted_password("Clover Device", device_name, tokens.access_token, "access_token")
	values = {
		# The visible column only ever holds asterisks, like Frappe does for any Password field.
		"access_token": "*" * 10,
		"access_token_expires_on": epoch_to_site_datetime(tokens.access_expires_at),
		"refresh_token_expires_on": epoch_to_site_datetime(tokens.refresh_expires_at),
		"oauth_status": _("Connected. Tokens renew automatically."),
	}
	if tokens.refresh_token:
		set_encrypted_password("Clover Device", device_name, tokens.refresh_token, "refresh_token")
		values["refresh_token"] = "*" * 10
	frappe.db.set_value("Clover Device", device_name, values, update_modified=False)
	frappe.db.commit()


# --------------------------------------------------------------------------------------
# Step 1: build the authorize URL
# --------------------------------------------------------------------------------------


def start_authorization(device_name: str) -> dict:
	"""Create a one-time ``state`` for the device and return the Clover authorize URL.

	Returns ``{"url", "redirect_uri", "environment"}``. Raises (user-readable) if the device is
	not ready: App ID missing or the matching App Secret not saved yet.
	"""
	device = frappe.get_doc("Clover Device", device_name)
	if not device.app_id:
		frappe.throw(_("Fill in the Clover App ID on this device first, then save."))
	if not get_app_secret(device.environment):
		frappe.throw(
			_("Save the {0} App Secret in Clover Settings first.").format(device.environment)
		)

	state = secrets.token_urlsafe(32)
	frappe.db.set_value(
		"Clover Device",
		device.name,
		{
			"oauth_state_hash": hash_state(state),
			"oauth_state_expires": add_to_date(now_datetime(), minutes=STATE_TTL_MINUTES),
			"oauth_status": _("Waiting for the merchant to approve the app at Clover..."),
		},
		update_modified=False,
	)
	frappe.db.commit()
	redirect_uri = get_redirect_uri()
	return {
		"url": cc.build_authorize_url(device.environment, device.app_id, redirect_uri, state),
		"redirect_uri": redirect_uri,
		"environment": device.environment,
	}


# --------------------------------------------------------------------------------------
# Step 2: the callback (guest-accessible)
# --------------------------------------------------------------------------------------


def _fail_page(message, device_name=None, status_code=400):
	"""Show a plain error page; remember the reason on the device if we know which one it was."""
	if device_name:
		_set_status(device_name, _("Connect failed: {0}").format(message))
	frappe.respond_as_web_page(
		_("Clover connection failed"), message, http_status_code=status_code, indicator_color="red"
	)


def handle_callback(code=None, state=None, merchant_id=None, client_id=None, error=None):
	"""Complete 'Connect to Clover'. Always ends the request with a redirect or an error page.

	Checks, in this order (cheapest and most security-relevant first):
	  1. a ``state`` we issued, not yet used, not expired (CSRF + replay protection)
	  2. the state is consumed immediately, whatever happens next (single use)
	  3. ``merchant_id`` equals the device's Merchant ID (or fills it in when the device had none)
	  4. ``client_id`` (if Clover sent it) equals the device's App ID
	  5. an App Secret is configured for the device's environment
	then exchanges the code. Nothing here logs the code, the secret or any token.
	"""
	if not state:
		return _fail_page(_("This link is missing its security code. Start again with Connect to Clover."))

	device_name = frappe.db.get_value("Clover Device", {"oauth_state_hash": hash_state(state)}, "name")
	if not device_name:
		return _fail_page(_("This connection request is unknown or was already used. Start again with Connect to Clover."))

	device = frappe.db.get_value(
		"Clover Device",
		device_name,
		["oauth_state_hash", "oauth_state_expires", "environment", "app_id", "merchant_id"],
		as_dict=True,
	)
	# Constant-time compare even though we looked the row up by hash (defence in depth).
	if not hmac.compare_digest(device.oauth_state_hash or "", hash_state(state)):
		return _fail_page(_("Security check failed. Start again with Connect to Clover."))

	# Single use: burn the state now, so a failure below cannot be retried by replaying the URL.
	frappe.db.set_value(
		"Clover Device",
		device_name,
		{"oauth_state_hash": None, "oauth_state_expires": None},
		update_modified=False,
	)
	frappe.db.commit()

	if not device.oauth_state_expires or get_datetime(device.oauth_state_expires) < now_datetime():
		return _fail_page(_("The connection request expired. Start again with Connect to Clover."), device_name)
	if error or not code:
		return _fail_page(_("Clover did not approve the connection ({0}).").format(error or _("no code")), device_name)
	if not merchant_id:
		return _fail_page(_("Clover did not say which merchant approved the app."), device_name)
	if device.merchant_id and not hmac.compare_digest(str(device.merchant_id), str(merchant_id)):
		return _fail_page(
			_("You approved a different Clover merchant than this device's Merchant ID. Sign in as the right merchant and try again."),
			device_name,
		)
	if client_id and device.app_id and str(client_id) != str(device.app_id):
		return _fail_page(_("The approval was for a different Clover app."), device_name)

	secret = get_app_secret(device.environment)
	if not secret:
		return _fail_page(_("The {0} App Secret is not saved in Clover Settings.").format(device.environment), device_name)

	try:
		tokens = cc.exchange_code(device.environment, device.app_id, secret, code)
	except CloverError as exc:
		# exc.message comes from Clover's error body (never contains the code, secret or a token).
		reason = exc.message or _("Clover could not be reached.")
		return _fail_page(_("Clover refused the code: {0}").format(reason), device_name, status_code=502)

	store_tokens(device_name, tokens)
	updates = {"oauth_connected_on": now_datetime()}
	if not device.merchant_id:
		updates["merchant_id"] = merchant_id
	frappe.db.set_value("Clover Device", device_name, updates, update_modified=False)
	frappe.db.commit()

	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = f"/desk/clover-device/{quote(device_name)}?clover_oauth=ok"


# --------------------------------------------------------------------------------------
# Step 3: keep tokens fresh
# --------------------------------------------------------------------------------------


def _token_state_for(device_name, access_margin):
	row = frappe.db.get_value(
		"Clover Device",
		device_name,
		["access_token_expires_on", "refresh_token_expires_on"],
		as_dict=True,
	)
	has_refresh = bool(get_decrypted_password("Clover Device", device_name, "refresh_token", raise_exception=False))
	return cc.token_state(
		site_datetime_to_epoch(row.access_token_expires_on),
		site_datetime_to_epoch(row.refresh_token_expires_on),
		int(now_datetime().replace(tzinfo=ZoneInfo(get_system_timezone())).timestamp()),
		access_margin=access_margin,
		has_refresh_token=has_refresh,
	)


def refresh_device_tokens(device_name: str, access_margin=cc.ACCESS_MARGIN_ON_USE, force=False) -> bool:
	"""Renew the device's token pair if needed. Returns True if a refresh happened.

	Concurrency: refresh tokens are single-use, so we lock the device row, then RE-CHECK whether
	someone else already refreshed while we waited. The new pair is committed before the lock is
	released. If Clover definitively rejects the refresh token the device is flagged
	"reconnect required" (tokens are kept so nothing else is lost) and ``CloverError`` is raised.
	"""
	frappe.db.get_value("Clover Device", device_name, "name", for_update=True)  # row lock

	state = _token_state_for(device_name, access_margin)
	if not force and state in (cc.TOKEN_FRESH, cc.TOKEN_UNMANAGED):
		frappe.db.commit()  # release the lock
		return False
	if state == cc.TOKEN_DEAD:
		_set_status(device_name, _("Reconnect required: the refresh token expired. Press Connect to Clover."))
		raise CloverError("Clover refresh token expired; reconnect the device.", request_sent=False)

	refresh_token = get_decrypted_password("Clover Device", device_name, "refresh_token", raise_exception=False)
	app_id, environment = frappe.db.get_value("Clover Device", device_name, ["app_id", "environment"])
	if not refresh_token or not app_id:
		frappe.db.commit()
		return False  # nothing we can renew (pasted token / no app id)

	try:
		tokens = cc.refresh_tokens(environment, app_id, refresh_token)
	except CloverError as exc:
		if exc.status_code in _REFRESH_REJECTED:
			_set_status(device_name, _("Reconnect required: Clover rejected the refresh token ({0}).").format(exc.status_code))
		else:
			_set_status(device_name, _("Token refresh failed ({0}); will retry.").format(exc.message[:150]))
		raise

	# Persist + commit BEFORE anything else: the old refresh token is already dead at Clover.
	store_tokens(device_name, tokens)
	return True


def ensure_fresh_token(device_name: str):
	"""Call before using a device's token. Renews it if near expiry; never raises while the token still works.

	If renewal fails but the current access token has not expired yet we carry on with it (the
	scheduler will retry). If it HAS expired, the error is raised so the caller reports it.
	"""
	try:
		refresh_device_tokens(device_name)
	except CloverError as exc:
		expires = frappe.db.get_value("Clover Device", device_name, "access_token_expires_on")
		if expires and get_datetime(expires) > now_datetime():
			frappe.log_error(title="Clover token refresh failed (using current token)", message=exc.message)
			return
		raise CloverError(
			_("Clover access expired and could not be renewed: {0} Reconnect the device (Connect to Clover).").format(exc.message),
			status_code=exc.status_code,
			request_sent=False,
		) from exc


def refresh_expiring_tokens():
	"""Scheduler (every 10 minutes): renew every OAuth-managed device that is close to expiry."""
	devices = frappe.get_all("Clover Device", filters={"access_token_expires_on": ("is", "set")}, pluck="name")
	for name in devices:
		try:
			refresh_device_tokens(name, access_margin=cc.ACCESS_MARGIN_SCHEDULER)
		except Exception:
			# Status is already recorded on the device; keep going with the other devices.
			frappe.db.rollback()
			frappe.log_error(title=f"Clover scheduled token refresh failed: {name}")


def client_for(device) -> cc.CloverClient:
	"""A ``CloverClient`` for a device whose OAuth token has been renewed if it was close to expiry.

	Every code path that is about to call Clover builds its client through here, so an expiring
	token is renewed "on use" without the caller having to think about it.
	"""
	ensure_fresh_token(device.name)
	return cc.CloverClient.from_device(device)
