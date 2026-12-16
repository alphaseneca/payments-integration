"""The owner's QR rules: the provider is asked only when a check is due, never polled."""

import asyncio
import json
from unittest.mock import patch

import frappe
import requests
from frappe.utils import add_to_date, get_datetime, now_datetime

from payments_integration.gateways.base import NOTICE_PAID, NOTICE_REFUSED, NOTICE_SCANNED
from payments_integration.gateways.fonepay import FonepayProvider
from payments_integration.payments_integration.doctype.payment_transaction import qr_listener
from payments_integration.payments_integration.doctype.payment_transaction.payment_transaction import (
	NOTICE_RECHECK_SECONDS,
	SCAN_WAIT_SECONDS,
)
from payments_integration.tests.test_payments import FONEPAY_POST, PAID, issued_payment, response
from payments_integration.tests.utils import PaymentsTestCase

UNPAID = response({"paymentStatus": "failed", "fonepayTraceId": 17420})


def fonepay_message(**details) -> str:
	"""A WebSocket message as in Fonepay Dynamic QR 3.2.1: details as a JSON string."""
	return json.dumps({"merchantId": 70, "deviceId": "T1", "transactionStatus": json.dumps(details)})


def seconds_between(later, earlier) -> float:
	return (get_datetime(later) - get_datetime(earlier)).total_seconds()


class TestFonepayNotices(PaymentsTestCase):
	def test_reads_the_documented_messages(self):
		scan = FonepayProvider.parse_notice(
			fonepay_message(success=True, message="VERIFIED", **{" QRVerified": True})
		)
		self.assertEqual(scan.kind, NOTICE_SCANNED)

		paid = FonepayProvider.parse_notice(
			fonepay_message(
				productNumber="PRN-1",
				amount="14",
				message="Request Complete",
				success=True,
				**{" totalCalculatedAmount": 14.0},
				paymentSuccess=True,
			)
		)
		self.assertEqual((paid.kind, paid.amount, paid.reference), (NOTICE_PAID, 14, "PRN-1"))

		refused = FonepayProvider.parse_notice(fonepay_message(paymentSuccess=False))
		self.assertEqual(refused.kind, NOTICE_REFUSED)

		for message in ("not json", json.dumps({"other": 1}), fonepay_message(success=True)):
			self.assertIsNone(FonepayProvider.parse_notice(message))

	def test_status_api_amount_is_not_trusted(self):
		payment = issued_payment(100)
		reply = response({"paymentStatus": "success", "fonepayTraceId": 1, "totalTransactionAmount": 5})
		with patch(FONEPAY_POST, return_value=reply):
			status = payment.get_client().get_status(payment.provider_reference)
		self.assertIsNone(status.amount)


