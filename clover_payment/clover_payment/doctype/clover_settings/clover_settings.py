"""Clover Settings (single): the Clover app's secrets, kept out of the per-stall devices.

The App Secret is the password of the *Clover app* (one per environment), not of a stall, so
it lives here once. It is a Password field (encrypted at rest) and is only ever read on the
server by ``clover_payment.oauth`` when exchanging an authorization code for tokens.
"""

from frappe.model.document import Document


class CloverSettings(Document):
	pass
