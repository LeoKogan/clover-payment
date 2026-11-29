"""Unit tests for the Clover client helpers. No site, no network:

    cd /workspace/development/frappe-bench
    env/bin/python -m unittest clover_payment.tests.test_clover_client -v
"""

import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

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

	def test_never_guess_success(self):
		# 200 with an unrecognised body and any 5xx must be Unknown, never Approved.
		self.assertEqual(cc.interpret_payment_response(200, {"foo": "bar"}).status, "Unknown")
		self.assertEqual(cc.interpret_payment_response(503, {}).status, "Unknown")
		self.assertEqual(cc.interpret_payment_response(500, None).status, "Unknown")


class TestReceiptEmail(unittest.TestCase):
	def test_included_when_valid(self):
		body = cc.build_sale_body(51, "k1", receipt_email=" customer.name@example.com ")
		self.assertEqual(
			body,
			{"amount": 5100, "final": True, "externalPaymentId": "k1", "receipt_email": "customer.name@example.com"},
		)

	def test_omitted_when_blank_or_junk(self):
		for junk in (None, "", "   ", "not an email", "a@b", "555-1234"):
			self.assertNotIn("receipt_email", cc.build_sale_body(51, "k1", receipt_email=junk))


class TestBodies(unittest.TestCase):
	def test_void_and_refund_bodies(self):
		self.assertEqual(cc.build_void_body(), {"voidReason": "USER_CANCEL"})
		self.assertEqual(cc.build_refund_body(None), {"fullRefund": True})
		self.assertEqual(cc.build_refund_body(1234), {"amount": 1234})


class TestAuthorizeUrl(unittest.TestCase):
	def test_production_and_sandbox_hosts(self):
		prod = urlparse(cc.build_authorize_url("Production", "APPID", "https://erp.example.ca/cb", "st4te"))
		self.assertEqual((prod.scheme, prod.netloc, prod.path), ("https", "www.clover.com", "/oauth/v2/authorize"))
		q = parse_qs(prod.query)
		self.assertEqual(q["client_id"], ["APPID"])
		self.assertEqual(q["redirect_uri"], ["https://erp.example.ca/cb"])
		self.assertEqual(q["state"], ["st4te"])
		self.assertEqual(q["response_type"], ["code"])
		sb = urlparse(cc.build_authorize_url("Sandbox", "APPID", "https://x/cb", "s"))
		self.assertEqual(sb.netloc, "sandbox.dev.clover.com")

	def test_unknown_environment(self):
		with self.assertRaises(cc.CloverError):
			cc.build_authorize_url("Staging", "a", "https://x", "s")


class TestTokenResponse(unittest.TestCase):
	OK = {
		"access_token": "AT",
		"access_token_expiration": 1677875430,
		"refresh_token": "RT",
		"refresh_token_expiration": 1709497830,
	}

	def test_success(self):
		t = cc.parse_token_response(200, self.OK)
		self.assertEqual((t.access_token, t.refresh_token, t.access_expires_at, t.refresh_expires_at), ("AT", "RT", 1677875430, 1709497830))
		self.assertNotIn("AT", repr(t))  # secrets never reach logs

	def test_no_refresh_token_is_allowed(self):
		t = cc.parse_token_response(200, {"access_token": "AT", "access_token_expiration": 5})
		self.assertIsNone(t.refresh_token)

	def test_failures_raise_without_leaking(self):
		for status, body in ((400, {"message": "invalid code"}), (401, {}), (200, {"foo": 1}), (500, None)):
			with self.assertRaises(cc.CloverError) as ctx:
				cc.parse_token_response(status, body)
			self.assertNotIn("AT", str(ctx.exception))
		with self.assertRaises(cc.CloverError) as ctx:
			cc.parse_token_response(400, {"message": "invalid code", "access_token": ""})
		self.assertEqual(ctx.exception.status_code, 400)

	def test_exchange_and_refresh_requests(self):
		resp = mock.Mock(status_code=200)
		resp.json.return_value = self.OK
		with mock.patch.object(cc.requests, "post", return_value=resp) as post:
			cc.exchange_code("Production", "APPID", "SECRET", "CODE")
			url = post.call_args.args[0]
			self.assertEqual(url, "https://api.clover.com/oauth/v2/token")
			self.assertEqual(post.call_args.kwargs["json"], {"client_id": "APPID", "client_secret": "SECRET", "code": "CODE"})
			cc.refresh_tokens("Sandbox", "APPID", "OLD")
			self.assertEqual(post.call_args.args[0], "https://apisandbox.dev.clover.com/oauth/v2/refresh")
			self.assertEqual(post.call_args.kwargs["json"], {"client_id": "APPID", "refresh_token": "OLD"})

	def test_network_error_is_clover_error(self):
		with mock.patch.object(cc.requests, "post", side_effect=cc.requests.exceptions.ReadTimeout("slow")):
			with self.assertRaises(cc.CloverError) as ctx:
				cc.refresh_tokens("Production", "APPID", "RT")
			self.assertTrue(ctx.exception.request_sent)  # a timeout MAY have spent the refresh token


