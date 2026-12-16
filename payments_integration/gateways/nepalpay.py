"""NepalPay Dynamic QR integration (NCHL API Specification).

- 7.5 QR generation: dynamic QR requested with Basic auth and SHA256withRSA token.
- Payment Confirmation API: NCHL posts to {base_url}/nepalpay/confirm-payment with Basic auth;
  the reply is signed with SHA256withRSA. A SUCCESS notice is verified with the transaction
  report before it is settled.
- Transaction Report 1: `merchanttxnreport` gives a QR's payments by validationTraceId.
"""

import base64
import hmac
import json
import math

import frappe
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import pkcs12
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import flt
from frappe.website.page_renderers.base_renderer import BaseRenderer
from werkzeug.wrappers import Response

from payments_integration.gateways.base import (
	NEPALPAY,
	OPEN_STATES,
	PAID,
	PENDING,
	GatewayError,
	IssuedQR,
	PaymentProvider,
	PaymentStatus,
	ProviderCapabilities,
	format_amount,
)

GENERATE_PATH = "/qr/generateQR"
REPORT_PATH = "/nQR/v1/merchanttxnreport"
# Transaction Report 1: a payment is final with debitStatus 000 and one of these creditStatus values.
DEBIT_SUCCESS = "000"
CREDIT_SUCCESS = ("000", "DEFER", "999")
DYNAMIC_QR = 12  # pointOfInitialization: 11 static, 12 dynamic
NPR = 524
CONFIRM_PAYMENT_ROUTE = "nepalpay/confirm-payment"
WEBHOOK_PATHS = (
	f"/{CONFIRM_PAYMENT_ROUTE}",
	"/api/method/payments_integration.gateways.nepalpay.confirm_payment",
	"/api/v2/method/payments_integration.gateways.nepalpay.confirm_payment",
)


def preserve_webhook_auth():
	"""Keep NCHL's Basic Auth header out of Frappe's User API-key check on confirm_payment."""
	req = getattr(frappe.local, "request", None)
	if not req or req.path.rstrip("/") not in WEBHOOK_PATHS:
		return
	header = req.environ.get("HTTP_AUTHORIZATION") or ""
	if header.lower().startswith("basic "):
		frappe.local.nepalpay_authorization = header
		req.environ.pop("HTTP_AUTHORIZATION", None)


def load_private_key(file_url: str, password: str | None):
	content = frappe.get_doc("File", {"file_url": file_url}).get_content()
	if isinstance(content, str):
		content = content.encode()
	key, _certificate, _chain = pkcs12.load_key_and_certificates(
		content, password.encode() if password else None
	)
	return key


def sign(private_key, *values, separator: str = ",") -> str:
	message = separator.join(str(value) for value in values).encode()
	return base64.b64encode(private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())).decode()


