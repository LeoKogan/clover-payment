app_name = "clover_payment"
app_title = "Clover Payment"
app_publisher = "Crafted Goods"
app_description = "Route ERPNext standard POS card payments to Clover terminals (REST Pay Display via Clover Cloud)."
app_email = "markets@nardo.ca"
app_license = "mit"

# Tile on the Apps screen (the test site runs the "Apps" desktop). Opens the Clover Payment workspace.
add_to_apps_screen = [
	{
		"name": "clover_payment",
		"logo": "/assets/clover_payment/images/clover-payment.svg",
		"title": "Clover Payment",
		"route": "/desk/clover-payment",
		"has_permission": "clover_payment.utils.check_app_permission",
	}
]

# Depends only on Frappe + ERPNext. Installed next to the retail app but independent of it.
required_apps = ["frappe", "erpnext"]

# ---------------------------------------------------------------------------------
# POS screen (NO ERPNext core edits)
# ---------------------------------------------------------------------------------
# page_js adds "Charge on Clover" to the standard point-of-sale page. It coexists with
# the retail app's page_js for the same page (Frappe loads both).
page_js = {"point-of-sale": "public/js/pos_clover.js"}
# Tiny stylesheet, every class prefixed "clover-".
app_include_css = "/assets/clover_payment/css/pos_clover.css"

# ---------------------------------------------------------------------------------
# Server-side guard
# ---------------------------------------------------------------------------------
# before_submit: a CLOVER payment must be covered by an approved Clover Transaction
#   (unless the device allows manual key fallback). See clover_payment/events.py.
# before_cancel: warn that cancelling does not refund the card.
# on_submit: a RETURN invoice paid back to the card queues a Clover refund/void (never blocks the return).
doc_events = {
	"POS Invoice": {
		"before_submit": "clover_payment.events.validate_clover_payment",
		"on_submit": "clover_payment.events.refund_return_on_submit",
		"before_cancel": "clover_payment.events.warn_on_cancel",
	},
	"Sales Invoice": {
		"before_submit": "clover_payment.events.validate_clover_payment",
		"on_submit": "clover_payment.events.refund_return_on_submit",
		"before_cancel": "clover_payment.events.warn_on_cancel",
	},
}

# ---------------------------------------------------------------------------------
# Scheduler: renew Clover OAuth tokens that are about to expire (also renewed on use).
# Refresh tokens are single-use, so this runs through a row-locked helper (oauth.py).
# ---------------------------------------------------------------------------------
scheduler_events = {
	"cron": {
		"*/10 * * * *": ["clover_payment.oauth.refresh_expiring_tokens"],
	}
}

# ---------------------------------------------------------------------------------
# Custom fields on the POS payment row ("Sales Invoice Payment", used by both
# POS Invoice and Sales Invoice). Exported to fixtures/custom_field.json so they live in Git.
# ---------------------------------------------------------------------------------
fixtures = [
	{
		"dt": "Custom Field",
		"filters": [
			[
				"name",
				"in",
				[
					"Sales Invoice Payment-clover_transaction",
					"Sales Invoice Payment-clover_payment_id",
					"Sales Invoice Payment-clover_auth_code",
					"Sales Invoice Payment-clover_card",
				],
			]
		],
	}
]
