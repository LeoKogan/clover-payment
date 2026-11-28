### Clover Payment

Route **ERPNext standard POS** card payments to **Clover** terminals (Canada, REST Pay Display via Clover Cloud).
Separate Frappe app: depends only on `frappe` and `erpnext`; no ERPNext core files are edited.

Status: **v0.1.1-test, TEST SITE ONLY** (crafted-pos.localhost). Not installed on production.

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

#### Unit tests
```bash
env/bin/python -m unittest clover_payment.tests.test_clover_client -v
```

#### Layout
```
clover_payment/
  clover_client.py        # Clover REST Pay Display HTTP client + response interpretation (no frappe import)
  api.py                  # whitelisted methods + background sale job
  events.py               # before_submit guard, before_cancel warning
  utils.py                # shared helpers
  setup_test.py           # TEST-SITE-ONLY profile/account setup
  hooks.py                # page_js, app_include_css, doc_events, fixtures
  clover_payment/doctype/ # Clover Device, Clover Transaction
  clover_payment/workspace/ + sidebar/   # menu entry (+ add_to_apps_screen in hooks.py)
  fixtures/custom_field.json  # clover_* fields on the POS payment row
  public/js/pos_clover.js, public/css/pos_clover.css
  tests/
```

#### Known TODOs (need a real Clover sandbox to confirm)
See `TODO(sandbox)` comments in `clover_client.py` and `api.py`. Summary in the hand-off notes.
