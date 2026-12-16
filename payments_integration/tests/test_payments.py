import base64
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import frappe
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, pkcs12
from cryptography.x509.oid import NameOID
from frappe.utils import add_to_date, flt, now_datetime

from payments_integration import checkout, payment_request
from payments_integration.gateways import fonepay, nepalpay
from payments_integration.gateways.base import GatewayError, alphanumeric
from payments_integration.payments_integration.doctype.payment_transaction import (
	payment_transaction as pay_tx,
)
from payments_integration.payments_integration.doctype.payment_transaction import (
	qr_listener,
	settlement,
)
from payments_integration.tests.utils import (
	FONEPAY_CONFIG,
	FONEPAY_NAME,
	FONEPAY_PG,
	NEPALPAY_PG,
	PaymentsTestCase,
	company,
	create_payment_request,
	ensure_fonepay_gateway_account,
	ensure_fonepay_settings,
	ensure_nepalpay,
	make_invoice,
	make_order,
)

FONEPAY_POST = "payments_integration.gateways.base.requests.post"
NEPALPAY_POST = "payments_integration.gateways.base.requests.post"


def response(payload, status=200):
	mock = MagicMock(ok=status < 400, status_code=status, text=str(payload))
	mock.json.return_value = payload
	return mock


def issue(amount, mode="Fonepay"):
	return pay_tx.new_payment(mode, amount, "NPR", company())


ISSUED = response(
	{"success": True, "qrMessage": "000201010212NP", "thirdpartyQrWebSocketUrl": "wss://ws.example/x"}
)
PAID = response({"paymentStatus": "success", "fonepayTraceId": 17404})


def issued_payment(amount=100):
	with patch(FONEPAY_POST, return_value=ISSUED):
		return issue(amount)


def make_certificate(password=b"secret"):
	key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
	name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "_Test Merchant")])
	now = datetime.now(UTC)
	certificate = (
		x509.CertificateBuilder()
		.subject_name(name)
		.issuer_name(name)
		.public_key(key.public_key())
		.serial_number(1)
		.not_valid_before(now)
		.not_valid_after(now + timedelta(days=1))
		.sign(key, hashes.SHA256())
	)
	data = pkcs12.serialize_key_and_certificates(
		b"merchant", key, certificate, None, BestAvailableEncryption(password)
	)
	file = frappe.get_doc(
		{"doctype": "File", "file_name": "_test_merchant.pfx", "content": data, "is_private": 1}
	).insert()
	return key, file.file_url


def verify(key, signature, *values, separator=","):
	message = separator.join(str(value) for value in values).encode()
	key.public_key().verify(base64.b64decode(signature), message, padding.PKCS1v15(), hashes.SHA256())


class TestGatewaySettings(PaymentsTestCase):
	def test_settings_register_payment_gateway_accounts_for_multiple_merchants(self):
		pg_doc = frappe.get_doc("Payment Gateway", FONEPAY_PG)
		self.assertEqual(
			(pg_doc.gateway_settings, pg_doc.gateway_controller), ("Fonepay Settings", FONEPAY_NAME)
		)

		# Saving Fonepay Settings triggers payment_gateway_enabled to auto-create Payment Gateway and Account.
		ensure_fonepay_settings("_Test Auto Hook Fonepay")
		self.assertTrue(frappe.db.exists("Payment Gateway", "Fonepay-_Test Auto Hook Fonepay"))
		self.assertTrue(
			frappe.db.exists(
				"Payment Gateway Account",
				{"payment_gateway": "Fonepay-_Test Auto Hook Fonepay", "company": company()},
			)
		)

		second_pga = ensure_fonepay_gateway_account(
			settings_name="_Test Second Fonepay",
			bank_name="_Test Second Bank",
			is_default=0,
		)
		second_pg_doc = frappe.get_doc("Payment Gateway", "Fonepay-_Test Second Fonepay")
		self.assertEqual(second_pg_doc.gateway_controller, "_Test Second Fonepay")

		invoice = make_invoice(300)
		pr = create_payment_request(invoice, payment_gateway="Fonepay-_Test Second Fonepay", submit=True)
		self.assertEqual(pr.payment_gateway_account, second_pga)
		with patch(FONEPAY_POST, return_value=ISSUED):
			tx = payment_request.generate_payment_qr(pr.name)
		self.assertEqual(tx["payment_gateway"], "Fonepay-_Test Second Fonepay")

		with patch(FONEPAY_POST, return_value=PAID):
			payment_request.refresh_payment_status(pr.name)
		pe_name = frappe.db.get_value("Payment Transaction", tx["name"], "payment_entry")
		expected_ledger = frappe.db.get_value("Payment Gateway Account", second_pga, "payment_account")
		self.assertEqual(frappe.db.get_value("Payment Entry", pe_name, "paid_to"), expected_ledger)

		# Linked Fonepay Settings cannot be deleted while its Payment Gateway exists.
		self.assertRaises(
			frappe.ValidationError, frappe.delete_doc, "Fonepay Settings", "_Test Second Fonepay"
		)

	def test_multi_company_isolation_and_till_company_permissions(self):
		from payments_integration.point_of_sale import till_company

		second_co = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": "_Test Second Payments Co",
				"abbr": "_TSPC",
				"default_currency": "NPR",
				"country": "Nepal",
			}
		).insert(ignore_permissions=True)
		self.assertRaises(
			frappe.ValidationError, pay_tx.resolve_gateway_for_provider, second_co.name, "Fonepay"
		)

		email = "qr.restricted@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Restricted",
					"roles": [{"role": "Sales User"}],
				}
			).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": email,
				"allow": "Company",
				"for_value": second_co.name,
				"is_default": 0,
			}
		).insert(ignore_permissions=True)
		frappe.set_user(email)
		self.assertRaises(frappe.PermissionError, till_company, None)

	def test_gateway_validation_and_permissions(self):
		for bad_url_value in ("http://insecure.example.test", "https://127.0.0.1", "https://169.254.169.254"):
			bad_url = frappe.get_doc(
				{
					"doctype": "Fonepay Settings",
					**FONEPAY_CONFIG,
					"gateway_name": "_Test Invalid Fonepay URL",
					"api_base_url": bad_url_value,
				}
			)
			self.assertRaises(frappe.ValidationError, bad_url.insert)

		no_secret = frappe.get_doc(
			{
				"doctype": "Fonepay Settings",
				**{k: v for k, v in FONEPAY_CONFIG.items() if k != "merchant_secret"},
				"gateway_name": "_Test No Secret Fonepay",
			}
		)
		with self.assertRaises(frappe.ValidationError) as ctx:
			no_secret.insert()
		self.assertNotIn("password", str(ctx.exception).lower())

		_key, url = make_certificate()
		file_doc = frappe.get_doc("File", {"file_url": url})
		file_doc.is_private = 0
		file_doc.save()
		np_doc = frappe.get_doc(
			{
				"doctype": "NepalPay Settings",
				"gateway_name": "_Test Bad Cert NepalPay",
				"enabled": 1,
				"api_base_url": "https://93.184.216.34",
				"merchant_id": "M001",
				"api_username": "api",
				"api_password": "api-secret",
				"acquirer_id": "00000001",
				"user_id": "U1",
				"merchant_name": "Test Merchant",
				"merchant_category_code": "5732",
				"merchant_city": "Kathmandu",
				"store_label": "Main",
				"signing_certificate": url,
				"certificate_password": "wrong-password",
				"callback_username": "nchl",
				"callback_password": "callback-secret",
			}
		)
		self.assertRaises(frappe.ValidationError, np_doc.insert)
		public_url = "/files/_test_public_leak.pfx"
		file_doc.db_set("file_url", public_url)
		np_doc.signing_certificate = public_url
		self.assertRaises(frappe.ValidationError, np_doc.insert)

		email = "qr.merchant.reader@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Accounts",
					"roles": [{"role": "Accounts User"}],
				}
			).insert(ignore_permissions=True)
		frappe.set_user(email)
		self.assertFalse(frappe.has_permission("Fonepay Settings", "read"))
		self.assertRaises(
			frappe.PermissionError, frappe.get_doc("Fonepay Settings", FONEPAY_NAME).check_permission, "read"
		)


