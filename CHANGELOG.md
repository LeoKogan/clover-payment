# Changelog

## v0.2.0-test (2026-11-28) - TEST SITE ONLY
Closes the code gaps found while preparing the Clover app approval.

### Added
- **OAuth v2 (high-trust flow).** "Connect to Clover" button on Clover Device builds the authorize URL;
  `clover_payment.api.oauth_callback` (guest, GET only, rate limited) checks the one-time `state`
  (SHA-256 stored, 10-minute expiry) and `merchant_id`, then exchanges the code at the sandbox or
  production token host chosen by the device's Environment.
- **Clover Settings** (single doctype, System Manager only): sandbox and production app secrets as Password fields.
- **Token storage and refresh.** Access and refresh tokens are Password fields on Clover Device, with expiry
  Datetimes and a status line. Tokens are renewed automatically before use (< 5 min left) and by a
  10-minute scheduler job (< 20 min left; refresh token rotated when < 14 days left). Refresh tokens are
  single-use, so renewal runs under a row lock with a re-check. A dead refresh token flags the device
  "Reconnect needed" instead of retrying.
- **`receipt_email`** on sale requests: typed address, else the invoice contact email, else the Customer email.
  Optional; an invalid address is refused with a clear message.
- **Refunds and voids tied to POS returns.** Submitting a return POS Invoice / Sales Invoice against a
  Clover-paid invoice queues a Clover void (unsettled, inside the void window, full amount) or a refund.
  Partial and repeated returns are tracked per sale (`refunded_amount`). Never blocks the till: problems
  are logged and shown as a message. Idempotent per return invoice.
- Clover Transaction: `transaction_type` (Sale / Refund / Void), `original_transaction`, `refunded_amount`,
  `receipt_email`. Retry button for Failed / Unknown reversal rows.
- `clover_payment.tests.smoke_v020`: device-free smoke test (fake Clover, test sites only).

### Changed
- Void / Refund buttons on Clover Transaction are now queued jobs that use the same code as returns.
- All Clover calls get their client from `oauth.client_for(device)`, which refreshes the token first.

### Not done / needs the real sandbox
- Not installed on production. Clover app approval is still pending (see README).
- `TODO(sandbox)`: refund read timeout / `X-Clover-Timeout`, exact refund response field names, receipt behaviour on refunds.

## v0.1.1-test
- Production merchant API tokens are rejected by REST Pay Display (HTTP 401); Test Connection now says so.

## v0.1.0-test
- First test build: Clover Device, Clover Transaction, Charge on Clover POS button, submit guard.
