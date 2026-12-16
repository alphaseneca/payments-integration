"""Native ERPNext Payment Request extension and Payment Transaction coordinator."""

import frappe
from erpnext.accounts.doctype.payment_request.payment_request import (
	get_requested_amount_in_party_account_currency,
)
from frappe import _
from frappe.email.doctype.email_account.email_account import EmailAccount
from frappe.rate_limiter import rate_limit
from frappe.utils import flt, get_datetime, now_datetime

from payments_integration.checkout import safe_redirect_url
from payments_integration.gateways import get_provider_class, provider_for_settings
from payments_integration.gateways.base import (
	CANCELLED,
	EXPIRED,
	OPEN_STATES,
	PAID,
	PENDING,
	PROVIDER_SETTINGS_DOCTYPE,
	RETRYABLE_STATES,
	VERIFICATION_PENDING,
	GatewayError,
)
from payments_integration.payments_integration.doctype.payment_transaction.payment_transaction import (
	as_administrator,
	gateway_of,
	mode_for_provider,
	new_payment,
	resolve_gateway_for_provider,
)


def _get_pr_settings_doc(company: str, provider: str, gc: str | None):
	if not gc:
		pg_name, acct, settings_doc = resolve_gateway_for_provider(company, provider)
		return pg_name, acct, settings_doc
	return None, None, frappe.get_cached_doc(PROVIDER_SETTINGS_DOCTYPE[provider], gc)


def _require_pr_name(payment_request: str) -> str:
	if not isinstance(payment_request, str) or not payment_request.strip():
		frappe.throw(_("Valid Payment Request name is required."), frappe.ValidationError)
	return payment_request


def resolve_pr_gateway(pr) -> tuple[str | None, str | None, str | None]:
	"""Return (provider, payment_gateway_name, gateway_controller) for a Payment Request."""
	if pr.payment_gateway and frappe.db.exists("Payment Gateway", pr.payment_gateway):
		gs, gc = frappe.db.get_value(
			"Payment Gateway", pr.payment_gateway, ["gateway_settings", "gateway_controller"]
		)
		provider = provider_for_settings(gs)
		if provider and gc:
			return provider, pr.payment_gateway, gc
		return None, None, None

	mode_provider = gateway_of(pr.mode_of_payment) if pr.mode_of_payment else None
	if mode_provider:
		try:
			pg_name, _acct, settings_doc = resolve_gateway_for_provider(pr.company, mode_provider)
			return mode_provider, pg_name, settings_doc.name
		except Exception:
			return mode_provider, None, None
	return None, None, None


class DigitalPaymentRequest:
	"""Composable Payment Request extension integrating Fonepay and NepalPay via payments."""

	def validate(self):
		self._sync_digital_provider_fields()
		super().validate()
		self._validate_digital_currency()

	def _sync_digital_provider_fields(self):
		provider, pg_name, _gc = resolve_pr_gateway(self)
		if self.payment_request_type != "Inward":
			return
		if not provider:
			if self.payment_gateway and self.mode_of_payment and gateway_of(self.mode_of_payment):
				self.mode_of_payment = None
			return
		if pg_name and not self.payment_gateway:
			self.payment_gateway = pg_name
		if pg_name and not self.payment_gateway_account and self.company:
			pga = frappe.db.get_value(
				"Payment Gateway Account",
				{"payment_gateway": pg_name, "company": self.company},
				["name", "payment_account"],
				as_dict=True,
			)
			if pga:
				self.payment_gateway_account = pga.name
				if not self.payment_account:
					self.payment_account = pga.payment_account
		if not self.mode_of_payment:
			self.mode_of_payment = mode_for_provider(provider)
		elif gateway_of(self.mode_of_payment) != provider:
			self.mode_of_payment = mode_for_provider(provider)

	def _validate_digital_currency(self):
		provider, _pg, _gc = resolve_pr_gateway(self)
		if provider and self.payment_request_type == "Inward" and self.currency:
			get_provider_class(provider).validate_currency(self.currency)

	def before_submit(self):
		provider, _pg_name, gc = resolve_pr_gateway(self)
		if provider and self.payment_request_type == "Inward":
			resolved_pg, acct, settings_doc = _get_pr_settings_doc(self.company, provider, gc)
			if resolved_pg and not self.payment_gateway:
				self.payment_gateway = resolved_pg
			if acct and not self.payment_account:
				self.payment_account = acct
			settings_doc.client()  # validates configuration and HTTPS URL before submit
			get_provider_class(provider).validate_currency(self.currency)
			if not (self.mute_email or self.flags.mute_email):
				if self.payment_channel == "Other":
					# Do not send automatic email when the gateway account's Payment Channel is Other.
					self.flags.mute_email = True
				elif not EmailAccount.find_outgoing(
					match_by_doctype=self.reference_doctype, _raise_error=False
				):
					self.flags.mute_email = True
					frappe.msgprint(
						_(
							"No default outgoing Email Account is configured, so the Payment Request email was not sent."
						),
						indicator="orange",
						alert=True,
					)

		super().before_submit()

	def on_cancel(self):
		if self.name:
			_cancel_open_pr_transactions(self.name)
		super().on_cancel()


