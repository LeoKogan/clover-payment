"""Unit tests for the Clover client helpers. No site, no network:

    cd /workspace/development/frappe-bench
    env/bin/python -m unittest clover_payment.tests.test_clover_client -v
"""

import unittest

from clover_payment import clover_client as cc


class TestAmounts(unittest.TestCase):
	def test_to_cents_no_float_drift(self):
		self.assertEqual(cc.to_cents(31.5), 3150)
		self.assertEqual(cc.to_cents(0.1 + 0.2), 30)
		self.assertEqual(cc.to_cents("19.99"), 1999)

	def test_sale_body(self):
		body = cc.build_sale_body(31.5, "abc123")
		self.assertEqual(body, {"amount": 3150, "final": True, "externalPaymentId": "abc123"})
		self.assertEqual(cc.build_sale_body(31.5, "x", tax_amount=1.5)["taxAmount"], 150)


class TestBaseUrl(unittest.TestCase):
	def test_defaults(self):
		self.assertEqual(cc.default_base_url("Sandbox"), "https://apisandbox.dev.clover.com")
		self.assertEqual(cc.default_base_url("Production"), "https://api.clover.com")

	def test_https_enforced(self):
		with self.assertRaises(cc.CloverError):
			cc.CloverClient(base_url="http://api.clover.com", access_token="t", device_serial="s", pos_id="p")
		# localhost http is allowed for mocks
		cc.CloverClient(base_url="http://127.0.0.1:9999", access_token="t", device_serial="s", pos_id="p")


class TestInterpret(unittest.TestCase):
	def test_approved(self):
		r = cc.interpret_payment_response(
			200,
			{"id": "PAY1", "paid": True, "outcome": {"type": "authorized"}, "source": {"brand": "VISA", "last4": "0010"}, "metadata": {"authCode": "OK123"}},
		)
		self.assertEqual((r.status, r.payment_id, r.card_brand, r.card_last4, r.auth_code), ("Approved", "PAY1", "VISA", "0010", "OK123"))

	def test_declined(self):
		self.assertEqual(cc.interpret_payment_response(200, {"paid": False}).status, "Declined")
		self.assertEqual(cc.interpret_payment_response(402, {"message": "no"}).status, "Declined")

	def test_cancelled(self):
		self.assertEqual(cc.interpret_payment_response(209, {}).status, "Cancelled")
		r = cc.interpret_payment_response(400, {"code": "processing_error", "message": "The payment request was canceled"})
		self.assertEqual(r.status, "Cancelled")

	def test_rejected_is_failed_not_charged(self):
		self.assertEqual(cc.interpret_payment_response(401, {"message": "bad token"}).status, "Failed")
		self.assertEqual(cc.interpret_payment_response(404, {}).status, "Failed")

	def test_cancel_message_does_not_hide_unknown_or_approved(self):
		# A 5xx / 429 mentioning "cancel" may still have charged: Unknown, not Cancelled.
		self.assertEqual(cc.interpret_payment_response(500, {"message": "request cancelled upstream"}).status, "Unknown")
		self.assertEqual(cc.interpret_payment_response(429, {"message": "cancelled, slow down"}).status, "Unknown")
		# An explicit paid=true wins over a stray "cancel" in the message.
		r = cc.interpret_payment_response(200, {"id": "P", "paid": True, "message": "cancel window 25 min"})
		self.assertEqual(r.status, "Approved")

	def test_replay_rejection_is_unknown_not_failed(self):
		# Replaying the same key while/after the original ran: a 4xx says nothing about the original.
		for code in (400, 401, 403, 404, 409, 422):
			self.assertEqual(cc.interpret_payment_response(code, {"message": "dup"}, replay=True).status, "Unknown", code)
		self.assertEqual(cc.interpret_payment_response(409, {"message": "canceled? in progress"}, replay=True).status, "Unknown")
		# Definite answers still count on a replay.
		self.assertEqual(cc.interpret_payment_response(200, {"id": "P", "paid": True}, replay=True).status, "Approved")
		self.assertEqual(cc.interpret_payment_response(402, {}, replay=True).status, "Declined")
		self.assertEqual(cc.interpret_payment_response(209, {}, replay=True).status, "Cancelled")
		# Without replay, a 409 is still a rejected (not charged) request.
		self.assertEqual(cc.interpret_payment_response(409, {"message": "dup"}).status, "Failed")

	def test_never_guess_success(self):
		# 200 with an unrecognised body and any 5xx must be Unknown, never Approved.
		self.assertEqual(cc.interpret_payment_response(200, {"foo": "bar"}).status, "Unknown")
		self.assertEqual(cc.interpret_payment_response(503, {}).status, "Unknown")
		self.assertEqual(cc.interpret_payment_response(500, None).status, "Unknown")


if __name__ == "__main__":
	unittest.main()
