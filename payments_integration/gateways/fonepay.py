"""Fonepay Dynamic QR integration (Merchant-Presented Mode).

Specification: Technical Specification Document - Fonepay Merchant Integration
through Device for Dynamic QR, v1.2 (July 2025).
"""

import hashlib
import hmac
import json

import frappe
from frappe import _
from frappe.utils import flt

from payments_integration.gateways.base import (
	FONEPAY,
	NOTICE_PAID,
	NOTICE_REFUSED,
	NOTICE_SCANNED,
	PAID,
	PENDING,
	GatewayError,
	IssuedQR,
	PaymentNotice,
	PaymentProvider,
	PaymentStatus,
	ProviderCapabilities,
	alphanumeric,
	format_amount,
)

QR_PATH = "/api/merchant/merchantDetailsForThirdParty/thirdPartyDynamicQrDownload"
STATUS_PATH = "/api/merchant/merchantDetailsForThirdParty/thirdPartyDynamicQrGetStatus"


def sign(secret: str, *values) -> str:
	"""HMAC-SHA512 over comma-joined raw values, hex encoded (Dynamic QR 3.1.2)."""
	message = ",".join(str(value) for value in values)
	return hmac.new(secret.encode(), message.encode(), hashlib.sha512).hexdigest()


class FonepayProvider(PaymentProvider):
	provider_name = FONEPAY
	capabilities = ProviderCapabilities(dynamic_qr=True, status_poll=True, callback=False)
	takes_customer_tokens = False

	def __init__(self, settings_doc):
		super().__init__(settings_doc)
		if self.base_url.endswith("/api"):
			self.base_url = self.base_url[:-4]
		self.merchant_id = settings_doc.merchant_id
		self.username = settings_doc.api_username
		self.password = settings_doc.get_password("api_password", raise_exception=False)
		self.secret = settings_doc.get_password("merchant_secret", raise_exception=False)

	@classmethod
	def validate_config(cls, settings_doc) -> None:
		super().validate_config(settings_doc)
		if settings_doc.enabled and not settings_doc.get_password("merchant_secret", raise_exception=False):
			frappe.throw(_("{0}: Merchant Secret is required.").format(cls.provider_name))

	def _post(self, path: str, body: dict) -> dict:
		data = self._post_json(path, body)
		if data.get("errorCode"):
			raise GatewayError(f"Fonepay: {data.get('message') or data.get('errorCode')}")
		return data

	def create_qr(
		self, reference_id: str, amount: float, remarks: str, secondary_remarks: str | None = None
	) -> IssuedQR:
		formatted_amount = format_amount(amount)
		ref_code = alphanumeric(reference_id) or "QR"
		remarks1 = alphanumeric(remarks) or ref_code
		remarks2 = alphanumeric(secondary_remarks) or ref_code
		if remarks2 == remarks1:
			remarks2 = ref_code
		data = self._post(
			QR_PATH,
			{
				"amount": formatted_amount,
				"prn": reference_id,
				"merchantCode": self.merchant_id,
				"remarks1": remarks1,
				"remarks2": remarks2,
				"dataValidation": sign(
					self.secret,
					formatted_amount,
					reference_id,
					self.merchant_id,
					remarks1,
					remarks2,
				),
				"username": self.username,
				"password": self.password,
			},
		)
		if not data.get("success") or not data.get("qrMessage"):
			raise GatewayError(f"Fonepay did not issue a QR: {data.get('message') or 'Missing QR payload'}")
		return IssuedQR(
			qr_string=data["qrMessage"],
			listener_url=data.get("thirdpartyQrWebSocketUrl"),
			raw=data,
		)

	def get_status(self, reference_id: str) -> PaymentStatus:
		data = self._post(
			STATUS_PATH,
			{
				"prn": reference_id,
				"merchantCode": self.merchant_id,
				"dataValidation": sign(self.secret, reference_id, self.merchant_id),
				"username": self.username,
				"password": self.password,
			},
		)
		# 3.3: "success" when paid; "failed" both before payment and after a failed one.
		# The status API returns no amount: the payment notice carries it (see parse_notice).
		trace = data.get("fonepayTraceId")
		return PaymentStatus(
			status=PAID if (data.get("paymentStatus") or "").lower() == "success" else PENDING,
			transaction_id=str(trace) if trace else None,
			raw=data,
		)

	@staticmethod
	def parse_notice(message: str | bytes) -> PaymentNotice | None:
		"""Read a 3.2.1 WebSocket message: QR verification or QR payment.

		The details arrive as a JSON string in transactionStatus; some keys carry a space.
		"""
		try:
			outer = json.loads(message)
			inner = outer.get("transactionStatus") if isinstance(outer, dict) else None
			details = json.loads(inner) if isinstance(inner, str) else inner
		except ValueError:
			return None
		if not isinstance(details, dict):
			return None
		details = {str(key).strip(): value for key, value in details.items()}
		if "paymentSuccess" in details:
			if not _is_true(details["paymentSuccess"]):
				return PaymentNotice(NOTICE_REFUSED)
			amount = details.get("amount")
			return PaymentNotice(
				NOTICE_PAID,
				amount=flt(amount) if amount not in (None, "") else None,
				reference=str(details.get("productNumber") or "").strip() or None,
			)
		if "QRVerified" in details:
			return PaymentNotice(NOTICE_SCANNED if _is_true(details["QRVerified"]) else NOTICE_REFUSED)
		return None


def _is_true(value) -> bool:
	return value is True or str(value).strip().lower() in ("true", "1")


FonepayClient = FonepayProvider