class NepalPayProvider(PaymentProvider):
	provider_name = NEPALPAY
	capabilities = ProviderCapabilities(dynamic_qr=True, status_poll=True, callback=True)
	takes_customer_tokens = False
	# The report is queried by the validationTraceId NCHL returned with the QR.
	status_reference_field = "gateway_reference"

	def __init__(self, settings_doc):
		super().__init__(settings_doc)
		self.auth = (
			settings_doc.api_username,
			settings_doc.get_password("api_password", raise_exception=False),
		)

	@classmethod
	def validate_config(cls, settings_doc) -> None:
		super().validate_config(settings_doc)
		if not settings_doc.enabled:
			return
		for fieldname, label in (
			("acquirer_id", _("Acquirer ID")),
			("user_id", _("User ID")),
			("merchant_name", _("Merchant Name")),
			("merchant_category_code", _("Merchant Category Code")),
			("merchant_city", _("City")),
			("store_label", _("Store Label")),
			("signing_certificate", _("Signing Certificate")),
			("callback_username", _("Callback Username")),
		):
			if not (settings_doc.get(fieldname) or "").strip():
				frappe.throw(_("NepalPay: {0} is required.").format(label))
		if not settings_doc.get_password("callback_password", raise_exception=False):
			frappe.throw(_("NepalPay: {0} is required.").format(_("Callback Password")))
		cls._validate_signing_certificate(settings_doc)

	@staticmethod
	def _validate_signing_certificate(settings_doc) -> None:
		cert_url = settings_doc.signing_certificate
		file_doc = (
			frappe.db.get_value(
				"File",
				{"file_url": cert_url},
				["is_private", "file_url"],
				as_dict=True,
			)
			if isinstance(cert_url, str) and cert_url.strip()
			else None
		)
		if (
			not file_doc
			or not file_doc.is_private
			or not (file_doc.file_url or "").startswith("/private/files/")
		):
			frappe.throw(_("The NepalPay signing certificate must be uploaded as a private file."))
		try:
			load_private_key(
				cert_url,
				settings_doc.get_password("certificate_password", raise_exception=False),
			)
		except Exception:
			frappe.throw(_("The signing certificate could not be opened with the given password."))

	def private_key(self):
		return load_private_key(
			self.settings.signing_certificate,
			self.settings.get_password("certificate_password", raise_exception=False),
		)

	def create_qr(
		self, reference_id: str, amount: float, remarks: str, secondary_remarks: str | None = None
	) -> IssuedQR:
		s = self.settings
		formatted_amount = format_amount(amount)
		body = {
			"pointOfInitialization": DYNAMIC_QR,
			"acquirerId": s.acquirer_id,
			"merchantId": s.merchant_id,
			"merchantName": s.merchant_name,
			"merchantCategoryCode": s.merchant_category_code,
			"merchantCountry": "NP",
			"merchantCity": s.merchant_city,
			"merchantPostalCode": s.merchant_postal_code,
			"transactionCurrency": NPR,
			"transactionAmount": formatted_amount,
			"billNumber": reference_id,
			"storeLabel": s.store_label,
			"terminalLabel": s.terminal_id,
			"purposeOfTransaction": (remarks or "")[:25],
			"qrImage": False,
			# 7.5 joins these with a comma and a space.
			"token": sign(
				self.private_key(),
				s.acquirer_id,
				s.merchant_id,
				s.merchant_category_code,
				NPR,
				formatted_amount,
				reference_id,
				s.user_id,
				separator=", ",
			),
		}
		data = self._post_json(GENERATE_PATH, body, auth=self.auth)
		if data.get("responseCode") != "000":
			raise GatewayError(
				f"NepalPay: {data.get('responseMessage') or data.get('responseCode') or 'Request failed'}"
			)
		qr = data.get("data") or {}
		qr_string = qr.get("qrString")
		if not qr_string:
			raise GatewayError("NepalPay did not return a QR payload.")
		return IssuedQR(
			qr_string=qr_string,
			gateway_reference=qr.get("validationTraceId"),
			raw=data,
		)

	def get_status(self, reference_id: str) -> PaymentStatus:
		"""Ask NCHL's transaction report whether the QR was paid.

		Basic auth as for QR generation (1.1.1); the report page states no other.
		"""
		s = self.settings
		data = self._post_json(
			REPORT_PATH,
			{"validationTraceId": reference_id, "merchantId": s.merchant_id, "acquirerId": s.acquirer_id},
			auth=self.auth,
		)
		if str(data.get("responseCode")) != "200" or data.get("responseStatus") != "SUCCESS":
			raise GatewayError(
				f"NepalPay: {data.get('responseMessage') or data.get('responseCode') or 'Report failed'}"
			)
		records = data.get("responseBody") or []
		# One QR can carry several attempts (a failed one, then a paid one): every paid record counts,
		# so a QR paid twice reports the sum and is held for review instead of settled.
		paid = [record for record in records if isinstance(record, dict) and _is_paid(record)]
		if not paid:
			return PaymentStatus(status=PENDING, raw=data)
		return PaymentStatus(
			status=PAID,
			transaction_id=", ".join(str(record.get("nQrTxnId")) for record in paid),
			amount=sum(flt(record.get("amount")) for record in paid),
			raw=data,
		)


def _is_paid(record: dict) -> bool:
	kind = record.get("tranType") or record.get("transactionType") or "PMT"
	return (
		kind == "PMT"
		and str(record.get("debitStatus")) == DEBIT_SUCCESS
		and str(record.get("creditStatus")) in CREDIT_SUCCESS
	)