class TestTokenState(unittest.TestCase):
	NOW = 1_000_000

	def test_states(self):
		day = 86400
		self.assertEqual(cc.token_state(None, None, self.NOW), cc.TOKEN_UNMANAGED)
		self.assertEqual(cc.token_state(self.NOW + 3600, self.NOW + 60 * day, self.NOW), cc.TOKEN_FRESH)
		# access token inside the 5 minute on-use margin -> refresh now
		self.assertEqual(cc.token_state(self.NOW + 200, self.NOW + 60 * day, self.NOW), cc.TOKEN_STALE)
		self.assertEqual(cc.token_state(self.NOW - 10, self.NOW + 60 * day, self.NOW), cc.TOKEN_STALE)
		# scheduler margin of 20 minutes catches a token that on-use margin would leave alone
		self.assertEqual(cc.token_state(self.NOW + 900, self.NOW + 60 * day, self.NOW), cc.TOKEN_FRESH)
		self.assertEqual(cc.token_state(self.NOW + 900, self.NOW + 60 * day, self.NOW, access_margin=cc.ACCESS_MARGIN_SCHEDULER), cc.TOKEN_STALE)
		# refresh token nearly out -> rotate even if access token is fine
		self.assertEqual(cc.token_state(self.NOW + 3600, self.NOW + 5 * day, self.NOW), cc.TOKEN_REFRESH_SOON)
		# refresh token gone -> reconnect
		self.assertEqual(cc.token_state(self.NOW + 3600, self.NOW - 1, self.NOW), cc.TOKEN_DEAD)
		# stale access token and no refresh token to renew it with -> reconnect
		self.assertEqual(cc.token_state(self.NOW - 5, None, self.NOW, has_refresh_token=False), cc.TOKEN_DEAD)


class TestReversalPlanning(unittest.TestCase):
	def test_void_only_for_whole_recent_sale(self):
		w = cc.VOID_WINDOW_SECONDS
		self.assertEqual(cc.choose_reversal(5100, 0, 5100, 60), "void")
		self.assertEqual(cc.choose_reversal(5100, 0, 5100, w), "void")
		self.assertEqual(cc.choose_reversal(5100, 0, 5100, w + 1), "refund")  # too old
		self.assertEqual(cc.choose_reversal(5100, 0, 2000, 60), "refund")  # partial return
		self.assertEqual(cc.choose_reversal(5100, 1000, 4100, 60), "refund")  # something already refunded
		self.assertEqual(cc.choose_reversal(5100, 0, 5100, None), "refund")  # unknown age: be safe

	def test_allocate_across_sales_oldest_first(self):
		self.assertEqual(cc.allocate_refund([("A", 3000), ("B", 5000)], 4000), ([("A", 3000), ("B", 1000)], 0))
		self.assertEqual(cc.allocate_refund([("A", 3000)], 4000), ([("A", 3000)], 1000))  # shortfall by hand
		self.assertEqual(cc.allocate_refund([("A", 0), ("B", 500)], 500), ([("B", 500)], 0))
		self.assertEqual(cc.allocate_refund([], 100), ([], 100))
		self.assertEqual(cc.allocate_refund([("A", 100)], 0), ([], 0))


if __name__ == "__main__":
	unittest.main()