class TestFonepayProvider(PaymentsTestCase):
	def test_issue_signature_and_downtime_recovery(self):
		self.assertEqual(
			fonepay.sign("a7e3512f5032480a83137793cb2021dc", "14", "5d76d323-d1f6", "NBQM", "test1", "test2"),
			"5ae718032328ae5615fa4694dfbf3ecd13432bd49031e7285a3f8bc122ecbb8e833e83c7a11f895d30f3e8fd1906317aece113675166ae0d804ecf32a8bbdbaf",
		)

		with patch(FONEPAY_POST, return_value=ISSUED) as post:
			payment = pay_tx.new_payment("Fonepay", 1500, "NPR", company(), remarks="INV-1")
		self.assertIs(post.call_args.kwargs["allow_redirects"], False)
		body = post.call_args.kwargs["json"]
		expected_ref = alphanumeric(payment.provider_reference)
		self.assertEqual(post.call_args.args[0], FONEPAY_CONFIG["api_base_url"] + fonepay.QR_PATH)
		self.assertEqual(
			(body["amount"], body["prn"], body["remarks1"], body["remarks2"]),
			("1500", payment.provider_reference, "INV1", expected_ref),
		)
		self.assertEqual(
			body["dataValidation"],
			fonepay.sign("fonepay", "1500", payment.provider_reference, "fonepay123", "INV1", expected_ref),
		)
		payment.reload()
		self.assertEqual(
			(
				payment.qr_string,
				payment.listener_url,
				payment.gateway_controller,
				payment.method,
				payment.status,
			),
			("000201010212NP", "wss://ws.example/x", FONEPAY_NAME, "DQR", "Pending"),
		)
		self.assertFalse(frappe.get_meta("Payment Transaction").has_field("last_response"))

		with patch(FONEPAY_POST, return_value=response({"paymentStatus": "failed"})):
			self.assertEqual(pay_tx.get_status(payment.name)["status"], "Pending")

		from pathlib import Path

		qr_bundle = (
			Path(__file__).resolve().parent.parent / "public" / "js" / "qr_payment.bundle.js"
		).read_text()
		# The server holds the provider's WebSocket; the window follows its realtime updates.
		self.assertIn('frappe.realtime.on("payment_transaction_update"', qr_bundle)
		self.assertNotIn("new WebSocket", qr_bundle)
		self.assertNotIn('method("get_status")', qr_bundle)
		self.assertIn("QR Scanned", qr_bundle)
		self.assertIn("deadline_for", qr_bundle)
		rendered_svg = pay_tx.qr_svg("000201010212")
		self.assertIn('viewBox="', rendered_svg)
		self.assertNotIn('width="', rendered_svg)

		pos_js = (Path(__file__).resolve().parent.parent / "public" / "js" / "point_of_sale.js").read_text()
		self.assertIn("calculate_paid_amount", pos_js)
		self.assertIn("stopImmediatePropagation", pos_js)

		with patch(FONEPAY_POST, side_effect=requests.Timeout("timed out")):
			self.assertRaises(GatewayError, payment.refresh_status)
		payment.reload()
		self.assertEqual(payment.status, "Verification Pending")

		with patch(FONEPAY_POST, return_value=PAID):
			self.assertEqual(pay_tx.get_status(payment.name)["status"], "Paid")

	def test_provider_guards_errors_expiry_and_guests(self):
		with patch(
			FONEPAY_POST, return_value=response({"errorCode": 406, "message": "Data Validation Failed"}, 406)
		):
			self.assertRaises(frappe.ValidationError, issue, 10)
		with patch(FONEPAY_POST, return_value=response({}, 302)):
			with self.assertRaises(frappe.ValidationError) as ctx:
				issue(10)
			self.assertIn("redirect", str(ctx.exception).lower())

		bad_json_resp = MagicMock(ok=False, status_code=404, text="")
		bad_json_resp.json.side_effect = requests.exceptions.JSONDecodeError("Expecting value", "", 0)
		with patch(FONEPAY_POST, return_value=bad_json_resp):
			with self.assertRaises(frappe.ValidationError) as ctx:
				issue(10)
			self.assertIn("HTTP 404", str(ctx.exception))
			self.assertNotIn("could not be reached", str(ctx.exception))

		orig_url = frappe.db.get_value("Fonepay Settings", FONEPAY_NAME, "api_base_url")
		frappe.db.set_value("Fonepay Settings", FONEPAY_NAME, "api_base_url", f"{orig_url}/api")
		try:
			with patch(FONEPAY_POST, return_value=ISSUED) as post:
				issue(10)
			self.assertEqual(post.call_args.args[0], f"{orig_url}{fonepay.QR_PATH}")
		finally:
			frappe.db.set_value("Fonepay Settings", FONEPAY_NAME, "api_base_url", orig_url)
		self.assertRaises(frappe.ValidationError, pay_tx.new_payment, "Fonepay", 10, "USD", company())
		self.assertRaises(frappe.ValidationError, pay_tx.new_payment, "Cash", 10, "NPR", company())

		payment = issued_payment()
		ir_name = frappe.db.get_value("Payment Transaction", payment.name, "integration_request")
		self.assertEqual(frappe.db.get_value("Integration Request", ir_name, "status"), "Queued")
		payment.db_set("expires_at", add_to_date(now_datetime(), minutes=-1))
		with patch(FONEPAY_POST, return_value=response({"paymentStatus": "failed"})) as post:
			self.assertEqual(pay_tx.get_status(payment.name)["status"], "Expired")
		post.assert_called_once()
		self.assertEqual(frappe.db.get_value("Integration Request", ir_name, "status"), "Cancelled")

		frappe.set_user("Guest")
		self.assertRaises(frappe.PermissionError, pay_tx.get_status, payment.name)

	def test_expired_qr_is_polled_before_it_expires(self):
		late = issued_payment()
		late.db_set("expires_at", add_to_date(now_datetime(), minutes=-1))
		with patch(FONEPAY_POST, return_value=PAID):
			self.assertEqual(pay_tx.get_status(late.name)["status"], "Paid")

		unknown = issued_payment()
		unknown.db_set("expires_at", add_to_date(now_datetime(), minutes=-1))
		with patch(FONEPAY_POST, side_effect=requests.Timeout("timed out")):
			self.assertRaises(GatewayError, unknown.refresh_status)
		self.assertEqual(
			frappe.db.get_value("Payment Transaction", unknown.name, "status"), "Verification Pending"
		)


