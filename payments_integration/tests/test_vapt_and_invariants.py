import base64
import json
import math
from pathlib import Path
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.utils import add_to_date, now_datetime

from payments_integration import checkout, payment_request, point_of_sale
from payments_integration.gateways import nepalpay
from payments_integration.gateways.base import PaymentStatus
from payments_integration.payments_integration.doctype.payment_transaction import (
	payment_transaction as pay_tx,
)
from payments_integration.tests.utils import (
	FONEPAY_PG,
	PaymentsTestCase,
	company,
	create_payment_request,
	make_invoice,
)

FONEPAY_POST = "payments_integration.gateways.base.requests.post"
ISSUED_QR = {
	"success": True,
	"qrMessage": "000201010212testqr",
	"thirdpartyQrWebSocketUrl": "wss://ws.example.test/qr/session-1",
}


def _mock_response(payload, status=200):
	mock = MagicMock(ok=status < 400, status_code=status, text=str(payload))
	mock.json.return_value = payload
	if status >= 400:
		mock.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
	return mock


class TestNonPaidInvariants(PaymentsTestCase):
	"""Verify that non-paid, malformed, or tampered gateway states never settle or mark Paid."""

	def _issue_pr_tx(self, amount=100):
		invoice = make_invoice(amount)
		pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=True)
		with patch(FONEPAY_POST, return_value=_mock_response(ISSUED_QR)):
			qr = payment_request.generate_payment_qr(pr.name)
		tx = frappe.get_doc("Payment Transaction", qr["name"])
		return invoice, pr, tx

	def test_non_paid_gateway_responses_never_settle(self):
		non_paid_payloads = (
			{"paymentStatus": "failed"},
			{"paymentStatus": "pending"},
			{"paymentStatus": "initiated"},
			{"paymentStatus": ""},
			{"paymentStatus": None},
			{},
		)
		for payload in non_paid_payloads:
			_inv, pr, tx = self._issue_pr_tx(100)
			with patch(FONEPAY_POST, return_value=_mock_response(payload)):
				state = pay_tx.get_status(tx.name)
			tx.reload()
			pr.reload()
			self.assertEqual(state["status"], "Pending", payload)
			self.assertEqual(tx.status, "Pending", payload)
			self.assertIsNone(tx.payment_entry, payload)
			self.assertIsNone(tx.paid_at, payload)
			self.assertEqual(pr.status, "Requested", payload)
			self.assertEqual(frappe.db.count("Payment Entry Reference", {"payment_request": pr.name}), 0)

	def test_gateway_errors_and_timeouts_preserve_non_paid_state(self):
		_inv, pr, tx = self._issue_pr_tx(100)
		with patch(FONEPAY_POST, side_effect=requests.Timeout("timeout")):
			state = pay_tx.get_status(tx.name)
		tx.reload()
		pr.reload()
		self.assertEqual(state["status"], "Verification Pending")
		self.assertEqual(tx.status, "Verification Pending")
		self.assertIsNone(tx.payment_entry)
		self.assertEqual(pr.status, "Requested")

		_inv2, pr2, tx2 = self._issue_pr_tx(100)
		with patch(FONEPAY_POST, return_value=_mock_response({"error": "upstream"}, status=502)):
			state2 = pay_tx.get_status(tx2.name)
		tx2.reload()
		pr2.reload()
		self.assertEqual(state2["status"], "Verification Pending")
		self.assertIsNone(tx2.payment_entry)
		self.assertEqual(pr2.status, "Requested")

		_inv3, pr3, tx3 = self._issue_pr_tx(100)
		bad_json = MagicMock(ok=True, status_code=200, text="<html>Bad Gateway</html>")
		bad_json.json.side_effect = ValueError("No JSON object could be decoded")
		with patch(FONEPAY_POST, return_value=bad_json):
			state3 = pay_tx.get_status(tx3.name)
		tx3.reload()
		pr3.reload()
		self.assertEqual(state3["status"], "Verification Pending")
		self.assertIsNone(tx3.payment_entry)
		self.assertEqual(pr3.status, "Requested")

	def test_wrong_amount_or_currency_is_held_for_review_not_paid(self):
		_inv, pr, tx = self._issue_pr_tx(250)
		# Fonepay's payment notice says 100 was paid on a QR code for 250.
		tx.record_payment_notice(100)
		partial_payload = {"paymentStatus": "success", "fonepayTraceId": "TRACE-SHORT"}
		with patch(FONEPAY_POST, return_value=_mock_response(partial_payload)):
			tx.run_due_check()
		tx.reload()
		pr.reload()
		self.assertEqual(tx.status, "Needs Review")
		self.assertEqual(tx.transaction_id, "TRACE-SHORT")
		self.assertIsNone(tx.payment_entry)
		self.assertEqual(pr.status, "Requested")

		# Mismatched currency between Payment Request and Payment Transaction is also held, never Paid.
		_inv4, _pr4, tx4 = self._issue_pr_tx(100)
		tx4.db_set("currency", "USD")
		tx4.apply_status(PaymentStatus(status="Paid", transaction_id="CURR-MISMATCH", amount=100, raw={}))
		tx4.reload()
		self.assertEqual(tx4.status, "Needs Review")
		self.assertIsNone(tx4.payment_entry)

	def test_invalid_amounts_and_nan_inf_rejected(self):
		for bad_amount in (0, -10, float("nan"), float("inf"), float("-inf")):
			self.assertRaises(
				frappe.ValidationError,
				pay_tx.new_payment,
				"Fonepay",
				bad_amount,
				"NPR",
				company(),
			)

	def test_pos_blocks_every_non_paid_or_tampered_transaction_state(self):
		for target_status in ("Created", "Pending", "Verification Pending", "Failed", "Expired", "Cancelled"):
			with patch(FONEPAY_POST, return_value=_mock_response(ISSUED_QR)):
				tx = pay_tx.new_payment("Fonepay", 100, "NPR", company())
			tx.db_set("status", target_status)
			inv = make_invoice(100)
			inv.append("payments", {"mode_of_payment": "Fonepay", "amount": 100, "reference_no": tx.name})
			self.assertRaises(frappe.ValidationError, pay_tx.link_invoice_payments, inv)

	def test_double_settlement_replay_creates_single_payment_entry(self):
		_inv, pr, tx = self._issue_pr_tx(300)
		res = PaymentStatus(status="Paid", transaction_id="ONCE-1", amount=300, raw={"ok": True})
		tx.apply_status(res)
		tx.apply_status(res)
		tx.reload()
		self.assertEqual(tx.status, "Paid")
		self.assertTrue(tx.payment_entry)
		self.assertEqual(
			frappe.db.count("Payment Entry Reference", {"payment_request": pr.name, "docstatus": 1}), 1
		)

	def test_unlink_guards_ignore_unsaved_or_empty_document_names(self):
		_inv, _pr, tx = self._issue_pr_tx(100)
		tx.apply_status(PaymentStatus(status="Paid", transaction_id="KEEP-1", amount=100, raw={}))
		tx.reload()
		kept_pe = tx.payment_entry
		self.assertTrue(kept_pe)
		pay_tx.unlink_payment_entry(frappe._dict({"name": None}))
		pay_tx.unlink_invoice_payments(frappe._dict({"name": None, "payments": []}))
		tx.reload()
		self.assertEqual(tx.payment_entry, kept_pe)