def _latest_pr_transaction(pr_name: str):
	name = frappe.db.get_value(
		"Payment Transaction",
		{"payment_request": pr_name},
		"name",
		order_by="creation desc",
	)
	return frappe.get_doc("Payment Transaction", name) if name else None


def ensure_qr_for_payment_request(
	pr_name: str, *, allow_reuse: bool = True, bypass_permissions: bool = False
) -> dict:
	"""Generate or reuse an active dynamic QR for a submitted Inward Payment Request."""
	pr_name = _require_pr_name(pr_name)
	if not bypass_permissions:
		frappe.has_permission("Payment Entry", "create", throw=True)
	frappe.db.get_value("Payment Request", pr_name, "name", for_update=True)
	pr = frappe.get_doc("Payment Request", pr_name)
	if not bypass_permissions:
		pr.check_permission("read")
	if pr.docstatus != 1:
		frappe.throw(_("Payment Request {0} must be submitted before generating a QR.").format(pr.name))
	if pr.payment_request_type != "Inward":
		frappe.throw(_("QR payment generation applies only to Inward Payment Requests."))
	if pr.status in ("Paid", "Cancelled") or flt(pr.outstanding_amount) <= 0:
		frappe.throw(_("Payment Request {0} has no remaining balance due.").format(pr.name))

	provider, pg_name, gc = resolve_pr_gateway(pr)
	if not provider:
		frappe.throw(_("Select a Fonepay or NepalPay Payment Gateway Account on this Payment Request."))

	if allow_reuse:
		existing_name = frappe.db.get_value(
			"Payment Transaction",
			{
				"payment_request": pr.name,
				"provider": provider,
				"status": ("in", (PENDING, VERIFICATION_PENDING)),
				"amount": flt(pr.outstanding_amount),
				"expires_at": (">", now_datetime()),
			},
			"name",
			order_by="creation desc",
		)
		if existing_name:
			return frappe.get_doc("Payment Transaction", existing_name).as_display_dict()

	_cancel_open_pr_transactions(pr.name)
	pr.reload()
	if pr.status == "Paid" or flt(pr.outstanding_amount) <= 0:
		# An open QR code was paid just now: show it instead of a new one.
		paid = frappe.db.get_value(
			"Payment Transaction",
			{"payment_request": pr.name, "status": PAID},
			"name",
			order_by="modified desc",
		)
		if paid:
			return frappe.get_doc("Payment Transaction", paid).as_display_dict()
		frappe.throw(_("Payment Request {0} has no remaining balance due.").format(pr.name))

	payment = new_payment(
		mode_of_payment=pr.mode_of_payment,
		amount=flt(pr.outstanding_amount),
		currency=pr.currency,
		company=pr.company,
		provider=provider,
		payment_gateway=pg_name,
		gateway_controller=gc,
		payment_request=pr.name,
		reference_doctype=pr.reference_doctype,
		reference_name=pr.reference_name,
		remarks=pr.reference_name or pr.name,
	)
	if pr.status == "Failed":
		pr.db_set("status", "Requested")
	return payment.as_display_dict()


def _cancel_open_pr_transactions(pr_name: str) -> None:
	"""Ask the provider about each open QR code, then cancel the unpaid ones.

	A QR code paid in its last seconds is recorded. If the provider cannot be reached the
	QR code stays open for the scheduled check, so a payment is never lost.
	"""
	open_names = frappe.get_all(
		"Payment Transaction",
		filters={"payment_request": pr_name, "status": ("in", OPEN_STATES)},
		order_by="name asc",
		pluck="name",
	)
	for tx_name in open_names:
		payment = frappe.get_doc("Payment Transaction", tx_name)
		try:
			payment.refresh_status()
		except GatewayError:
			frappe.log_error(title=f"Payment Transaction status check failed for {tx_name}")
			continue
		payment._transition_open_status(CANCELLED)