class TestPaymentRequestWorkflow(PaymentsTestCase):
	def test_full_payment_request_lifecycle_on_sales_invoice(self):
		invoice = make_invoice(1500)
		pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=True)
		self.assertEqual(pr.status, "Requested")
		self.assertIn("/qr_checkout?", pr.payment_url)

		state = payment_request.get_payment_request_state(pr.name)
		self.assertTrue(state["show_generate_qr"])
		self.assertFalse(state["show_view_qr"])

		with patch(FONEPAY_POST, return_value=ISSUED) as post:
			qr = payment_request.generate_payment_qr(pr.name)
		sent_body = post.call_args.kwargs["json"]
		self.assertEqual(qr["provider_reference"], f"{invoice.name}-1")
		self.assertEqual(sent_body["prn"], qr["provider_reference"])
		self.assertEqual(sent_body["remarks1"], alphanumeric(invoice.name))
		self.assertEqual(sent_body["remarks2"], alphanumeric(pr.name))
		self.assertTrue(qr["svg"].startswith("<svg"))

		with patch(FONEPAY_POST, return_value=ISSUED) as post:
			reused = payment_request.generate_payment_qr(pr.name)
		post.assert_not_called()
		self.assertEqual(reused["name"], qr["name"])

		with patch(
			FONEPAY_POST,
			return_value=response({"paymentStatus": "success", "fonepayTraceId": "FP-INV-9"}),
		):
			refreshed = payment_request.refresh_payment_status(pr.name)

		pr.reload()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(flt(pr.outstanding_amount), 0)
		self.assertFalse(refreshed["show_generate_qr"])
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)

		pe_name = frappe.db.get_value("Payment Transaction", qr["name"], "payment_entry")
		ir_name = frappe.db.get_value("Payment Transaction", qr["name"], "integration_request")
		self.assertEqual(
			frappe.db.get_value(
				"Integration Request",
				ir_name,
				["status", "integration_request_service", "reference_doctype", "reference_docname"],
			),
			("Completed", "Fonepay", "Payment Request", pr.name),
		)
		pe = frappe.get_doc("Payment Entry", pe_name)
		expected_ledger = frappe.db.get_value(
			"Payment Gateway Account", pr.payment_gateway_account, "payment_account"
		)
		self.assertEqual(
			(pe.docstatus, pe.mode_of_payment, pe.reference_no, pe.paid_amount, pe.paid_to),
			(1, "Fonepay", "FP-INV-9", 1500, expected_ledger),
		)

		with patch(FONEPAY_POST, return_value=PAID):
			payment_request.refresh_payment_status(pr.name)
		self.assertEqual(
			frappe.db.count("Payment Entry Reference", {"payment_request": pr.name, "docstatus": 1}), 1
		)

	def test_older_payment_entry_is_never_linked(self):
		invoice = make_invoice(1000)
		pr1 = create_payment_request(invoice, payment_gateway=FONEPAY_PG, amount=400, submit=True)
		with patch(FONEPAY_POST, return_value=ISSUED):
			payment_request.generate_payment_qr(pr1.name)
		with patch(FONEPAY_POST, return_value=PAID):
			payment_request.refresh_payment_status(pr1.name)
		older_pe = frappe.db.get_value("Payment Entry Reference", {"payment_request": pr1.name}, "parent")

		pr2 = create_payment_request(invoice, payment_gateway=FONEPAY_PG, amount=600, submit=True)
		with patch(FONEPAY_POST, return_value=ISSUED):
			tx = payment_request.generate_payment_qr(pr2.name)
		# Make ERPNext's settlement create no entry, and point pr2 at the older one.
		frappe.db.set_value("Payment Entry Reference", {"parent": older_pe}, "payment_request", pr2.name)
		errors_before = frappe.db.count("Error Log")
		with (
			patch("erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.set_as_paid"),
			patch(FONEPAY_POST, return_value=PAID),
		):
			pay_tx.get_status(tx["name"])

		self.assertEqual(frappe.db.get_value("Payment Transaction", tx["name"], "status"), "Needs Review")
		self.assertFalse(frappe.db.get_value("Payment Transaction", tx["name"], "payment_entry"))
		self.assertEqual(frappe.db.count("Error Log"), errors_before + 1)

	def test_submit_without_outgoing_email_account_succeeds(self):
		invoice = make_invoice(400)
		pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=False)
		pr.mute_email = 0
		pr.payment_channel = "Email"
		with patch(
			"frappe.email.doctype.email_account.email_account.EmailAccount.find_outgoing",
			return_value=None,
		):
			pr.submit()
		self.assertEqual((pr.docstatus, pr.status), (1, "Requested"))

		pr_other = create_payment_request(make_invoice(300), payment_gateway=FONEPAY_PG, submit=False)
		pr_other.mute_email = 0
		pr_other.payment_channel = "Other"
		with patch.object(type(pr_other), "send_email") as send_email:
			pr_other.submit()
		send_email.assert_not_called()
		self.assertEqual((pr_other.docstatus, pr_other.status), (1, "Requested"))

	def test_sales_order_advance_through_payment_request(self):
		order = make_order(1200)
		pr = create_payment_request(order, payment_gateway=FONEPAY_PG, submit=True)
		with patch(FONEPAY_POST, return_value=ISSUED) as post:
			qr = payment_request.generate_payment_qr(pr.name)
		sent_body = post.call_args.kwargs["json"]
		self.assertEqual(qr["provider_reference"], f"{order.name}-1")
		self.assertEqual(
			(sent_body["remarks1"], sent_body["remarks2"]), (alphanumeric(order.name), alphanumeric(pr.name))
		)

		with patch(FONEPAY_POST, return_value=PAID):
			payment_request.refresh_payment_status(pr.name)

		order.reload()
		self.assertEqual(order.advance_paid, 1200)
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")

	def test_partial_payments_retries_and_realtime_notification(self):
		invoice = make_invoice(1000)
		pr1 = create_payment_request(invoice, payment_gateway=FONEPAY_PG, amount=400, submit=True)
		with patch(FONEPAY_POST, return_value=ISSUED):
			tx1 = payment_request.generate_payment_qr(pr1.name)
		self.assertEqual(tx1["provider_reference"], f"{invoice.name}-1")
		with patch(FONEPAY_POST, return_value=response({"paymentStatus": "success", "fonepayTraceId": "P1"})):
			payment_request.refresh_payment_status(pr1.name)

		invoice.reload()
		self.assertEqual(flt(invoice.outstanding_amount), 600)

		pr2 = create_payment_request(invoice, payment_gateway=FONEPAY_PG, amount=600, submit=True)
		with patch(FONEPAY_POST, return_value=ISSUED):
			tx2 = payment_request.generate_payment_qr(pr2.name)
		self.assertEqual(tx2["provider_reference"], f"{invoice.name}-2")

		frappe.db.set_value(
			"Payment Transaction", tx2["name"], "expires_at", add_to_date(now_datetime(), minutes=-2)
		)
		self.assertTrue(payment_request.get_payment_request_state(pr2.name)["show_retry_payment"])
		with patch(
			"payments_integration.payments_integration.doctype.payment_transaction.payment_transaction.frappe.publish_realtime"
		) as publish:
			with patch(FONEPAY_POST, return_value=ISSUED):
				tx3 = payment_request.retry_payment(pr2.name)
			self.assertEqual(tx3["provider_reference"], f"{invoice.name}-3")
			# The provider was asked first; the QR had run out, so it is Expired, not Cancelled.
			self.assertEqual(frappe.db.get_value("Payment Transaction", tx2["name"], "status"), "Expired")

			with patch(
				FONEPAY_POST, return_value=response({"paymentStatus": "success", "fonepayTraceId": "P2"})
			):
				payment_request.refresh_payment_status(pr2.name)

		invoice.reload()
		self.assertEqual(flt(invoice.outstanding_amount), 0)
		self.assertEqual(frappe.db.get_value("Payment Request", pr2.name, "status"), "Paid")
		calls = [(call.args, call.kwargs) for call in publish.call_args_list]
		self.assertTrue(
			any(
				args[0] == "payment_transaction_update"
				and args[1].get("name") == tx3["name"]
				and args[1].get("status") == "Paid"
				and kw.get("user") == "Administrator"
				and kw.get("after_commit") is True
				for args, kw in calls
			)
		)
		self.assertTrue(
			any(
				args[0] == "payment_transaction_update"
				and args[1].get("status") == "Paid"
				and kw.get("doctype") == "Payment Request"
				and kw.get("docname") == pr2.name
				and kw.get("after_commit") is True
				for args, kw in calls
			)
		)

	def test_permissions_and_signed_checkout_link(self):
		invoice = make_invoice(700)
		pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=True)
		email = "qr.sales@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Sales", "roles": [{"role": "Sales User"}]}
			).insert(ignore_permissions=True)
		frappe.set_user(email)
		self.assertRaises(frappe.PermissionError, payment_request.generate_payment_qr, pr.name)

		frappe.set_user("Guest")
		self.assertRaises(frappe.PermissionError, payment_request.get_payment_request_state, pr.name)
		self.assertRaises(frappe.PermissionError, checkout.get_checkout_status, pr=pr.name, sig="tampered")

		sig = checkout.sign_checkout_token(pr.name)
		frappe.set_user("Administrator")
		with patch(FONEPAY_POST, return_value=ISSUED):
			payment_request.generate_payment_qr(pr.name)
		frappe.set_user("Guest")
		with patch(FONEPAY_POST, return_value=response({"paymentStatus": "pending"})):
			guest_status = checkout.get_checkout_status(pr=pr.name, sig=sig)
		self.assertFalse(guest_status["paid"])
		self.assertEqual(guest_status["amount"], 700)
		self.assertNotIn("secret", json.dumps(guest_status).lower())


