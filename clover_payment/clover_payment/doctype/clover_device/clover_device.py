"""Clover Device: one Clover card terminal per POS Profile (one per market stall).

Holds the *configuration* only. Talking to Clover happens in ``clover_payment.api`` /
``clover_payment.clover_client``. The Test Connection button on the form calls
``clover_payment.api.test_connection``.
"""

import frappe
from frappe import _
from frappe.model.document import Document

from clover_payment.clover_client import DEFAULT_BASE_URLS, default_base_url

MIN_TIMEOUT = 30
MAX_TIMEOUT = 300  # Clover's X-Clover-Timeout accepts 0-300; 0 would mean "no timeout", which we never want.


class CloverDevice(Document):
	def validate(self):
		self._clean_ids()
		self._set_default_base_url()
		self._check_timeout()
		self._check_base_url()
		self._warn_if_mode_not_on_profile()
		if self.enabled:
			self._check_ready_to_enable()

	# -- helpers ---------------------------------------------------------------------

	def _clean_ids(self):
		"""Trim stray spaces/newlines from ids pasted out of the Clover dashboard."""
		for fieldname in ("merchant_id", "device_serial", "raid", "app_id", "base_url", "device_name"):
			value = self.get(fieldname)
			if isinstance(value, str):
				self.set(fieldname, value.strip())

	def _set_default_base_url(self):
		"""Keep Base URL in step with Environment + Region unless someone typed a custom one."""
		default = default_base_url(self.environment, self.region)
		if default and (not self.base_url or self.base_url in DEFAULT_BASE_URLS.values()):
			self.base_url = default

	def _check_base_url(self):
		if self.base_url and not (
			self.base_url.startswith("https://")
			or self.base_url.startswith("http://localhost")
			or self.base_url.startswith("http://127.0.0.1")
		):
			frappe.throw(_("Base URL must start with https://"))

	def _check_timeout(self):
		if not (MIN_TIMEOUT <= (self.timeout_seconds or 0) <= MAX_TIMEOUT):
			frappe.throw(
				_("Terminal Timeout must be between {0} and {1} seconds.").format(MIN_TIMEOUT, MAX_TIMEOUT)
			)

	def _warn_if_mode_not_on_profile(self):
		"""The POS only offers a payment mode that is listed on the POS Profile."""
		if not (self.pos_profile and self.mode_of_payment):
			return
		modes = frappe.get_all(
			"POS Payment Method", filters={"parent": self.pos_profile}, pluck="mode_of_payment"
		)
		if self.mode_of_payment not in modes:
			frappe.msgprint(
				_("POS Profile {0} does not list the payment mode {1} yet. Add it under Payments in the POS Profile, or cashiers will not see it.").format(
					frappe.bold(self.pos_profile), frappe.bold(self.mode_of_payment)
				),
				indicator="orange",
				alert=True,
			)

	def _check_ready_to_enable(self):
		"""Refuse to enable a device that cannot possibly work, with a clear list of what is missing."""
		token = self.access_token
		# Password fields arrive as "*****" when unchanged; read the stored value in that case.
		if not token or set(token) == {"*"}:
			token = self.get_password("access_token", raise_exception=False)
		missing = [
			label
			for label, value in (
				(_("Merchant ID"), self.merchant_id),
				(_("Device Serial"), self.device_serial),
				(_("Remote App ID (RAID)"), self.raid),
				(_("Access Token"), token),
			)
			if not value
		]
		if missing:
			frappe.throw(
				_("Cannot enable this Clover device yet. Please fill in: {0}.").format(", ".join(missing)),
				title=_("Clover device not ready"),
			)