def _resolve_webform_company(settings_doc, reference_doctype: str, reference_name: str) -> str:
	company = None
	if (
		isinstance(reference_doctype, str)
		and isinstance(reference_name, str)
		and frappe.db.exists(reference_doctype, reference_name)
		and frappe.get_meta(reference_doctype).has_field("company")
	):
		company = frappe.db.get_value(reference_doctype, reference_name, "company")
	if not company:
		company = frappe.db.get_value(
			"Payment Gateway Account",
			{"payment_gateway": settings_doc.payment_gateway_name},
			"company",
			order_by="is_default desc, creation asc",
		)
	if not company:
		company = frappe.defaults.get_global_default("default_company") or frappe.db.get_single_value(
			"Global Defaults", "default_company"
		)
	if not company:
		frappe.throw(_("Unable to determine Company for Web Form payment."))
	return company


def issue_standalone_webform_qr(
	*,
	settings_doc,
	reference_doctype: str,
	reference_name: str,
	amount: float,
	currency: str,
	redirect_to: str | None = None,
):
	"""Issue a Payment Transaction for a Frappe Web Form payment redirect."""
	company = _resolve_webform_company(settings_doc, reference_doctype, reference_name)
	safe_redirect = safe_redirect_url(redirect_to)
	with as_administrator():
		return new_payment(
			mode_of_payment=mode_for_provider(settings_doc.provider_name),
			amount=amount,
			currency=currency,
			company=company,
			provider=settings_doc.provider_name,
			payment_gateway=settings_doc.payment_gateway_name,
			gateway_controller=settings_doc.name,
			reference_doctype=reference_doctype,
			reference_name=reference_name,
			remarks=reference_name,
			redirect_to=safe_redirect,
		)


def _state_payload(pr, latest_tx) -> dict:
	provider, _pg, gc = resolve_pr_gateway(pr)
	configured = False
	config_error = None
	if provider and pr.company:
		try:
			_pg, _acct, settings_doc = _get_pr_settings_doc(pr.company, provider, gc)
			settings_doc.client()
			configured = True
		except Exception as error:
			config_error = str(error)

	latest_client = None
	active_client = None
	if latest_tx:
		effective_status = latest_tx.status
		if (
			effective_status in OPEN_STATES
			and latest_tx.expires_at
			and get_datetime(latest_tx.expires_at) < now_datetime()
		):
			effective_status = EXPIRED
		latest_client = latest_tx.as_client_dict() | {"status": effective_status}
		if effective_status in (PENDING, VERIFICATION_PENDING) and latest_tx.qr_string:
			active_client = latest_client

	can_create_pe = frappe.has_permission("Payment Entry", "create")
	payable = (
		pr.docstatus == 1
		and pr.payment_request_type == "Inward"
		and flt(pr.outstanding_amount) > 0
		and pr.status not in ("Paid", "Cancelled")
	)
	latest_status = latest_client["status"] if latest_client else None
	has_open_qr = bool(latest_status in (PENDING, VERIFICATION_PENDING))
	needs_retry = bool(latest_status in RETRYABLE_STATES)

	return {
		"provider": provider,
		"configured": configured,
		"config_error": config_error,
		"payable": payable,
		"can_create_payment": can_create_pe,
		"active_transaction": active_client,
		"latest_transaction": latest_client,
		"show_generate_qr": bool(
			payable and configured and can_create_pe and not has_open_qr and not needs_retry
		),
		"show_view_qr": bool(payable and active_client),
		"show_refresh_status": bool(payable and has_open_qr),
		"show_retry_payment": bool(payable and configured and can_create_pe and needs_retry),
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_payment_request_state(payment_request: str) -> dict:
	frappe.has_permission("Payment Request", "read", throw=True)
	pr = frappe.get_doc("Payment Request", _require_pr_name(payment_request))
	pr.check_permission("read")
	return _state_payload(pr, _latest_pr_transaction(pr.name))


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=60, seconds=60, methods="POST")
def generate_payment_qr(payment_request: str) -> dict:
	return ensure_qr_for_payment_request(payment_request, allow_reuse=True)


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=30, seconds=60, methods="POST")
def retry_payment(payment_request: str) -> dict:
	return ensure_qr_for_payment_request(payment_request, allow_reuse=False)


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=60, seconds=60, methods="POST")
def refresh_payment_status(payment_request: str) -> dict:
	frappe.has_permission("Payment Request", "read", throw=True)
	pr = frappe.get_doc("Payment Request", _require_pr_name(payment_request))
	pr.check_permission("read")
	tx = _latest_pr_transaction(pr.name)
	if tx and tx.status in OPEN_STATES:
		try:
			tx.refresh_status()
		except GatewayError:
			frappe.log_error(title=f"Payment Request status refresh failed for {pr.name}")
		tx.reload()
		pr.reload()
	return _state_payload(pr, tx)