class TestNepalPay(PaymentsTestCase):
	def setUp(self):
		self.key, url = make_certificate()
		self.settings = ensure_nepalpay(url)

	def _issue_for_pr(self, amount=250):
		invoice = make_invoice(amount)
		pr = create_payment_request(invoice, payment_gateway=NEPALPAY_PG, submit=True)
		reply = response({"responseCode": "000", "data": {"qrString": "0002NP", "validationTraceId": "VT1"}})
		with patch(NEPALPAY_POST, return_value=reply) as post:
			issued = payment_request.generate_payment_qr(pr.name)
		return pr, frappe.get_doc("Payment Transaction", issued["name"]), post

	def _report(self, *records, code="200", status="SUCCESS"):
		return response({"responseCode": code, "responseStatus": status, "responseBody": list(records)})

	def _record(self, amount=250, debit="000", credit="DEFER", txn="NQR-1"):
		return {
			"nQrTxnId": txn,
			"amount": amount,
			"debitStatus": debit,
			"creditStatus": credit,
			"tranType": "PMT",
		}

	def test_status_check_asks_the_transaction_report_by_validation_trace_id(self):
		pr, tx, _ = self._issue_for_pr(250)
		with patch(NEPALPAY_POST, return_value=self._report(self._record())) as post:
			self.assertEqual(pay_tx.get_status(tx.name)["status"], "Paid")
		url = post.call_args.args[0]
		body = post.call_args.kwargs["json"]
		self.assertTrue(url.endswith("/nQR/v1/merchanttxnreport"))
		self.assertEqual(body["validationTraceId"], "VT1")
		self.assertEqual(body["merchantId"], self.settings.merchant_id)
		self.assertEqual(body["acquirerId"], self.settings.acquirer_id)
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx.name, "transaction_id"), "NQR-1")
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")

	def test_status_check_counts_only_final_payments(self):
		_pr, tx, _ = self._issue_for_pr(250)
		failed = self._record(debit="000", credit="ERR", txn="NQR-F")
		with patch(NEPALPAY_POST, return_value=self._report(failed)):
			self.assertEqual(pay_tx.get_status(tx.name)["status"], "Pending")
		with patch(NEPALPAY_POST, return_value=self._report()):
			self.assertEqual(pay_tx.get_status(tx.name)["status"], "Pending")
		# A failed attempt followed by a paid one on the same QR.
		with patch(NEPALPAY_POST, return_value=self._report(failed, self._record(credit="000", txn="NQR-2"))):
			self.assertEqual(pay_tx.get_status(tx.name)["status"], "Paid")

	def test_qr_paid_twice_is_held_for_review(self):
		_pr, tx, _ = self._issue_for_pr(250)
		twice = self._report(self._record(txn="NQR-A"), self._record(credit="999", txn="NQR-B"))
		with patch(NEPALPAY_POST, return_value=twice):
			self.assertEqual(pay_tx.get_status(tx.name)["status"], "Needs Review")
		self.assertEqual(
			frappe.db.get_value("Payment Transaction", tx.name, "transaction_id"), "NQR-A, NQR-B"
		)

	def test_report_error_keeps_the_qr_open(self):
		_pr, tx, _ = self._issue_for_pr(250)
		with patch(NEPALPAY_POST, return_value=self._report(code="E999", status="FAILED")):
			self.assertEqual(pay_tx.get_status(tx.name)["status"], "Verification Pending")

	def _callback(self, credentials, payload, scheme="Basic"):
		header = f"{scheme} " + base64.b64encode(credentials.encode()).decode()
		frappe.local.form_dict = frappe._dict(payload)
		frappe.local.nepalpay_authorization = None
		try:
			with patch("frappe.get_request_header", return_value=header):
				resp = nepalpay.confirm_payment()
		finally:
			frappe.local.nepalpay_authorization = None
		return resp.get_json()

	def test_webhook_signing_basic_auth_settlement_and_idempotency(self):
		from frappe.auth import validate_auth
		from werkzeug.wrappers import Request

		pr, tx, post = self._issue_for_pr()
		req_body = post.call_args.kwargs["json"]
		verify(
			self.key,
			req_body["token"],
			"00000001",
			"M001",
			"5732",
			nepalpay.NPR,
			"250",
			tx.provider_reference,
			"U1",
			separator=", ",
		)
		self.assertEqual(tx.gateway_reference, "VT1")

		header = "Basic " + base64.b64encode(b"nchl:callback-secret").decode()
		payload = {
			"merchantBillNo": tx.provider_reference,
			"status": "SUCCESS",
			"txnAmount": "250.00",
			"paymentRef": "NP-HTTP-1",
			"txnDate": "2026-11-24 10:00:00",
		}
		req = Request.from_values(
			path="/api/method/payments_integration.gateways.nepalpay.confirm_payment",
			method="POST",
			headers={"Authorization": header},
			json=payload,
			environ_base={"REMOTE_ADDR": "127.0.0.1"},
		)
		prev_request = getattr(frappe.local, "request", None)
		prev_ip = getattr(frappe.local, "request_ip", None)
		prev_user = frappe.session.user
		prev_form_dict = frappe.local.form_dict
		try:
			frappe.local.request = req
			frappe.local.request_ip = "127.0.0.1"
			frappe.local.form_dict = frappe._dict(payload)
			frappe.local.nepalpay_authorization = None
			nepalpay.preserve_webhook_auth()
			self.assertNotIn("HTTP_AUTHORIZATION", req.environ)
			validate_auth()
			# The notice is settled only after NCHL's transaction report confirms it.
			with patch(NEPALPAY_POST, return_value=self._report(self._record(txn="NP-HTTP-1"))) as report:
				resp = nepalpay.confirm_payment()
			self.assertTrue(report.call_args.args[0].endswith(nepalpay.REPORT_PATH))
		finally:
			frappe.local.request = prev_request
			frappe.local.request_ip = prev_ip
			frappe.local.form_dict = prev_form_dict
			frappe.local.nepalpay_authorization = None
			frappe.set_user(prev_user)

		body = resp.get_json()
		self.assertEqual(body["status"], "SUCCESS")
		verify(
			self.key,
			body["signature"],
			"2026-11-24 10:00:00",
			"SUCCESS",
			"Payment received",
			tx.provider_reference,
			"NP-HTTP-1",
		)
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx.name, "status"), "Paid")
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")

		dup = self._callback("nchl:callback-secret", payload)
		self.assertEqual(dup["status"], "SUCCESS")
		self.assertEqual(
			frappe.db.count("Payment Entry Reference", {"payment_request": pr.name, "docstatus": 1}), 1
		)

	def test_callback_validation_and_edge_outcomes(self):
		_pr, tx, _ = self._issue_for_pr(250)
		self.assertRaises(
			frappe.AuthenticationError,
			self._callback,
			"nchl:wrong",
			{"merchantBillNo": tx.provider_reference},
		)
		self.assertRaises(
			frappe.AuthenticationError,
			self._callback,
			"nchl:callback-secret",
			{"merchantBillNo": {"$ne": ""}},
		)

		mismatch = self._callback(
			"nchl:callback-secret",
			{
				"merchantBillNo": tx.provider_reference,
				"status": "SUCCESS",
				"txnAmount": "25.00",
				"paymentRef": "NP-78",
			},
		)
		self.assertEqual(mismatch["status"], "FAILED")
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx.name, "status"), "Pending")

		pr2, tx2, _ = self._issue_for_pr(250)
		tx2.db_set("status", "Expired")
		with patch(NEPALPAY_POST, return_value=self._report(self._record(txn="NP-LATE"))):
			late = self._callback(
				"nchl:callback-secret",
				{
					"merchantBillNo": tx2.provider_reference,
					"status": "SUCCESS",
					"txnAmount": "250.00",
					"paymentRef": "NP-LATE",
					"txnDate": "2026-11-25 10:00:00",
				},
			)
		self.assertEqual(late["status"], "SUCCESS")
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx2.name, "status"), "Paid")
		self.assertEqual(frappe.db.get_value("Payment Request", pr2.name, "status"), "Paid")

		_pr3, tx3, _ = self._issue_for_pr(250)
		tx3.db_set("status", "Cancelled")
		with patch(NEPALPAY_POST, return_value=self._report(self._record(txn="NP-C"))):
			can_cb = self._callback(
				"nchl:callback-secret",
				{
					"merchantBillNo": tx3.provider_reference,
					"status": "SUCCESS",
					"txnAmount": "250.00",
					"paymentRef": "NP-C",
				},
			)
		# A cancelled QR paid late still settles its Payment Request when the amount matches.
		self.assertEqual(can_cb["status"], "SUCCESS")
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx3.name, "status"), "Paid")

		# FAILED and PENDING are acknowledged and change nothing: the customer may pay the QR again.
		_pr4, tx4, _ = self._issue_for_pr(250)
		for status in ("FAILED", "PENDING"):
			with patch(NEPALPAY_POST) as report:
				reply = self._callback(
					"nchl:callback-secret",
					{"merchantBillNo": tx4.provider_reference, "status": status, "txnDate": "2026-11-25"},
					scheme="basic",
				)
			report.assert_not_called()
			self.assertEqual(reply["status"], "SUCCESS")
			self.assertEqual(reply["message"], f"Payment {status.lower()} notice received")
			self.assertEqual(frappe.db.get_value("Payment Transaction", tx4.name, "status"), "Pending")

		self.settings.db_set("enabled", 0)
		self.assertRaises(
			frappe.AuthenticationError,
			self._callback,
			"nchl:callback-secret",
			{"merchantBillNo": tx4.provider_reference, "status": "SUCCESS", "txnAmount": "250.00"},
		)

	def test_notice_is_found_by_trace_id_and_verified_before_settling(self):
		pr, tx, _ = self._issue_for_pr(250)
		tx.db_set("gateway_reference", "VT-NA-1")
		# NCHL's own sample sends merchantBillNo "NA"; validationTraceId identifies the QR.
		payload = {
			"merchantBillNo": "NA",
			"validationTraceId": "VT-NA-1",
			"status": "SUCCESS",
			"txnAmount": 250,
			"paymentRef": "NP-NA-1",
			"txnDate": "2026-12-15 10:00:00",
		}
		with patch(NEPALPAY_POST, return_value=self._report()):
			reply = self._callback("nchl:callback-secret", payload)
		self.assertEqual(reply["message"], "Payment notice received, verification pending")
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx.name, "status"), "Pending")
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Requested")

		with patch(NEPALPAY_POST, return_value=self._report(self._record(txn="NP-NA-1"))):
			reply = self._callback("nchl:callback-secret", payload)
		self.assertEqual(reply["message"], "Payment received")
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx.name, "status"), "Paid")
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")

	def test_documented_confirmation_address_is_served(self):
		from werkzeug.wrappers import Request

		self.assertTrue(nepalpay.ConfirmPaymentPage("nepalpay/confirm-payment").can_render())
		self.assertFalse(nepalpay.ConfirmPaymentPage("nepalpay/other").can_render())
		self.assertIn("/nepalpay/confirm-payment", nepalpay.WEBHOOK_PATHS)

		_pr, tx, _ = self._issue_for_pr(250)
		prev_request = getattr(frappe.local, "request", None)
		prev_ip = getattr(frappe.local, "request_ip", None)
		prev_form_dict = frappe.local.form_dict
		frappe.local.request_ip = "127.0.0.1"
		try:
			for method, status in (("GET", 405), ("POST", 401)):
				frappe.local.request = Request.from_values(path="/nepalpay/confirm-payment", method=method)
				frappe.local.form_dict = frappe._dict(merchantBillNo=tx.provider_reference, status="SUCCESS")
				with patch("frappe.get_request_header", return_value="Basic bm9wZTpub3Bl"):
					page = nepalpay.ConfirmPaymentPage("nepalpay/confirm-payment")
					self.assertEqual(page.render().status_code, status)
		finally:
			frappe.local.request = prev_request
			frappe.local.request_ip = prev_ip
			frappe.local.form_dict = prev_form_dict
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx.name, "status"), "Pending")


