"""Clover Transaction: the audit record of one card payment attempt on a Clover terminal.

Rows are created by ``clover_payment.api.start_sale`` and updated by the background job; they are
read-only in the UI. The ``status`` field is the source of truth that the POS submit guard checks.

Statuses
--------
Created / Waiting on Terminal : in flight.
Approved                      : Clover approved; the only status that satisfies the submit guard.
Declined / Cancelled          : customer-side result. Nothing charged.
Failed                        : request rejected or never sent. Nothing charged.
Unknown                       : request was sent but the answer was lost. MAY be charged. Resolve by
                                'Check status' (safe replay) or a manager's 'Mark as not charged'.
                                Blocks submitting the invoice until resolved.
Voided / Refunded             : reversed after approval.
Partially Refunded            : part of the amount refunded; the rest can still be refunded.
"""

from frappe.model.document import Document


class CloverTransaction(Document):
	pass
