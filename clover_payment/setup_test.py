"""TEST-SITE ONLY helper: wire Clover into the demo POS Profile so staff can try the settings screen.

Run on the test copy only:

    bench --site crafted-pos.localhost execute clover_payment.setup_test.setup_test_profile

It refuses to run anywhere that is not in ``TEST_SITES``. It is idempotent (safe to re-run) and
never touches payment data. Nothing here is imported by the app at runtime; it is a one-time setup
script kept in Git so the test environment can be rebuilt.

What it does
------------
1. Creates a bank-type clearing account "Clover Clearing" for the profile's company (Clover pays
   out to the bank the next business day, so card sales sit here until the payout is reconciled).
2. Adds that account to the Mode of Payment "CLOVER" for the company.
3. Adds CLOVER to the POS Profile's payment methods (not the default; cash stays the default).
4. Creates an EMPTY, DISABLED Clover Device for the profile with Sandbox/Canada defaults, ready for
   the merchant id, device serial, RAID and token to be typed in.
"""

import frappe

# Hard safety rail: this must never run against production.
TEST_SITES = {"crafted-pos.localhost"}
DEFAULT_PROFILE = "TEST CFMW POS"
MODE_OF_PAYMENT = "CLOVER"
ACCOUNT_NAME = "Clover Clearing"


def setup_test_profile(pos_profile=DEFAULT_PROFILE):
	if frappe.local.site not in TEST_SITES:
		frappe.throw(f"Refusing to run test setup on site {frappe.local.site}. Allowed: {sorted(TEST_SITES)}")

	profile = frappe.get_doc("POS Profile", pos_profile)
	company = profile.company
	account = _ensure_clearing_account(company)
	_ensure_mode_of_payment_account(company, account)
	_ensure_profile_payment_row(profile)
	device = _ensure_device(pos_profile)
	frappe.db.commit()
	print(f"OK: account={account}, profile={pos_profile}, device={device}")
	return {"account": account, "profile": pos_profile, "device": device}


def _ensure_clearing_account(company):
	"""Create "Clover Clearing" for ``company``, going through the root (parent) company first.

	ERPNext only allows accounts to be created on the root company of a group and copies them to the
	child companies. 2624691 ALBERTA LTD is a child of NARDO INC, so the account is created on
	NARDO INC and ERPNext syncs it down. If the sync does not produce the child account we create it
	directly with the validation flag, which is acceptable on this throwaway test copy.
	"""
	from erpnext.accounts.doctype.account.account import get_root_company

	abbr = frappe.get_cached_value("Company", company, "abbr")
	name = f"{ACCOUNT_NAME} - {abbr}"
	if frappe.db.exists("Account", name):
		return name

	ancestors = get_root_company(company)
	root = ancestors[0] if ancestors else company
	_insert_account(root)
	if not frappe.db.exists("Account", name):
		_insert_account(company, ignore_root_validation=True)
	return name


def _insert_account(company, ignore_root_validation=False):
	abbr = frappe.get_cached_value("Company", company, "abbr")
	if frappe.db.exists("Account", f"{ACCOUNT_NAME} - {abbr}"):
		return
	# Under the company's bank group if there is one, else Current Assets.
	parent = frappe.db.get_value(
		"Account", {"company": company, "account_type": "Bank", "is_group": 1}, "name"
	) or frappe.db.get_value("Account", {"company": company, "account_name": "Current Assets"}, "name")
	doc = frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": ACCOUNT_NAME,
			"company": company,
			"parent_account": parent,
			"account_type": "Bank",
			"is_group": 0,
		}
	)
	doc.flags.ignore_root_company_validation = ignore_root_validation
	doc.insert(ignore_permissions=True)


def _ensure_mode_of_payment_account(company, account):
	mop = frappe.get_doc("Mode of Payment", MODE_OF_PAYMENT)
	for row in mop.accounts:
		if row.company == company:
			if row.default_account != account:
				row.default_account = account
				mop.save(ignore_permissions=True)
			return
	mop.append("accounts", {"company": company, "default_account": account})
	mop.save(ignore_permissions=True)


def _ensure_profile_payment_row(profile):
	if any(p.mode_of_payment == MODE_OF_PAYMENT for p in profile.payments):
		return
	# allow_in_returns stays off: automatic card refunds are not built yet (see api.refund_transaction).
	profile.append("payments", {"mode_of_payment": MODE_OF_PAYMENT, "default": 0, "allow_in_returns": 0})
	profile.save(ignore_permissions=True)


def _ensure_device(pos_profile):
	if frappe.db.exists("Clover Device", pos_profile):
		return pos_profile
	frappe.get_doc(
		{
			"doctype": "Clover Device",
			"pos_profile": pos_profile,
			"device_name": f"{pos_profile} terminal",
			"environment": "Sandbox",
			"region": "Canada",
			"mode_of_payment": MODE_OF_PAYMENT,
			"timeout_seconds": 120,
			"enabled": 0,
		}
	).insert(ignore_permissions=True)
	return pos_profile