NepalPayClient = NepalPayProvider


def _authorised(settings_doc) -> bool:
	header = (
		getattr(frappe.local, "nepalpay_authorization", None)
		or frappe.get_request_header("Authorization")
		or ""
	)
	username = settings_doc.callback_username or ""
	if header[:6].lower() != "basic " or not username:
		return False
	try:
		given_user, _sep, given_password = base64.b64decode(header[6:]).decode().partition(":")
	except ValueError, UnicodeDecodeError:
		return False
	password = settings_doc.get_password("callback_password", raise_exception=False) or ""
	return hmac.compare_digest(given_user, username) and hmac.compare_digest(given_password, password)


def _find_nepalpay_transaction(data: dict):
	"""Find the QR code by NCHL's validationTraceId; merchantBillNo may be "NA"."""
	fields = ["name", "gateway_controller", "amount"]
	for fieldname, key in (
		("gateway_reference", "validationTraceId"),
		("provider_reference", "merchantBillNo"),
	):
		value = data.get(key)
		if isinstance(value, str) and value.strip() and value.strip().upper() != "NA":
			tx = frappe.db.get_value(
				"Payment Transaction", {fieldname: value.strip(), "provider": NEPALPAY}, fields, as_dict=True
			)
			if tx:
				return tx
	return None


class ConfirmPaymentPage(BaseRenderer):
	"""Serves NCHL's documented address for the Payment Confirmation API."""

	def can_render(self):
		return self.path == CONFIRM_PAYMENT_ROUTE

	def render(self):
		if frappe.request.method != "POST":
			return Response(status=405)
		try:
			return confirm_payment()
		except frappe.AuthenticationError:
			# Raised before anything is read or written for the caller.
			return Response(status=401)


# Called by NCHL without a session; the gateway configuration's Basic Auth credentials
# are verified before any data is read or changed.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=60, seconds=60, methods="POST")
def confirm_payment():
	"""Payment notice from NCHL: verify a SUCCESS with the transaction report, then settle it.

	PENDING and FAILED change nothing: the customer may still pay the same QR code.
	"""
	data = frappe.form_dict
	tx = _find_nepalpay_transaction(data)
	settings_doc = (
		frappe.get_doc("NepalPay Settings", tx.gateway_controller) if tx and tx.gateway_controller else None
	)
	if not settings_doc or not settings_doc.enabled or not _authorised(settings_doc):
		raise frappe.AuthenticationError

	raw_status = data.get("status")
	status = raw_status.upper() if isinstance(raw_status, str) else ""
	if status in ("PENDING", "FAILED"):
		return _reply(settings_doc, data, "SUCCESS", f"Payment {status.lower()} notice received")
	if status != "SUCCESS":
		return _reply(settings_doc, data, "FAILED", "Unknown payment status")
	amount = _notice_amount(data.get("txnAmount"))
	if amount is None or abs(amount - flt(tx.amount)) > 0.005:
		return _reply(settings_doc, data, "FAILED", "Amount does not match the bill")

	doc = frappe.get_doc("Payment Transaction", tx.name)
	if doc.status != PAID:
		doc.record_payment_notice(amount)
	applied = doc.run_due_check()
	if applied == PAID:
		return _reply(settings_doc, data, "SUCCESS", "Payment received")
	if applied in OPEN_STATES:
		# The report does not show the payment yet; it is asked again in 30 seconds.
		return _reply(settings_doc, data, "SUCCESS", "Payment notice received, verification pending")
	return _reply(settings_doc, data, "FAILED", f"Payment could not be settled: transaction is {applied}")


def _notice_amount(raw_amount) -> float | None:
	try:
		amount = float(raw_amount)
	except TypeError, ValueError:
		return None
	return amount if math.isfinite(amount) else None


def _reply(settings_doc, data, status: str, message: str) -> Response:
	reply = {
		"txnDate": data.get("txnDate"),
		"status": status,
		"message": message,
		"merchantBillNo": data.get("merchantBillNo"),
		"paymentRef": data.get("paymentRef"),
	}
	reply["signature"] = sign(NepalPayProvider(settings_doc).private_key(), *reply.values())
	return Response(json.dumps(reply), status=200, mimetype="application/json")