class TestDueChecks(PaymentsTestCase):
	def test_fonepay_qr_expires_2_minutes_after_it_is_issued(self):
		payment = issued_payment()
		seconds = (get_datetime(payment.expires_at) - get_datetime(payment.creation)).total_seconds()
		self.assertAlmostEqual(seconds, 120, delta=5)

	def test_issued_qr_is_checked_once_at_expiry(self):
		payment = issued_payment()
		self.assertEqual(get_datetime(payment.next_check_at), get_datetime(payment.expires_at))

		payment.db_set({"expires_at": add_to_date(now_datetime(), seconds=-1)})
		with patch(FONEPAY_POST, return_value=UNPAID) as post:
			self.assertEqual(payment.run_due_check(), "Expired")
		post.assert_called_once()

	def test_unpaid_answer_before_any_event_keeps_the_qr_open(self):
		payment = issued_payment()
		with patch(FONEPAY_POST, return_value=UNPAID):
			self.assertEqual(payment.run_due_check(), "Pending")
		self.assertEqual(get_datetime(payment.next_check_at), get_datetime(payment.expires_at))

	def test_scanned_qr_is_checked_2_minutes_later(self):
		payment = issued_payment()
		payment.record_scan()
		self.assertAlmostEqual(seconds_between(payment.next_check_at, payment.scanned_at), SCAN_WAIT_SECONDS)
		self.assertTrue(payment.as_client_dict()["scanned"])
		with patch(FONEPAY_POST, return_value=UNPAID):
			self.assertEqual(payment.run_due_check(), "Cancelled")

		paid = issued_payment()
		paid.record_scan()
		with patch(FONEPAY_POST, return_value=PAID):
			self.assertEqual(paid.run_due_check(), "Paid")

	def test_refused_payment_waits_for_a_new_scan(self):
		payment = issued_payment()
		payment.record_scan()
		payment.record_refusal()
		self.assertIsNone(payment.scanned_at)
		self.assertEqual(get_datetime(payment.next_check_at), get_datetime(payment.expires_at))

	def test_payment_notice_is_checked_now_and_once_more_before_cancelling(self):
		payment = issued_payment(100)
		payment.record_payment_notice(100)
		self.assertLessEqual(get_datetime(payment.next_check_at), now_datetime())

		with patch(FONEPAY_POST, return_value=UNPAID):
			self.assertEqual(payment.run_due_check(), "Pending")
		self.assertAlmostEqual(
			seconds_between(payment.next_check_at, payment.payment_notice_at), NOTICE_RECHECK_SECONDS
		)

		payment.db_set("payment_notice_at", add_to_date(now_datetime(), seconds=-NOTICE_RECHECK_SECONDS))
		with patch(FONEPAY_POST, return_value=UNPAID):
			self.assertEqual(payment.run_due_check(), "Cancelled")

	def test_payment_notice_confirmed_on_the_second_check_is_paid(self):
		payment = issued_payment(100)
		payment.record_payment_notice(100)
		with patch(FONEPAY_POST, return_value=UNPAID):
			payment.run_due_check()
		payment.db_set("payment_notice_at", add_to_date(now_datetime(), seconds=-NOTICE_RECHECK_SECONDS))
		with patch(FONEPAY_POST, return_value=PAID):
			self.assertEqual(payment.run_due_check(), "Paid")

	def test_unreachable_provider_is_asked_again_a_minute_later(self):
		payment = issued_payment()
		payment.record_scan()
		with patch(FONEPAY_POST, side_effect=requests.Timeout("timed out")):
			self.assertEqual(payment.run_due_check(), "Verification Pending")
		self.assertAlmostEqual(seconds_between(payment.next_check_at, now_datetime()), 60, delta=5)

		payment.db_set("expires_at", add_to_date(now_datetime(), minutes=-30))
		with patch(FONEPAY_POST, side_effect=requests.Timeout("timed out")):
			payment.run_due_check()
		# Long after the expiry the listener stops; the Refresh Payment Status button remains.
		self.assertIsNone(payment.next_check_at)

	def test_late_notice_on_a_closed_qr_is_checked_once_more(self):
		# The provider's report can lag its notice, for a closed QR code as for an open one.
		payment = issued_payment(100)
		payment.db_set("status", "Cancelled")
		payment.record_payment_notice(100)
		with patch(FONEPAY_POST, return_value=UNPAID):
			self.assertEqual(payment.run_due_check(), "Cancelled")
		self.assertAlmostEqual(
			seconds_between(payment.next_check_at, payment.payment_notice_at), NOTICE_RECHECK_SECONDS
		)
		self.assertIn(payment.name, [row.name for row in qr_listener._watched_transactions()])

		payment.db_set("payment_notice_at", add_to_date(now_datetime(), seconds=-NOTICE_RECHECK_SECONDS))
		with patch(FONEPAY_POST, return_value=PAID):
			# Paid after its QR code was closed: held for an accountant, never lost.
			self.assertEqual(payment.run_due_check(), "Needs Review")
		self.assertNotIn(payment.name, [row.name for row in qr_listener._watched_transactions()])

	def test_late_notice_not_confirmed_twice_is_dropped(self):
		payment = issued_payment(100)
		payment.db_set("status", "Expired")
		payment.record_payment_notice(100)
		payment.db_set("payment_notice_at", add_to_date(now_datetime(), seconds=-NOTICE_RECHECK_SECONDS))
		with patch(FONEPAY_POST, return_value=UNPAID):
			self.assertEqual(payment.run_due_check(), "Expired")
		self.assertIsNone(payment.next_check_at)

	def test_closing_a_qr_ends_its_checks(self):
		payment = issued_payment()
		payment._transition_open_status("Cancelled")
		self.assertIsNone(payment.next_check_at)
		self.assertNotIn(payment.name, [row.name for row in qr_listener._watched_transactions()])

	def test_closed_qr_is_not_checked(self):
		payment = issued_payment()
		payment.db_set("status", "Cancelled")
		with patch(FONEPAY_POST) as post:
			self.assertEqual(payment.run_due_check(), "Cancelled")
		post.assert_not_called()