class TestPOS(PaymentsTestCase):
	def _pos_invoice(self, reference_no, amount):
		invoice = make_invoice(amount)
		row = {"mode_of_payment": "Fonepay", "amount": amount}
		if reference_no is not None:
			row["reference_no"] = reference_no
		invoice.append("payments", row)
		return invoice

	def test_pos_till_flow_and_boot_modes(self):
		from payments_integration.point_of_sale import boot_session, start_payment

		bootinfo = frappe._dict()
		boot_session(bootinfo)
		self.assertIn("Fonepay", bootinfo.qr_payment_modes)
		self.assertNotIn("Cash", bootinfo.qr_payment_modes)

		frappe.set_user("Guest")
		guest_boot = frappe._dict()
		boot_session(guest_boot)
		self.assertNotIn("qr_payment_modes", guest_boot)
		frappe.set_user("Administrator")

		with patch(FONEPAY_POST, return_value=ISSUED):
			qr = start_payment("Fonepay", 500)
		self.assertTrue(qr["svg"].startswith("<svg"))
		with patch(FONEPAY_POST, return_value=PAID):
			paid = pay_tx.get_status(qr["name"])
		self.assertIsNone(paid["payment_entry"])

		invoice = self._pos_invoice(paid["name"], 500)
		pay_tx.link_invoice_payments(invoice)
		self.assertEqual(
			frappe.db.get_value("Payment Transaction", paid["name"], "reference_name"), invoice.name
		)
		pay_tx.unlink_invoice_payments(invoice)
		self.assertIsNone(frappe.db.get_value("Payment Transaction", paid["name"], "reference_name"))

	def test_pos_requires_matching_paid_qr(self):
		pending = issued_payment(500)
		self.assertRaises(
			frappe.ValidationError, pay_tx.link_invoice_payments, self._pos_invoice(pending.name, 500)
		)
		short_paid = issued_payment(100)
		with patch(FONEPAY_POST, return_value=PAID):
			pay_tx.get_status(short_paid.name)
		self.assertRaises(
			frappe.ValidationError, pay_tx.link_invoice_payments, self._pos_invoice(short_paid.name, 500)
		)
		self.assertRaises(frappe.ValidationError, pay_tx.link_invoice_payments, self._pos_invoice(None, 500))

		# Reject Payment Transaction already settled by a Payment Entry or mismatched currency.
		already_settled = issued_payment(100)
		with patch(FONEPAY_POST, return_value=PAID):
			pay_tx.get_status(already_settled.name)
		already_settled.db_set("payment_entry", "ACC-PAY-TEST-0001")
		self.assertRaises(
			frappe.ValidationError, pay_tx.link_invoice_payments, self._pos_invoice(already_settled.name, 100)
		)
		already_settled.db_set({"payment_entry": None, "currency": "USD"})
		self.assertRaises(
			frappe.ValidationError, pay_tx.link_invoice_payments, self._pos_invoice(already_settled.name, 100)
		)


