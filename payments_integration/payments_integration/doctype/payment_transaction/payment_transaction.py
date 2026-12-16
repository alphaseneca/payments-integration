"""Payment Transaction: individual dynamic QR attempt and authoritative settlement record."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.rate_limiter import rate_limit
from frappe.utils import add_to_date, get_datetime, now_datetime

from payments_integration.gateways.base import (
	CANCELLED,
	CLOSED_STATES,
	CREATED,
	DYNAMIC_QR,
	EXPIRED,
	FAILED,
	OPEN_STATES,
	PAID,
	PENDING,
	PROVIDER_SETTINGS_DOCTYPE,
	VERIFICATION_PENDING,
	GatewayError,
	PaymentStatus,
)
from payments_integration.payments_integration.doctype.payment_transaction.helpers import (
	MAX_PROVIDER_REF_LEN,
	as_administrator,
	create_integration_request,
	gateway_of,
	generate_provider_reference,
	mode_for_provider,
	new_payment,
	qr_svg,
	resolve_gateway_for_provider,
	update_integration_request,
)
from payments_integration.payments_integration.doctype.payment_transaction.qr_listener import start_listener
from payments_integration.payments_integration.doctype.payment_transaction.settlement import (
	apply_paid,
	link_invoice_payments,
	unlink_invoice_payments,
	unlink_payment_entry,
)

EDITABLE = ("remarks",)
# Owner's rules: a scanned QR is checked once after 2 minutes; after a payment notice the
# provider is asked at once and, if it does not confirm yet, once more 30 seconds later.
SCAN_WAIT_SECONDS = 120
NOTICE_RECHECK_SECONDS = 30
# An unreachable provider is asked again each minute, until this long after the QR expired.
RETRY_SECONDS = 60
RETRY_AFTER_EXPIRY_MINUTES = 15


class PaymentTransaction(Document):
	"""Controller for Payment Transaction dynamic QR attempts and settlement state."""

	def validate(self):
		if self.is_new():
			self.update(
				{
					"status": CREATED,
					"method": DYNAMIC_QR,
					"transaction_id": None,
					"paid_at": None,
					"payment_entry": None,
				}
			)
			if not self.provider_reference:
				self.provider_reference = generate_provider_reference(self)
			return
		before = self.get_doc_before_save()
		changed = [
			df.label or df.fieldname
			for df in self.meta.fields
			if df.fieldname not in EDITABLE
			and df.fieldtype not in ("Section Break", "Column Break", "Tab Break")
			and before
			and self.get(df.fieldname) != before.get(df.fieldname)
		]
		if changed:
			frappe.throw(
				_("Only the payment gateway can change a Payment Transaction's {0}.").format(
					", ".join(changed)
				)
			)

	def _linked_invoice(self) -> str | None:
		if self.reference_doctype == "Sales Invoice" and self.reference_name:
			return self.reference_name
		if self.reference_doctype == "Sales Order" and self.reference_name:
			return frappe.db.get_value(
				"Sales Invoice Item",
				{"sales_order": self.reference_name, "docstatus": 1},
				"parent",
			)
		return None

	def _bill_base_reference(self) -> str:
		return self._linked_invoice() or self.reference_name or self.payment_request or "POS"

	def get_settings_doc(self):
		"""Return the cached provider settings document for this transaction."""
		settings_dt = self.gateway_settings or PROVIDER_SETTINGS_DOCTYPE.get(self.provider)
		if not settings_dt or not self.gateway_controller:
			frappe.throw(_("Gateway configuration is missing on Payment Transaction {0}.").format(self.name))
		return frappe.get_cached_doc(settings_dt, self.gateway_controller)

	def get_client(self):
		"""Return an initialized PaymentProvider client for this transaction."""
		return self.get_settings_doc().client()

	def _qr_remarks(self) -> tuple[str, str]:
		primary = (
			self._linked_invoice() or self.remarks or self.reference_name or self.payment_request or self.name
		)
		secondary = (
			self.payment_request
			if self.payment_request and self.payment_request != primary
			else (self.provider_reference or self.name)
		)
		return primary, secondary

	def issue(self):
		"""Request a dynamic QR from the configured payment provider and log an Integration Request."""
		primary, secondary = self._qr_remarks()
		ref_id = self.provider_reference or self.name
		client = self.get_client()
		try:
			issued = client.create_qr(ref_id, self.amount, primary, secondary)
		except GatewayError as error:
			ir_name = create_integration_request(self, url=client.base_url)
			self.db_set({"status": FAILED, "integration_request": ir_name})
			update_integration_request(self, FAILED, {"error": str(error)})
			frappe.throw(str(error), title=_("{0} Error").format(self.provider))
		ir_name = create_integration_request(self, output=issued.raw, url=client.base_url)
		self.db_set(
			{
				"status": PENDING,
				"integration_request": ir_name,
				"qr_string": issued.qr_string,
				"gateway_reference": issued.gateway_reference,
				"listener_url": issued.listener_url,
				"next_check_at": self.expires_at,
			}
		)
		start_listener()

	def _lock_for_update(self, pr_name: str | None = None) -> None:
		# Always lock Payment Request before Payment Transaction to match ensure_qr/on_cancel order.
		target_pr = pr_name if pr_name is not None else self.payment_request
		if target_pr:
			frappe.db.get_value("Payment Request", target_pr, "name", for_update=True)
		frappe.db.get_value(self.doctype, self.name, "name", for_update=True)

	def _transition_open_status(self, target_status: str) -> str:
		pr_name = self.payment_request or frappe.db.get_value(self.doctype, self.name, "payment_request")
		self._lock_for_update(pr_name)
		self.reload()
		if self.status in OPEN_STATES:
			self.db_set("status", target_status)
			update_integration_request(self, target_status)
			self.publish_update()
		return self.status

	def apply_status(self, result: PaymentStatus) -> str:
		"""Apply an authoritative gateway status idempotently under a row lock."""
		pr_name = self.payment_request or frappe.db.get_value(self.doctype, self.name, "payment_request")
		self._lock_for_update(pr_name)
		self.reload()
		if self.status not in (*OPEN_STATES, *CLOSED_STATES):
			return self.status

		if result.status == PAID:
			apply_paid(self, result, closed=self.status in CLOSED_STATES)
			update_integration_request(self, PAID, result.raw)
		elif result.status in (FAILED, VERIFICATION_PENDING) and self.status in OPEN_STATES:
			self.db_set("status", result.status)
			update_integration_request(self, result.status, result.raw)
		self.publish_update()
		return self.status

	def _emit_paid_realtime(self):
		payload = {
			"name": self.name,
			"provider_reference": self.provider_reference,
			"payment_request": self.payment_request,
		}
		for event in ("payment_transaction_paid", "qr_payment_paid"):
			self._publish(event, payload)

	def publish_update(self):
		"""Tell open QR windows about a scan or a status change."""
		self._publish("payment_transaction_update", self.as_client_dict())

	def _publish(self, event: str, payload: dict):
		if self.owner:
			frappe.publish_realtime(event, payload, user=self.owner, after_commit=True)
		frappe.publish_realtime(event, payload, doctype=self.doctype, docname=self.name, after_commit=True)
		if self.payment_request:
			frappe.publish_realtime(
				event, payload, doctype="Payment Request", docname=self.payment_request, after_commit=True
			)

	def record_scan(self):
		"""The provider reports the QR scanned: check it once, 2 minutes from now."""
		if self.status not in OPEN_STATES or self.payment_notice_at:
			return
		now = now_datetime()
		self.db_set({"scanned_at": now, "next_check_at": add_to_date(now, seconds=SCAN_WAIT_SECONDS)})
		self.publish_update()

	def record_refusal(self):
		"""The customer turned the payment down in the app; the QR can be scanned again."""
		if self.status not in OPEN_STATES or self.payment_notice_at:
			return
		self.db_set({"scanned_at": None, "next_check_at": self.expires_at})
		self.publish_update()

	def record_payment_notice(self, amount: float | None):
		"""The provider reports the QR paid: verify it with the provider now.

		A notice for a closed QR code is kept too, so run_due_check verifies it once.
		"""
		if self.status not in (*OPEN_STATES, *CLOSED_STATES):
			return
		values = {"payment_notice_at": now_datetime(), "payment_notice_amount": amount}
		if self.status in OPEN_STATES:
			values["next_check_at"] = now_datetime()
		self.db_set(values)

	def run_due_check(self) -> str:
		"""Ask the provider once and apply the owner's rules to an unpaid answer."""
		late_notice = self.status in CLOSED_STATES and self.payment_notice_at
		if self.status not in OPEN_STATES and not late_notice:
			return self.status
		try:
			result = self._query_provider()
		except GatewayError:
			frappe.log_error(title=f"Payment Transaction status check failed for {self.name}")
			if not late_notice:
				self._retry_later()
			return self.status
		if result and result.status == PAID:
			if result.amount is None and self.payment_notice_amount:
				# Fonepay's status API has no amount; its payment notice has.
				result.amount = self.payment_notice_amount
			return self.apply_status(result)
		if late_notice:
			return self.status
		return self._close_unpaid()

	def _retry_later(self):
		self._transition_open_status(VERIFICATION_PENDING)
		give_up = add_to_date(
			get_datetime(self.expires_at or now_datetime()), minutes=RETRY_AFTER_EXPIRY_MINUTES
		)
		retry_at = add_to_date(now_datetime(), seconds=RETRY_SECONDS)
		self.db_set("next_check_at", retry_at if retry_at < give_up else None)

	def _close_unpaid(self) -> str:
		now = now_datetime()
		if self.payment_notice_at:
			recheck_at = add_to_date(get_datetime(self.payment_notice_at), seconds=NOTICE_RECHECK_SECONDS)
			if now < recheck_at:
				self.db_set("next_check_at", recheck_at)
				return self.status
		expired = bool(self.expires_at and get_datetime(self.expires_at) <= now)
		if not (self.payment_notice_at or self.scanned_at or expired):
			# A retry after the provider was unreachable: wait for a notice or the expiry again.
			self.db_set("next_check_at", self.expires_at)
			return self.status
		return self._transition_open_status(EXPIRED if expired else CANCELLED)

	def refresh_status(self) -> str:
		"""Ask the provider once (a user's request), then expire the transaction if its QR expired."""
		if self.status not in OPEN_STATES:
			return self.status
		try:
			result = self._query_provider()
		except GatewayError:
			self._transition_open_status(VERIFICATION_PENDING)
			raise
		if result:
			self.apply_status(result)
		# Expire only after the provider has had its say: a QR paid in its last seconds stays payable.
		if self.status in OPEN_STATES and self.expires_at and get_datetime(self.expires_at) < now_datetime():
			self._transition_open_status(EXPIRED)
		return self.status

	def _query_provider(self) -> PaymentStatus | None:
		client = self.get_client()
		reference = self.get(client.status_reference_field)
		return client.get_status(reference) if reference else None

	def remaining_seconds(self) -> int | None:
		if not self.expires_at:
			return None
		return max(0, int((get_datetime(self.expires_at) - now_datetime()).total_seconds()))

	def as_client_dict(self) -> dict:
		"""Return client-safe fields without raw gateway credentials or payloads."""
		return {
			"name": self.name,
			"provider_reference": self.provider_reference,
			"status": self.status,
			"amount": self.amount,
			"currency": self.currency,
			"provider": self.provider,
			"payment_gateway": self.payment_gateway,
			"method": self.method,
			"mode_of_payment": self.mode_of_payment,
			"payment_request": self.payment_request,
			"transaction_id": self.transaction_id,
			"payment_entry": self.payment_entry,
			"expires_at": self.expires_at,
			"remaining_seconds": self.remaining_seconds(),
			"scanned": bool(self.scanned_at),
		}

	def as_display_dict(self) -> dict:
		"""Return client-safe display payload including rendered QR SVG and capabilities."""
		client = self.get_client()
		return self.as_client_dict() | {
			"svg": qr_svg(self.qr_string) if self.qr_string else "",
			"qr_string": self.qr_string,
			"account_label": self.payment_gateway or self.gateway_controller,
			"listener_url": self.listener_url,
			"takes_customer_tokens": client.takes_customer_tokens,
			"supports_status_poll": client.capabilities.status_poll,
		}