class TestListener(PaymentsTestCase):
	def test_notices_reach_their_qr_code_only(self):
		payment = issued_payment()
		other = issued_payment()
		notices = asyncio.Queue()
		notices.put_nowait((payment.name, fonepay_message(success=True, **{"QRVerified": True})))
		notices.put_nowait((other.name, fonepay_message(productNumber="SOMEONE-ELSE", paymentSuccess=True)))
		with patch.object(frappe.db, "commit"):
			qr_listener._handle_notices(notices)
		self.assertTrue(frappe.db.get_value("Payment Transaction", payment.name, "scanned_at"))
		self.assertFalse(frappe.db.get_value("Payment Transaction", other.name, "payment_notice_at"))

	def test_due_checks_ask_only_qr_codes_that_are_due(self):
		due = issued_payment()
		due.record_scan()
		due.db_set("next_check_at", add_to_date(now_datetime(), seconds=-1))
		waiting = issued_payment()
		rows = [row for row in qr_listener._watched_transactions() if row.name in (due.name, waiting.name)]
		self.assertEqual(len(rows), 2)
		with patch(FONEPAY_POST, return_value=UNPAID) as post, patch.object(frappe.db, "commit"):
			qr_listener._run_due_checks(rows)
		post.assert_called_once()
		self.assertEqual(frappe.db.get_value("Payment Transaction", due.name, "status"), "Cancelled")
		self.assertEqual(frappe.db.get_value("Payment Transaction", waiting.name, "status"), "Pending")

	def test_listener_urls_must_be_public_websockets(self):
		self.assertFalse(qr_listener._allowed_url("PTX-1", "https://ws.example.com/x"))
		self.assertFalse(qr_listener._allowed_url("PTX-1", "wss://127.0.0.1/x"))
		with patch.object(qr_listener, "validate_egress_url"):
			self.assertTrue(qr_listener._allowed_url("PTX-1", "wss://ws.fonepay.com/merchantEndPoint/x"))

	def test_listener_is_started_once_and_restarted_only_while_qr_codes_are_open(self):
		with patch.object(qr_listener, "enqueue") as enqueue:
			issued_payment()
		self.assertEqual(enqueue.call_args.kwargs["job_id"], qr_listener.JOB_ID)
		self.assertEqual(enqueue.call_args.kwargs["queue"], "short")
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])

		with (
			patch.object(qr_listener, "is_job_enqueued", return_value=False),
			patch.object(qr_listener, "enqueue") as enqueue,
		):
			qr_listener.ensure_listener()
		enqueue.assert_called_once()

		with (
			patch.object(qr_listener, "is_job_enqueued", return_value=True),
			patch.object(qr_listener, "enqueue") as enqueue,
		):
			qr_listener.ensure_listener()
		enqueue.assert_not_called()

	def test_a_failed_start_does_not_undo_the_qr_code(self):
		with patch.object(qr_listener, "enqueue", side_effect=RuntimeError("queue full")):
			payment = issued_payment()
		self.assertEqual(payment.status, "Pending")