class TestTampering(PaymentsTestCase):
	def _cashier(self):
		email = "qr.cashier@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Cashier",
					"roles": [{"role": "Sales User"}],
				}
			).insert(ignore_permissions=True)
		return email

	def test_payment_transaction_integrity_and_single_use(self):
		frappe.set_user(self._cashier())
		payment = frappe.get_doc(
			{
				"doctype": "Payment Transaction",
				"provider": "Fonepay",
				"mode_of_payment": "Fonepay",
				"amount": 500,
				"currency": "NPR",
				"status": "Paid",
				"transaction_id": "FORGED",
			}
		).insert()
		self.assertEqual((payment.status, payment.transaction_id), ("Created", None))

		frappe.set_user("Administrator")
		issued = issued_payment(500)
		for field, value in (
			("status", "Paid"),
			("amount", 5000),
			("reference_name", "X"),
			("transaction_id", "T"),
		):
			doc = frappe.get_doc("Payment Transaction", issued.name)
			doc.set(field, value)
			self.assertRaises(frappe.ValidationError, doc.save)

		with patch(FONEPAY_POST, return_value=PAID):
			pay_tx.get_status(issued.name)
		first, second = make_invoice(500), make_invoice(500)
		for invoice in (first, second):
			invoice.append(
				"payments", {"mode_of_payment": "Fonepay", "amount": 500, "reference_no": issued.name}
			)
		pay_tx.link_invoice_payments(first)
		self.assertRaises(frappe.ValidationError, pay_tx.link_invoice_payments, second)

	def test_other_cashier_cannot_read_or_poll_qr_payment(self):
		from payments_integration.point_of_sale import start_payment

		payment = issued_payment(500)
		frappe.set_user(self._cashier())
		self.assertRaises(frappe.PermissionError, pay_tx.get_status, payment.name)
		self.assertRaises(frappe.PermissionError, pay_tx.get_display, payment.name)
		self.assertRaises(frappe.PermissionError, pay_tx.cancel, payment.name)

		with patch(FONEPAY_POST, return_value=ISSUED):
			own = start_payment("Fonepay", 200)
		self.assertEqual(pay_tx.get_display(own["name"])["name"], own["name"])
		with patch(FONEPAY_POST, return_value=PAID):
			self.assertEqual(pay_tx.get_status(own["name"])["status"], "Paid")

	def test_cancel_asks_the_provider_first(self):
		paid_late = issued_payment()
		with patch(FONEPAY_POST, return_value=PAID):
			self.assertEqual(pay_tx.cancel(paid_late.name)["status"], "Paid")

		unpaid = issued_payment()
		with patch(FONEPAY_POST, return_value=response({"paymentStatus": "pending"})):
			self.assertEqual(pay_tx.cancel(unpaid.name)["status"], "Cancelled")

		unreachable = issued_payment()
		with patch(FONEPAY_POST, side_effect=requests.Timeout("timed out")):
			self.assertEqual(pay_tx.cancel(unreachable.name)["status"], "Verification Pending")
		# Still open: the listener asks the provider again at its next due check (the expiry).
		self.assertTrue(frappe.db.get_value("Payment Transaction", unreachable.name, "next_check_at"))
		with patch(FONEPAY_POST, return_value=PAID):
			frappe.get_doc("Payment Transaction", unreachable.name).run_due_check()
		self.assertEqual(frappe.db.get_value("Payment Transaction", unreachable.name, "status"), "Paid")

	def test_status_transition_guards_fallback_ref_and_unique_pos_refs(self):
		from payments_integration.gateways.base import PaymentStatus

		# Expired refresh_status, GatewayError, and cancel must never overwrite Paid.
		paid_tx = issued_payment(150)
		with patch(FONEPAY_POST, return_value=PAID):
			pay_tx.get_status(paid_tx.name)
		paid_tx.reload()
		paid_tx.db_set("expires_at", add_to_date(now_datetime(), minutes=-5))
		paid_tx.refresh_status()
		pay_tx.cancel(paid_tx.name)
		paid_tx.reload()
		self.assertEqual(paid_tx.status, "Paid")

		# Unlinked POS payments get distinct provider_reference values and retry on UniqueValidationError.
		with patch(FONEPAY_POST, return_value=ISSUED):
			pos1 = pay_tx.new_payment("Fonepay", 50, "NPR", company())
			pos2 = pay_tx.new_payment("Fonepay", 50, "NPR", company())
		self.assertNotEqual(pos1.provider_reference, pos2.provider_reference)

		# Payment Request settlement succeeds when the gateway omits transaction_id.
		invoice = make_invoice(220)
		pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=True)
		with patch(FONEPAY_POST, return_value=ISSUED):
			pr_tx_dict = payment_request.generate_payment_qr(pr.name)
		pr_tx = frappe.get_doc("Payment Transaction", pr_tx_dict["name"])
		pr_tx.apply_status(PaymentStatus(status="Paid", transaction_id=None, amount=220, raw={}))
		pr_tx.reload()
		self.assertEqual(frappe.db.get_value("Payment Entry", pr_tx.payment_entry, "reference_no"), pr.name)


