<p align="center"><img src="docs/logo.png" alt="ERPNext Payments logo" width="220"></p>

### Clover Payment

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/erpnextpayments)

Route **ERPNext standard POS** card payments to **Clover** terminals (Canada, REST Pay Display via Clover Cloud).
Separate Frappe app: depends only on `frappe` and `erpnext`; no ERPNext core files are edited.

Status: **v0.2.0-test, TEST SITE ONLY** (crafted-pos.localhost). Not installed on production.

#### Support the project
This app is free and open source. If it saves you time, you can [buy me a coffee](https://buymeacoffee.com/erpnextpayments). Donations are voluntary and do not buy support, warranty or any service (see [Terms of Use](TERMS.md)).

#### Legal
* [Privacy Policy](PRIVACY.md) — what the app stores on your ERPNext site and what it sends to Clover.
* [Terms of Use](TERMS.md) — **use at your own risk**; MIT license, no warranty, and no liability except where the law forbids a disclaimer. You are responsible for your Clover agreement and PCI scope.

Public copies (for the Clover listing):
* https://github.com/LeoKogan/clover-payment/blob/main/PRIVACY.md
* https://github.com/LeoKogan/clover-payment/blob/main/TERMS.md

#### What it adds
* **Clover Device** doctype: one terminal per POS Profile (stall). Environment, merchant id, device serial,
  RAID, access token (Password), timeout, manual-key fallback, and a **Test Connection** button.

**Production token caveat (confirmed 2026-11-28):** a private merchant API token created under
Account & Setup → API Tokens works on Clover's `/v3/merchants/...` REST API, but REST Pay Display
(`https://api.clover.com/connect/v1/...`) rejects it with HTTP 401 Unauthorized. Production device
ping, display and sale require an OAuth token from a Clover developer app that has REST Pay Display
enabled, plus that app's Remote App ID (RAID). Test Connection reports this clearly when the wrong
kind of token is saved.

* **Clover Transaction** doctype: audit log of every card attempt (idempotency key, status, Clover payment id,
  auth code, card brand/last4, raw JSON). Read-only; created by the app.
* **POS button** `Charge on Clover` (via `page_js`): sends the amount to the stall's terminal, polls the result,
  fills the CLOVER payment row (`reference_no` + `clover_*` fields).
* **Submit guard** (`before_submit` on POS Invoice / POS Sales Invoice): a CLOVER payment must be covered by an
  Approved Clover Transaction, unless the device allows manual-key fallback.
* **Clover Payment** workspace for easy access.

#### Install (test copy)
```bash
cd /workspace/development/frappe-bench
bench --site crafted-pos.localhost install-app clover_payment
bench --site crafted-pos.localhost migrate
bench build --app clover_payment && bench --site crafted-pos.localhost clear-cache
bench --site crafted-pos.localhost execute clover_payment.setup_test.setup_test_profile   # test sites only
```

#### Clover OAuth setup
The app uses Clover's OAuth v2 high-trust flow, so each stall's device holds its own tokens.
1. In the Clover developer dashboard, create the app (REST Pay Display enabled). Note its **App ID** and **App Secret**,
   and its **Remote App ID (RAID)**.
2. Set the app's **Site URL** to your ERPNext site's public https URL, e.g. `https://erp.example.com`.
   The redirect URI this app sends is `<site url>/api/method/clover_payment.api.oauth_callback`; Clover only accepts a
   redirect that is a sub-path of the registered Site URL. (Override it in Clover Settings only if the site sits behind a proxy
   that changes the host.)
3. In ERPNext open **Clover Settings** (System Manager only) and paste the App Secret (sandbox and/or production). It is stored
   encrypted and never shown again. Do not put it in chat, tickets or git.
4. Open the stall's **Clover Device**: set Environment, **App ID** (client id) and **RAID**, then save.
5. Click **Connect to Clover**, sign in as the merchant owner and approve. You return to the device form with status
   *Connected*; the Merchant ID is filled if it was blank.
6. Tokens renew by themselves (before use, and every 10 minutes from the scheduler), so **the bench scheduler and workers must
   be running**. If the status shows *Reconnect needed* (refresh token expired or revoked), click **Connect to Clover** again.
   **Renew Tokens Now** forces a refresh.

#### Receipts, returns and refunds
* The POS shows an optional receipt-email box (prefilled from the invoice contact). Leave it blank to use the terminal receipt screen.
* Submitting a **return** POS Invoice (or a return Sales Invoice made from a POS sale) against a Clover-paid invoice queues a
  Clover **void** (full amount, same unsettled sale, inside the void window) or **refund** (partial, or too late to void),
  and records a *Clover Transaction* of type Void / Refund. It never blocks the till; if Clover cannot be reached the row
  stays *Unknown* and is replayed with the same idempotency key (no double refund). Use **Retry** on the row if it Failed.
* Interac refunds need the customer's card on the terminal (Clover rule). Canada supports sales only (no pre-auth / tip adjust).
* Cash or non-Clover returns are left alone.

#### Tests
```bash
env/bin/python -m unittest clover_payment.tests.test_clover_client -v          # pure unit tests, no site needed
bench --site crafted-pos.localhost execute clover_payment.tests.smoke_v020.run  # device-free smoke test
```
The smoke test refuses to run unless the site ends in `.localhost`. It uses a fake Clover, a temporary device on the
`GLWH - POS` profile and fake secrets, and removes everything afterwards.

#### Layout
```
clover_payment/
  clover_client.py        # Clover REST Pay Display HTTP client + response interpretation (no frappe import)
  oauth.py                # OAuth connect/callback, token storage, locked refresh, scheduler job
  reversals.py            # void/refund queueing, POS-return planning, replay-safe reversal job
  api.py                  # whitelisted methods + background sale job
  events.py               # before_submit guard, before_cancel warning, refund-on-return
  utils.py                # shared helpers
  setup_test.py           # TEST-SITE-ONLY profile/account setup
  hooks.py                # page_js, app_include_css, doc_events, fixtures
  clover_payment/doctype/ # Clover Device, Clover Transaction, Clover Settings
  clover_payment/workspace/ + sidebar/   # menu entry (+ add_to_apps_screen in hooks.py)
  fixtures/custom_field.json  # clover_* fields on the POS payment row
  public/js/pos_clover.js, public/css/pos_clover.css
  tests/
```

#### Known TODOs (need a real Clover sandbox to confirm)
See `TODO(sandbox)` comments in `clover_client.py` and `api.py` (refund timeout header, refund response field names, receipt on refund).
Release history: `CHANGELOG.md`.
