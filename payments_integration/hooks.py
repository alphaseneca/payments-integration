app_name = "payments_integration"
app_title = "Payments Integration"
app_publisher = "alphaseneca"
app_description = "Fonepay and NepalPay dynamic QR payments integrated with ERPNext Payment Request"
app_email = "87013161+alphaseneca@users.noreply.github.com"
app_license = "gpl-3.0"

# Frappe installs these first and refuses to uninstall them while this app is installed.
required_apps = ["erpnext", "payments"]

app_include_js = "qr_payment.bundle.js"

boot_session = "payments_integration.point_of_sale.boot_session"

page_js = {"point-of-sale": "public/js/point_of_sale.js"}

doctype_js = {
	"Payment Request": "public/js/payment_request.js",
}

extend_doctype_class = {
	"Payment Request": ["payments_integration.payment_request.DigitalPaymentRequest"],
}

after_install = "payments_integration.setup.install.after_install"
after_migrate = "payments_integration.setup.install.after_migrate"
before_uninstall = "payments_integration.setup.uninstall.before_uninstall"
before_tests = "payments_integration.tests.utils.before_tests"
before_request = ["payments_integration.gateways.nepalpay.preserve_webhook_auth"]

doc_events = {
	"Sales Invoice": {
		"on_submit": "payments_integration.payments_integration.doctype.payment_transaction.payment_transaction.link_invoice_payments",
		"on_cancel": "payments_integration.payments_integration.doctype.payment_transaction.payment_transaction.unlink_invoice_payments",
	},
	"POS Invoice": {
		"on_submit": "payments_integration.payments_integration.doctype.payment_transaction.payment_transaction.link_invoice_payments",
		"on_cancel": "payments_integration.payments_integration.doctype.payment_transaction.payment_transaction.unlink_invoice_payments",
	},
	"Payment Entry": {
		"on_cancel": "payments_integration.payments_integration.doctype.payment_transaction.payment_transaction.unlink_payment_entry",
	},
}

override_doctype_dashboards = {
	"Sales Invoice": "payments_integration.dashboards.add_payment_transactions",
	"Sales Order": "payments_integration.dashboards.add_payment_transactions",
	"Payment Request": "payments_integration.dashboards.add_payment_request_transactions",
}

# QR payments at NCHL's documented address: {base_url}/nepalpay/confirm-payment.
page_renderer = ["payments_integration.gateways.nepalpay.ConfirmPaymentPage"]

scheduler_events = {
	"daily": [
		"payments_integration.payments_integration.doctype.payment_transaction.settlement.hold_payments_on_no_sale"
	],
	"cron": {
		# Starts the QR listener again after a worker restart; it asks no provider.
		"* * * * *": [
			"payments_integration.payments_integration.doctype.payment_transaction.qr_listener.ensure_listener"
		]
	},
}