class TestVAPTSecurity(PaymentsTestCase):
	"""Verify authentication, authorization, HMAC links, type confusion, and contract invariants."""

	def _limited_user(self, email="vapt.sales@example.com"):
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Limited",
					"roles": [{"role": "Sales User"}],
				}
			).insert(ignore_permissions=True)
		return email

	def test_guest_blocked_from_authenticated_payment_endpoints(self):
		frappe.set_user("Guest")
		for fn, kwargs in (
			(point_of_sale.start_payment, {"mode_of_payment": "Fonepay", "amount": 100}),
			(pay_tx.get_status, {"name": "PTX-ANY"}),
			(pay_tx.get_display, {"name": "PTX-ANY"}),
			(pay_tx.cancel, {"name": "PTX-ANY"}),
			(payment_request.generate_payment_qr, {"payment_request": "PR-ANY"}),
			(payment_request.retry_payment, {"payment_request": "PR-ANY"}),
			(payment_request.refresh_payment_status, {"payment_request": "PR-ANY"}),
			(payment_request.get_payment_request_state, {"payment_request": "PR-ANY"}),
		):
			self.assertRaises(frappe.PermissionError, fn, **kwargs)

	def test_type_confusion_payloads_rejected_at_whitelisted_boundaries(self):
		type_errors = (frappe.ValidationError, frappe.FrappeTypeError)
		for bad_value in (["!=", ""], {"like": "%"}, 123, "   "):
			self.assertRaises(type_errors, pay_tx.get_status, bad_value)
			self.assertRaises(type_errors, pay_tx.get_display, bad_value)
			self.assertRaises(type_errors, pay_tx.cancel, bad_value)
			self.assertRaises(type_errors, payment_request.get_payment_request_state, bad_value)
			self.assertRaises(type_errors, payment_request.generate_payment_qr, bad_value)
			self.assertRaises(type_errors, payment_request.retry_payment, bad_value)
			self.assertRaises(type_errors, payment_request.refresh_payment_status, bad_value)
			self.assertRaises(type_errors, point_of_sale.start_payment, bad_value, 100)

		self.assertRaises(
			type_errors,
			point_of_sale.start_payment,
			"Fonepay",
			100,
			remarks={"$ne": ""},
		)
		self.assertRaises(
			type_errors,
			point_of_sale.start_payment,
			"Fonepay",
			100,
			pos_profile=["!=", ""],
		)

	def test_safe_redirect_url_blocks_open_redirects_and_control_chars(self):
		for malicious in (
			"//evil.com",
			"/\\evil.com",
			"/orders\\..\\admin",
			"https://evil.com/phish",
			"https://allowed@evil.com/path",
			"javascript:alert(1)",
			"data:text/html,<script>alert(1)</script>",
			"/ok\r\nLocation: https://evil.com",
			"relative-without-slash",
			None,
			123,
		):
			self.assertIsNone(checkout.safe_redirect_url(malicious), repr(malicious))

		self.assertEqual(checkout.safe_redirect_url("/orders/123?ok=1"), "/orders/123?ok=1")

	def test_checkout_hmac_token_forgeries_and_replays_rejected(self):
		invoice = make_invoice(180)
		pr = create_payment_request(invoice, payment_gateway=FONEPAY_PG, submit=True)
		valid_pr_sig = checkout.sign_checkout_token(pr.name, kind="pr")

		# Both pr and tx supplied simultaneously -> rejected.
		self.assertRaises(
			frappe.PermissionError,
			checkout.verify_checkout_request,
			pr.name,
			"PTX-OTHER",
			valid_pr_sig,
		)
		# Kind swap, tampered target, forged sig, expired sig, type confusion.
		expired_pr_sig = checkout.sign_checkout_token(pr.name, kind="pr", ttl_seconds=-5)
		self.assertRaises(
			frappe.PermissionError,
			checkout.get_checkout_status,
			pr=pr.name,
			sig=expired_pr_sig,
		)
		self.assertRaises(
			frappe.PermissionError,
			checkout.get_checkout_status,
			pr=None,
			tx=pr.name,
			sig=valid_pr_sig,
		)
		self.assertRaises(
			frappe.PermissionError,
			checkout.get_checkout_status,
			pr="OTHER-PR",
			sig=valid_pr_sig,
		)
		self.assertRaises(
			frappe.PermissionError,
			checkout.issue_checkout_qr,
			pr=pr.name,
			sig="forged.deadbeef",
		)
		self.assertRaises(
			(frappe.PermissionError, frappe.FrappeTypeError),
			checkout.issue_checkout_qr,
			pr=pr.name,
			sig=["!=", ""],
		)

	def test_nepalpay_confirm_payment_oracle_and_tamper_resistance(self):
		frappe.local.form_dict = frappe._dict({"merchantBillNo": "UNKNOWN-BILL-XYZ"})
		with patch.object(frappe, "get_request_header", return_value="Basic dXNlcjpwYXNz"):
			self.assertRaises(frappe.AuthenticationError, nepalpay.confirm_payment)

		frappe.local.form_dict = frappe._dict({"merchantBillNo": ["!=", ""]})
		self.assertRaises(frappe.AuthenticationError, nepalpay.confirm_payment)

	def test_pages_follow_the_server_and_share_wording(self):
		app_root = Path(__file__).resolve().parent.parent
		bundle = (app_root / "public" / "js" / "qr_payment.bundle.js").read_text()
		template = (app_root / "www" / "qr_checkout.html").read_text()

		# The server holds the provider's WebSocket; no page opens it or asks the provider.
		for content, label in ((bundle, "qr_payment.bundle.js"), (template, "qr_checkout.html")):
			self.assertNotIn("WebSocket", content, label)
			self.assertNotIn("listener_url", content, label)
			self.assertIn("QR Scanned — Waiting for payment", content, label)
			self.assertIn("Waiting for payment", content, label)

		# Hosted checkout must match Desk JS snake_case convention and avoid camelCase poll drift.
		for legacy_symbol in ("startPolling", "checkStatus", "stopTimers", "issueQr", "redirectTo"):
			self.assertNotIn(legacy_symbol, template)


class TestGatewayList(PaymentsTestCase):
	def test_every_gateway_has_its_code(self):
		# GATEWAYS lists the choices on Mode of Payment; each must have a provider class.
		from payments_integration.gateways import get_provider_class
		from payments_integration.gateways.base import GATEWAYS

		for gateway in GATEWAYS:
			self.assertTrue(get_provider_class(gateway))
