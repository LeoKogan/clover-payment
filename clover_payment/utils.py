"""Small shared helpers for the Clover Payment app (no Clover HTTP in here)."""

import frappe
from frappe import _
from frappe.utils import cint, flt

from clover_payment.clover_client import (
	STATUS_APPROVED,
	STATUS_CREATED,
	STATUS_UNKNOWN,
	STATUS_WAITING,
)

# A transaction in one of these states may still turn into a charge, so a new
# attempt on the same invoice must wait (or a manager must resolve it).
UNRESOLVED_STATUSES = (STATUS_CREATED, STATUS_WAITING, STATUS_UNKNOWN)

# Roles allowed to void / refund / resolve transactions from the form.
MANAGER_ROLES = ("System Manager", "Accounts Manager")


def get_device_name_for_profile(pos_profile, enabled_only=True):
	"""Name of the Clover Device configured for a POS Profile (one device per profile), or None."""
	if not pos_profile:
		return None
	filters = {"pos_profile": pos_profile}
	if enabled_only:
		filters["enabled"] = 1
	return frappe.db.get_value("Clover Device", filters, "name")


def get_invoice_payable_total(doc):
	"""The amount the POS asks the customer to pay (mirrors ERPNext's own POS rounding rule)."""
	if cint(doc.get("disable_rounded_total")):  # per-invoice flag in v16 (not a System Setting)
		return flt(doc.grand_total)
	return flt(doc.rounded_total or doc.grand_total)


def get_clover_transactions(invoice_doctype, invoice, statuses=None):
	"""Clover Transaction rows for an invoice, optionally filtered by status list."""
	filters = {"invoice_doctype": invoice_doctype, "invoice": invoice}
	if statuses:
		filters["status"] = ("in", list(statuses))
	return frappe.get_all(
		"Clover Transaction",
		filters=filters,
		fields=[
			"name",
			"status",
			"amount",
			"clover_payment_id",
			"auth_code",
			"card_brand",
			"card_last4",
			"creation",
		],
		order_by="creation asc",
	)


def get_clover_transactions_by_type(invoice_doctype, invoice, types=("Refund", "Void")):
	"""Names of Refund/Void Clover Transaction rows logged against a (return) invoice."""
	return frappe.get_all(
		"Clover Transaction",
		filters={"invoice_doctype": invoice_doctype, "invoice": invoice, "transaction_type": ("in", list(types))},
		pluck="name",
	)


def sum_amount(rows):
	return flt(sum(flt(r.get("amount")) for r in rows), 2)


def assert_manager():
	"""Void/refund/resolve are money-adjacent: managers only, regardless of doctype perms."""
	if not set(MANAGER_ROLES) & set(frappe.get_roles()):
		frappe.throw(
			frappe._("Only a System Manager or Accounts Manager can do this."), frappe.PermissionError
		)


def check_app_permission():
	"""Show the Apps-screen tile only to roles that may configure Clover."""
	return bool(set(MANAGER_ROLES) & set(frappe.get_roles()))


def save_fields(doc, **values):
	"""Persist fields on a Clover Transaction and COMMIT, so the polling browser sees them at once."""
	doc.db_set(values, commit=True)


def friendly_error(exc, device):
	"""Plain-language explanation of a failed Clover call for cashiers/managers."""
	code = exc.status_code
	if code in (401, 403):
		# Confirmed 2026-11-28 against api.clover.com with a production merchant private API
		# token (the kind created under Account & Setup → API Tokens): every /connect/v1 call
		# returned HTTP 401 {"message": "Unauthorized", "type": "UNAUTHORIZED"}, including ping,
		# welcome, display and sale, with or without X-POS-Id. The same token returned HTTP 200
		# on GET /v3/merchants/...  Clover's docs require an OAuth token from a developer app
		# for REST Pay Display; the 401 is the merchant-token rejection, not a missing RAID.
		return _(
			"REST Pay Display rejected this access token (HTTP {0} Unauthorized). A private merchant "
			"API token (Account & Setup → API Tokens) can read merchant data, but Clover does not "
			"accept it for device or payment calls. Production needs an OAuth token from a Clover "
			"developer app that has REST Pay Display enabled, plus that app's Remote App ID (RAID)."
		).format(code)
	if code in (400, 404):
		return _(
			"Clover did not accept the request (HTTP {0}). Check the Device Serial, the Remote App ID (RAID) "
			"and that the Cloud Pay Display app is installed and open on the terminal. {1}"
		).format(code, exc.message or "")
	if exc.request_sent is False:
		return _("Could not reach Clover at {0}. Check the internet connection and the Base URL.").format(
			device.base_url
		)
	return exc.message or _("Clover did not respond as expected.")