class TestPaymentsAppCoexistence(PaymentsTestCase):
	def _ensure_stripe_gateway(self, name: str = "_Test Stripe Coexist"):
		if not frappe.db.exists("Stripe Settings", name):
			with patch(
				"payments.payment_gateways.doctype.stripe_settings.stripe_settings.StripeSettings.validate_stripe_credentails"
			):
				frappe.get_doc(
					{
						"doctype": "Stripe Settings",
						"gateway_name": name,
						"publishable_key": "pk_test_123",
						"secret_key": "sk_test_123",
					}
				).insert(ignore_permissions=True)
		pg = f"Stripe-{name}"
		if not frappe.db.exists("Payment Gateway Account", {"payment_gateway": pg, "company": company()}):
			from payments_integration.tests.utils import bank_ledger

			frappe.get_doc(
				{
					"doctype": "Payment Gateway Account",
					"payment_gateway": pg,
					"payment_account": bank_ledger(company(), "_Test Stripe Bank"),
					"company": company(),
					"is_default": 0,
					"payment_channel": "Email",
				}
			).insert(ignore_permissions=True)
		return pg

	def test_coexists_with_stripe_payment_gateway_without_collision(self):
		from payments_integration.tests.utils import bank_ledger

		stripe_pg = self._ensure_stripe_gateway()
		_key, cert_url = make_certificate()
		ensure_nepalpay(cert_url)
		np_pga_name = frappe.db.get_value(
			"Payment Gateway Account", {"payment_gateway": NEPALPAY_PG, "company": company()}, "name"
		)
		if not np_pga_name:
			np_pga_name = (
				frappe.get_doc(
					{
						"doctype": "Payment Gateway Account",
						"payment_gateway": NEPALPAY_PG,
						"payment_account": bank_ledger(company(), "_Test NP Switch Bank"),
						"company": company(),
						"is_default": 0,
						"payment_channel": "Email",
					}
				)
				.insert(ignore_permissions=True)
				.name
			)
		invoice = make_invoice(450)
		draft_pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=False)
		self.assertEqual(draft_pr.mode_of_payment, "Fonepay")
		draft_pr.payment_gateway_account = np_pga_name
		draft_pr.payment_gateway = NEPALPAY_PG
		draft_pr.save()
		self.assertEqual(draft_pr.mode_of_payment, "NepalPay")
		draft_pr.payment_gateway = stripe_pg
		draft_pr.payment_gateway_account = frappe.db.get_value(
			"Payment Gateway Account", {"payment_gateway": stripe_pg, "company": company()}, "name"
		)
		draft_pr.save()
		self.assertFalse(draft_pr.mode_of_payment)
		with patch(
			"payments.payment_gateways.doctype.stripe_settings.stripe_settings.StripeSettings.get_payment_url",
			return_value="https://stripe.example.test/checkout",
		):
			draft_pr.submit()
		stripe_pr = draft_pr

		self.assertEqual(stripe_pr.payment_url, "https://stripe.example.test/checkout")
		self.assertEqual(payment_request.resolve_pr_gateway(stripe_pr), (None, None, None))
		state = payment_request.get_payment_request_state(stripe_pr.name)
		self.assertIsNone(state["provider"])
		self.assertFalse(state["show_generate_qr"])
		self.assertRaises(frappe.ValidationError, payment_request.generate_payment_qr, stripe_pr.name)

	def test_payments_gateway_controller_and_webform_url_compatibility(self):
		from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
		from payments.overrides.payment_webform import accept as webform_accept
		from payments.utils import get_payment_gateway_controller

		controller = get_payment_gateway_controller(FONEPAY_PG)
		self.assertEqual((controller.doctype, controller.name), ("Fonepay Settings", FONEPAY_NAME))
		controller.validate_transaction_currency("NPR")
		self.assertRaises(frappe.ValidationError, controller.validate_transaction_currency, "USD")

		invoice = make_invoice(320)
		with patch(FONEPAY_POST, return_value=ISSUED):
			url = controller.get_payment_url(
				reference_doctype=invoice.doctype,
				reference_docname=invoice.name,
				amount=320,
				currency="NPR",
				redirect_to="https://evil.example/phish",
			)
		self.assertIn("/qr_checkout?", url)
		unsafe_tx = frappe.get_all(
			"Payment Transaction", filters={"reference_name": invoice.name}, pluck="name", limit=1
		)[0]
		self.assertIsNone(frappe.db.get_value("Payment Transaction", unsafe_tx, "redirect_to"))

		# ERPNext Customer Portal (Shopping Cart) redirect + Guest checkout settles invoice.
		portal_inv = make_invoice(410)
		pga = frappe.db.get_value(
			"Payment Gateway Account", {"payment_gateway": FONEPAY_PG, "company": company()}, "name"
		)
		portal_pr = make_payment_request(
			dt="Sales Invoice",
			dn=portal_inv.name,
			order_type="Shopping Cart",
			submit_doc=1,
			return_doc=1,
			payment_gateway_account=pga,
		)
		self.assertIn("/qr_checkout?pr=", frappe.local.response.get("location") or "")
		portal_sig = portal_pr.payment_url.split("sig=")[1]
		frappe.set_user("Guest")
		with patch(FONEPAY_POST, return_value=ISSUED):
			issued = checkout.issue_checkout_qr(pr=portal_pr.name, sig=portal_sig)
		self.assertTrue(issued["qr_svg"].startswith("<svg"))
		# The page only reads what the server's listener recorded; it never asks the provider.
		with patch(FONEPAY_POST) as post:
			self.assertFalse(checkout.get_checkout_status(pr=portal_pr.name, sig=portal_sig)["paid"])
		post.assert_not_called()
		frappe.set_user("Administrator")
		portal_tx = frappe.get_doc("Payment Transaction", {"payment_request": portal_pr.name})
		portal_tx.record_payment_notice(410)
		with patch(FONEPAY_POST, return_value=PAID):
			portal_tx.run_due_check()
		frappe.set_user("Guest")
		self.assertTrue(checkout.get_checkout_status(pr=portal_pr.name, sig=portal_sig)["paid"])
		portal_inv.reload()
		self.assertEqual(portal_inv.outstanding_amount, 0)
		frappe.set_user("Administrator")

		# Sales Order with make_sales_invoice=1 auto-generates and submits a Sales Invoice on settlement.
		so = make_order(520)
		so_pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			mute_email=1,
			make_sales_invoice=1,
			submit_doc=1,
			return_doc=1,
			payment_gateway_account=pga,
		)
		with patch(FONEPAY_POST, return_value=ISSUED):
			payment_request.generate_payment_qr(so_pr.name)
		with patch(FONEPAY_POST, return_value=PAID):
			payment_request.refresh_payment_status(so_pr.name)
		self.assertEqual(frappe.db.count("Sales Invoice Item", {"sales_order": so.name, "docstatus": 1}), 1)

		# Real PaymentWebForm accept(..., for_payment=True) issues QR and runs on_payment_authorized.
		wf = frappe.get_doc(
			{
				"doctype": "Web Form",
				"title": "_Test QR WebForm",
				"route": "_test-qr-webform-coexist",
				"doc_type": "ToDo",
				"accept_payment": 1,
				"payment_gateway": FONEPAY_PG,
				"amount": 180,
				"currency": "NPR",
				"success_url": "/thank-you",
				"web_form_fields": [
					{
						"fieldname": "description",
						"fieldtype": "Text Editor",
						"label": "Description",
						"reqd": 1,
					}
				],
			}
		).insert(ignore_permissions=True)
		with patch(FONEPAY_POST, return_value=ISSUED):
			wf_url = webform_accept(
				wf.name,
				json.dumps({"doctype": "ToDo", "description": "WebForm test payment"}),
				for_payment=True,
			)
		self.assertIn("/qr_checkout?tx=", wf_url)
		wf_tx_name = wf_url.split("tx=")[1].split("&")[0]
		sig = wf_url.split("sig=")[1]
		with patch(FONEPAY_POST, return_value=response({"paymentStatus": "pending"})):
			status = checkout.get_checkout_status(tx=wf_tx_name, sig=sig)
		self.assertEqual(status["redirect_to"], frappe.utils.get_url("/thank-you"))
		with patch.object(frappe.model.document.Document, "run_method") as run_method:
			frappe.get_doc("Payment Transaction", wf_tx_name).apply_status(
				fonepay.PaymentStatus(status="Paid", transaction_id="WF-1", amount=180, raw={})
			)
		run_method.assert_any_call("on_payment_authorized", "Completed")

	def test_cleanup_payment_gateways_preserves_stripe_and_clears_dangling_links(self):
		from payments_integration.setup.uninstall import _cleanup_custom_fields, _cleanup_payment_gateways

		stripe_pg = self._ensure_stripe_gateway("_Test Stripe Keep")
		unused_pga = ensure_fonepay_gateway_account(
			settings_name="_Test Cleanup Fonepay",
			bank_name="_Test Cleanup Bank",
			is_default=0,
		)
		unused_pg = "Fonepay-_Test Cleanup Fonepay"

		ref_pga = ensure_fonepay_gateway_account(
			settings_name="_Test Ref Fonepay",
			bank_name="_Test Ref Bank",
			is_default=0,
		)
		ref_pg = "Fonepay-_Test Ref Fonepay"
		invoice = make_invoice(210)
		create_payment_request(invoice, payment_gateway=ref_pg, submit=True)

		_cleanup_payment_gateways()

		self.assertFalse(frappe.db.exists("Payment Gateway Account", unused_pga))
		self.assertFalse(frappe.db.exists("Payment Gateway", unused_pg))
		self.assertTrue(frappe.db.exists("Payment Gateway", ref_pg))
		self.assertEqual(
			frappe.db.get_value("Payment Gateway", ref_pg, ["gateway_settings", "gateway_controller"]),
			(None, None),
		)
		self.assertEqual(frappe.db.get_value("Payment Gateway Account", ref_pga, "is_default"), 0)
		self.assertTrue(frappe.db.exists("Payment Gateway", stripe_pg))
		self.assertTrue(frappe.db.exists("Payment Gateway Account", {"payment_gateway": stripe_pg}))

		# Uninstall removes the Mode of Payment custom field (qr_gateway).
		_cleanup_custom_fields()
		self.assertFalse(
			frappe.db.exists("Custom Field", {"dt": "Mode of Payment", "fieldname": "qr_gateway"})
		)

	def test_checkout_page_get_is_readonly_and_guards_tokens_and_types(self):
		from payments_integration.point_of_sale import till_company
		from payments_integration.www.qr_checkout import get_context

		invoice = make_invoice(310)
		pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=True)
		sig = checkout.sign_checkout_token(pr.name, kind="pr")

		frappe.set_user("Guest")
		frappe.local.form_dict = frappe._dict({"pr": pr.name, "sig": sig})
		ctx = frappe._dict()
		with patch(FONEPAY_POST, return_value=ISSUED) as post:
			get_context(ctx)
		post.assert_not_called()
		self.assertTrue(ctx.needs_issue)
		self.assertFalse(ctx.qr_svg)
		self.assertEqual(frappe.db.count("Payment Transaction", {"payment_request": pr.name}), 0)

		tx_kind_sig = checkout.sign_checkout_token(pr.name, kind="tx")
		self.assertRaises(frappe.PermissionError, checkout.issue_checkout_qr, pr=pr.name, sig=tx_kind_sig)
		expired_sig = checkout.sign_checkout_token(pr.name, kind="pr", ttl_seconds=-10)
		self.assertRaises(frappe.PermissionError, checkout.get_checkout_status, pr=pr.name, sig=expired_sig)
		self.assertRaises(
			frappe.PermissionError, checkout.get_checkout_status, pr=pr.name, tx="PTX-1", sig=sig
		)

		with patch(FONEPAY_POST, return_value=ISSUED):
			issued = checkout.issue_checkout_qr(pr=pr.name, sig=sig)
		self.assertTrue(issued["qr_svg"].startswith("<svg"))
		self.assertGreater(issued["remaining_seconds"], 0)
		self.assertEqual(frappe.db.count("Payment Transaction", {"payment_request": pr.name}), 1)

		tx_name = frappe.db.get_value("Payment Transaction", {"payment_request": pr.name}, "name")
		frappe.db.set_value("Payment Transaction", tx_name, "status", "Verification Pending")
		frappe.local.form_dict = frappe._dict({"pr": pr.name, "sig": sig})
		ctx2 = frappe._dict()
		get_context(ctx2)
		self.assertFalse(ctx2.needs_issue)
		self.assertTrue(ctx2.qr_svg.startswith("<svg"))
		self.assertGreater(ctx2.remaining_seconds, 0)
		with patch(FONEPAY_POST, return_value=ISSUED) as post:
			reused = checkout.issue_checkout_qr(pr=pr.name, sig=sig)
		post.assert_not_called()
		self.assertTrue(reused["qr_svg"].startswith("<svg"))

		frappe.set_user("Administrator")
		type_errors = (frappe.ValidationError, frappe.FrappeTypeError)
		self.assertRaises(type_errors, payment_request.get_payment_request_state, ["!=", ""])
		self.assertRaises(type_errors, pay_tx.get_status, ["!=", ""])
		self.assertRaises(type_errors, till_company, ["!=", ""])


