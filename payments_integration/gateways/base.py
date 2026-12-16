"""Shared provider abstraction, settings mixin, lifecycle states, and helpers."""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import frappe
import requests
from frappe import _
from frappe.utils.data import validate_egress_url

FONEPAY = "Fonepay"
NEPALPAY = "NepalPay"
GATEWAYS = (FONEPAY, NEPALPAY)

PROVIDER_SETTINGS_DOCTYPE = {
	FONEPAY: "Fonepay Settings",
	NEPALPAY: "NepalPay Settings",
}

# Canonical Payment Transaction lifecycle states.
CREATED = "Created"
INITIATED = "Initiated"
PENDING = "Pending"
VERIFICATION_PENDING = "Verification Pending"
PAID = "Paid"
FAILED = "Failed"
EXPIRED = "Expired"
CANCELLED = "Cancelled"
# The provider confirmed the money, but it could not be recorded against a document.
NEEDS_REVIEW = "Needs Review"

OPEN_STATES = (CREATED, INITIATED, PENDING, VERIFICATION_PENDING)
RETRYABLE_STATES = (FAILED, EXPIRED)
TERMINAL_STATES = (PAID, CANCELLED)
# Closed QR codes can still be paid late, until the provider stops accepting them.
CLOSED_STATES = (EXPIRED, CANCELLED)

# Payment instrument classifications.
DYNAMIC_QR = "DQR"  # Merchant-Presented Dynamic QR
CUSTOMER_QR = "CPQR"  # Consumer-Presented QR (deferred)
NFC = "NFC"  # EMV Contactless / NFC (deferred)

DEFAULT_TIMEOUT = 20
MIN_QR_VALIDITY_MINUTES = 5
DEFAULT_QR_VALIDITY_MINUTES = 15


class GatewayError(frappe.ValidationError):
	"""Raised when a payment provider rejects a request or cannot be reached."""


@dataclass(frozen=True)
class ProviderCapabilities:
	dynamic_qr: bool = True
	status_poll: bool = False
	callback: bool = False
	customer_presented_qr: bool = False
	nfc: bool = False


@dataclass
class IssuedQR:
	qr_string: str
	gateway_reference: str | None = None
	listener_url: str | None = None
	raw: dict = field(default_factory=dict)


# Payment notices a provider pushes while its QR code is open.
NOTICE_SCANNED = "Scanned"
NOTICE_PAID = "Paid"
NOTICE_REFUSED = "Refused"


@dataclass
class PaymentNotice:
	kind: str
	amount: float | None = None
	reference: str | None = None


@dataclass
class PaymentStatus:
	status: str
	transaction_id: str | None = None
	method: str | None = None
	amount: float | None = None
	raw: dict = field(default_factory=dict)


class PaymentProvider(ABC):
	"""Uniform contract implemented by every digital payment provider."""

	provider_name: str = ""
	supported_currencies: tuple[str, ...] = ("NPR",)
	capabilities: ProviderCapabilities = ProviderCapabilities()
	takes_customer_tokens: bool = False
	# Payment Transaction field that get_status looks the payment up by.
	status_reference_field: str = "provider_reference"

	def __init__(self, settings_doc):
		self.settings = settings_doc
		self.base_url = (settings_doc.api_base_url or "").rstrip("/")

	@classmethod
	def validate_config(cls, settings_doc) -> None:
		"""Validate shared configuration fields before persisting or initiating payment."""
		if not settings_doc.enabled:
			return
		base_url = (settings_doc.api_base_url or "").strip()
		if not base_url.startswith("https://"):
			frappe.throw(_("{0}: Base URL must start with https://.").format(cls.provider_name))
		try:
			validate_egress_url(base_url)
		except ValueError as error:
			frappe.throw(_("{0}: Invalid Base URL ({1}).").format(cls.provider_name, str(error)))
		for fieldname, label in (
			("merchant_id", _("Merchant ID")),
			("api_username", _("API Username")),
		):
			if not (settings_doc.get(fieldname) or "").strip():
				frappe.throw(_("{0}: {1} is required.").format(cls.provider_name, label))
		if not settings_doc.get_password("api_password", raise_exception=False):
			frappe.throw(_("{0}: {1} is required.").format(cls.provider_name, _("API Password")))

	@classmethod
	def validate_currency(cls, currency: str) -> None:
		check_currency(currency, supported=cls.supported_currencies)

	def _post_json(
		self,
		path: str,
		body: dict,
		*,
		headers: dict | None = None,
		auth: tuple | None = None,
		timeout: int = DEFAULT_TIMEOUT,
	) -> dict:
		if not self.base_url.startswith("https://"):
			raise GatewayError(
				f"{self.provider_name}: the Base URL on {self.settings.name} is missing or not HTTPS."
			)
		url = f"{self.base_url}{path}"
		try:
			validate_egress_url(url)
		except ValueError as error:
			raise GatewayError(f"{self.provider_name}: invalid Base URL ({error}).") from error
		try:
			response = requests.post(
				url, json=body, headers=headers, auth=auth, timeout=timeout, allow_redirects=False
			)
		except requests.RequestException as error:
			raise GatewayError(f"{self.provider_name} could not be reached: {error}") from error

		if 300 <= response.status_code < 400:
			raise GatewayError(
				f"{self.provider_name} returned a redirect (HTTP {response.status_code}), which is not permitted."
			)
		if response.status_code >= 500:
			raise GatewayError(f"{self.provider_name} is unavailable (HTTP {response.status_code}).")
		try:
			data = response.json()
		except ValueError as error:
			raise GatewayError(
				f"{self.provider_name} returned an invalid response (HTTP {response.status_code})."
			) from error
		if not isinstance(data, dict):
			raise GatewayError(
				f"{self.provider_name} returned an unexpected response (HTTP {response.status_code})."
			)
		return data

	@abstractmethod
	def create_qr(
		self, reference_id: str, amount: float, remarks: str, secondary_remarks: str | None = None
	) -> IssuedQR:
		"""Issue a dynamic Merchant-Presented QR code for the given reference ID and amount."""

	def get_status(self, reference_id: str) -> PaymentStatus | None:
		"""Query authoritative payment status from the provider, or None if webhook-only."""
		return None

	@staticmethod
	def parse_notice(message: str | bytes) -> PaymentNotice | None:
		"""Read a message from the QR code's listener URL; None when it is not a payment notice."""
		return None