def _own_payment(name: str) -> PaymentTransaction:
	if frappe.session.user == "Guest":
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	if not isinstance(name, str) or not name.strip():
		frappe.throw(_("Valid Payment Transaction name is required."), frappe.ValidationError)
	frappe.has_permission("Payment Transaction", "read", throw=True)
	payment = frappe.get_doc("Payment Transaction", name)
	payment.check_permission("read")
	if payment.owner != frappe.session.user:
		payment.check_permission("write")
	return payment


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=120, seconds=60, methods="POST")
def get_status(name: str) -> dict:
	"""Refresh status from the payment provider and return the client-safe dict."""
	payment = _own_payment(name)
	try:
		payment.refresh_status()
	except GatewayError:
		frappe.log_error(title=f"Payment Transaction status check failed for {payment.name}")
	payment.reload()
	return payment.as_client_dict()


@frappe.whitelist(methods=["GET", "POST"])
def get_display(name: str) -> dict:
	"""Return the QR display payload for a Payment Transaction owned by or writable by the user."""
	payment = _own_payment(name)
	return payment.as_display_dict()


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=60, seconds=60, methods="POST")
def cancel(name: str) -> dict:
	"""Cancel an unpaid Payment Transaction after asking the provider once.

	A payment made in the last seconds is kept. If the provider cannot be reached, the
	transaction stays open for the scheduled check, so a real payment is never lost.
	"""
	payment = _own_payment(name)
	try:
		payment.refresh_status()
	except GatewayError:
		frappe.log_error(title=f"Payment Transaction status check failed for {payment.name}")
		payment.reload()
		return payment.as_client_dict()
	# Changes open states only; Paid, Failed and Expired are kept.
	payment._transition_open_status(CANCELLED)
	return payment.as_client_dict()


__all__ = [
	"EDITABLE",
	"MAX_PROVIDER_REF_LEN",
	"PaymentTransaction",
	"as_administrator",
	"cancel",
	"create_integration_request",
	"gateway_of",
	"get_display",
	"get_status",
	"link_invoice_payments",
	"mode_for_provider",
	"new_payment",
	"qr_svg",
	"resolve_gateway_for_provider",
	"unlink_invoice_payments",
	"unlink_payment_entry",
	"update_integration_request",
]