class TestReceivedPaymentsAreKept(PaymentsTestCase):
	def test_till_payment_on_no_sale_a_day_later_needs_review(self):
		def paid(paid_at, **values):
			payment = issued_payment()
			payment.db_set({"status": "Paid", "paid_at": paid_at, **values})
			return payment

		day_old = add_to_date(now_datetime(), days=-2)
		forgotten = paid(day_old)
		on_a_sale = paid(day_old, reference_doctype="POS Invoice", reference_name="_Test POS Sale")
		just_paid = paid(now_datetime())

		settlement.hold_payments_on_no_sale()
		for payment, expected in ((forgotten, "Needs Review"), (on_a_sale, "Paid"), (just_paid, "Paid")):
			self.assertEqual(frappe.db.get_value("Payment Transaction", payment.name, "status"), expected)

	def _pr_qr(self, amount=300):
		invoice = make_invoice(amount)
		pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=True)
		with patch(FONEPAY_POST, return_value=ISSUED):
			tx = payment_request.generate_payment_qr(pr.name)
		return invoice, pr, tx["name"]

	def test_payment_that_no_longer_matches_its_request_is_held_for_review(self):
		invoice, pr, tx = self._pr_qr(300)
		# ERPNext would record the request's whole outstanding amount, not the 300 paid.
		frappe.db.set_value("Payment Request", pr.name, "outstanding_amount", 500)
		with patch(FONEPAY_POST, return_value=PAID):
			self.assertEqual(pay_tx.get_status(tx)["status"], "Needs Review")
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx, "transaction_id"), "17404")
		self.assertFalse(frappe.db.exists("Payment Entry Reference", {"payment_request": pr.name}))
		invoice.reload()
		self.assertEqual(flt(invoice.outstanding_amount), 300)
		self.assertTrue(frappe.db.exists("Comment", {"reference_name": tx, "comment_type": "Comment"}))

		# Held payments are no longer open, so the listener leaves them alone.
		self.assertNotIn(tx, [row.name for row in qr_listener._watched_transactions()])

	def test_retry_records_a_qr_paid_in_its_last_seconds(self):
		_invoice, pr, tx = self._pr_qr(300)
		with patch(FONEPAY_POST, return_value=PAID):
			shown = payment_request.retry_payment(pr.name)
		self.assertEqual(shown["name"], tx)
		self.assertEqual(shown["status"], "Paid")
		self.assertEqual(frappe.db.count("Payment Transaction", {"payment_request": pr.name}), 1)
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")

	def test_retry_keeps_the_old_qr_open_when_the_provider_cannot_be_reached(self):
		_invoice, pr, tx = self._pr_qr(300)
		with patch(FONEPAY_POST, side_effect=[requests.Timeout("timed out"), ISSUED]):
			new = payment_request.retry_payment(pr.name)
		self.assertNotEqual(new["name"], tx)
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx, "status"), "Verification Pending")

	def test_cancelling_the_request_asks_the_provider_first(self):
		_invoice, pr, tx = self._pr_qr(300)
		pr.reload()
		with patch(FONEPAY_POST, return_value=response({"paymentStatus": "pending"})):
			pr.cancel()
		self.assertEqual(frappe.db.get_value("Payment Transaction", tx, "status"), "Cancelled")