class GatewaySettingsMixin:
	"""Shared controller behaviour for per-provider settings DocTypes (Fonepay Settings, NepalPay Settings)."""

	provider_name: str = ""

	@property
	def payment_gateway_name(self) -> str:
		return f"{self.provider_name}-{self.gateway_name}"

	def validate(self):
		from frappe.utils import cint

		from payments_integration.gateways import get_provider_class

		if self.get("qr_validity") is not None and cint(self.get("qr_validity")) < MIN_QR_VALIDITY_MINUTES:
			frappe.throw(_("QR validity must be at least {0} minutes.").format(MIN_QR_VALIDITY_MINUTES))
		get_provider_class(self.provider_name).validate_config(self)

	def on_update(self):
		from frappe.utils import call_hook_method
		from payments.utils import create_payment_gateway

		create_payment_gateway(
			self.payment_gateway_name,
			settings=self.doctype,
			controller=self.gateway_name,
		)
		if self.enabled:
			call_hook_method("payment_gateway_enabled", gateway=self.payment_gateway_name)

	def on_trash(self):
		if frappe.db.exists("Payment Gateway", self.payment_gateway_name):
			try:
				frappe.delete_doc("Payment Gateway", self.payment_gateway_name, ignore_permissions=True)
			except frappe.LinkExistsError:
				frappe.throw(
					_(
						"Payment Gateway {0} is still linked to a Payment Gateway Account or Payment Request."
					).format(self.payment_gateway_name)
				)

	def client(self, *, validate: bool = True) -> PaymentProvider:
		from payments_integration.gateways import build_provider

		if not self.enabled:
			frappe.throw(_("{0} ({1}) is disabled.").format(self.doctype, self.name))
		return build_provider(self.provider_name, self, validate=validate)

	# Frappe `payments` gateway controller interface (Payment Request, Web Form, Portal).
	def validate_transaction_currency(self, currency: str) -> None:
		from payments_integration.gateways import get_provider_class

		get_provider_class(self.provider_name).validate_currency(currency)

	def get_payment_url(self, **kwargs) -> str:
		from payments_integration.checkout import checkout_url_for_gateway_kwargs

		return checkout_url_for_gateway_kwargs(self, **kwargs)


def format_amount(amount: float) -> str:
	"""Gateway amount string: digits with at most two decimals and no trailing zeros."""
	return f"{float(amount):.2f}".rstrip("0").rstrip(".")


def alphanumeric(text: str, length: int = 25) -> str:
	return re.sub(r"[^A-Za-z0-9]", "", text or "")[:length]


def check_currency(currency: str, supported: tuple[str, ...] = ("NPR",)) -> None:
	if currency not in supported:
		frappe.throw(_("Digital payment is supported in {0} only.").format(", ".join(supported)))
