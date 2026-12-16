"""Shared lookup, formatting, Integration Request logging, and creation helpers for Payment Transaction."""

import io
import json
import math
import re
from contextlib import contextmanager

import frappe
import pyqrcode
from frappe import _
from frappe.integrations.utils import get_json, json_handler
from frappe.utils import add_to_date, cint, flt, now_datetime

from payments_integration.gateways import get_provider_class, provider_for_settings
from payments_integration.gateways.base import (
	CANCELLED,
	DEFAULT_QR_VALIDITY_MINUTES,
	DYNAMIC_QR,
	EXPIRED,
	FAILED,
	MIN_QR_VALIDITY_MINUTES,
	PAID,
	PROVIDER_SETTINGS_DOCTYPE,
)

MAX_PROVIDER_REF_LEN = 25


def generate_provider_reference(tx) -> str:
	"""Generate a bill-linked or collision-free provider reference (PRN / merchantBillNo)."""
	raw_base = re.sub(r"[^A-Za-z0-9\-]", "", tx._bill_base_reference()) or "PAY"
	min_attempt = cint(tx.flags.get("provider_ref_attempt")) or 1
	# Unlinked POS payments have no unique parent bill, so a random suffix avoids concurrent collisions.
	if (not tx.payment_request and not tx.reference_name) or min_attempt >= 5:
		prefix = raw_base[: MAX_PROVIDER_REF_LEN - 9].rstrip("-") or "POS"
		return f"{prefix}-{frappe.generate_hash(length=8).upper()}"
	filters = {"provider": tx.provider}
	if tx.payment_request:
		filters["payment_request"] = tx.payment_request
	else:
		filters["reference_name"] = tx.reference_name
	attempt = max(frappe.db.count("Payment Transaction", filters) + 1, min_attempt)
	while True:
		suffix = f"-{attempt}"
		prefix = raw_base[: MAX_PROVIDER_REF_LEN - len(suffix)].rstrip("-")
		candidate = f"{prefix}{suffix}"
		if not frappe.db.exists("Payment Transaction", {"provider_reference": candidate}):
			return candidate
		attempt += 1


def gateway_of(mode_of_payment: str) -> str | None:
	"""Return the configured digital payment provider for a Mode of Payment."""
	return (
		frappe.get_cached_value("Mode of Payment", mode_of_payment, "qr_gateway") if mode_of_payment else None
	)


def mode_for_provider(provider: str) -> str | None:
	"""Return an enabled Mode of Payment linked to the given provider."""
	return frappe.db.get_value("Mode of Payment", {"qr_gateway": provider, "enabled": 1}, "name")


def create_integration_request(tx, *, output: dict | None = None, url: str | None = None) -> str:
	"""Create a standard Frappe Integration Request log aligned with the payments app."""
	ref_doctype = "Payment Request" if tx.payment_request else tx.reference_doctype
	ref_docname = tx.payment_request or tx.reference_name
	payload = {
		"payment_transaction": tx.name,
		"provider_reference": tx.provider_reference,
		"amount": flt(tx.amount),
		"currency": tx.currency,
		"company": tx.company,
		"payment_gateway": tx.payment_gateway,
		"gateway_controller": tx.gateway_controller,
		"mode_of_payment": tx.mode_of_payment,
		"payment_request": tx.payment_request,
		"reference_doctype": tx.reference_doctype,
		"reference_docname": tx.reference_name,
		"method": tx.method,
		"redirect_to": tx.redirect_to,
	}
	ir = frappe.get_doc(
		{
			"doctype": "Integration Request",
			"integration_request_service": tx.provider,
			"is_remote_request": 1,
			"request_description": f"{tx.provider} Dynamic QR",
			"status": "Queued",
			"url": url,
			"reference_doctype": ref_doctype,
			"reference_docname": ref_docname,
			"data": get_json(payload),
			"output": json.dumps(output, default=json_handler) if output is not None else None,
		}
	).insert(ignore_permissions=True)
	return ir.name


def update_integration_request(tx, status: str, payload: dict | None = None) -> None:
	"""Sync Payment Transaction terminal state into its linked Integration Request."""
	ir_name = tx.integration_request or frappe.db.get_value(tx.doctype, tx.name, "integration_request")
	if not ir_name or not frappe.db.exists("Integration Request", ir_name):
		return
	ir = frappe.get_doc("Integration Request", ir_name)
	if status == PAID:
		ir.handle_success(
			payload if payload is not None else {"status": PAID, "transaction_id": tx.transaction_id}
		)
	elif status == FAILED:
		ir.handle_failure(payload if payload is not None else {"status": FAILED})
	elif status in (CANCELLED, EXPIRED) and ir.status in ("", "Queued", "Authorized"):
		ir.db_set("status", "Cancelled", update_modified=False)
	elif payload is not None:
		ir.db_set("output", json.dumps(payload, default=json_handler), update_modified=False)


def resolve_gateway_for_provider(company: str, provider: str, payment_gateway: str | None = None):
	"""Return (payment_gateway_name, payment_account, settings_doc) for (company, provider)."""
	settings_doctype = PROVIDER_SETTINGS_DOCTYPE.get(provider)
	if not settings_doctype:
		frappe.throw(_("Unsupported payment provider: {0}.").format(provider))

	if payment_gateway and frappe.db.exists("Payment Gateway", payment_gateway):
		pg = frappe.get_cached_doc("Payment Gateway", payment_gateway)
		if pg.gateway_settings == settings_doctype and pg.gateway_controller:
			payment_account = frappe.db.get_value(
				"Payment Gateway Account",
				{"payment_gateway": payment_gateway, "company": company},
				"payment_account",
			)
			if (
				not payment_account
				and frappe.db.count("Company") > 1
				and frappe.db.exists("Payment Gateway Account", {"payment_gateway": payment_gateway})
			):
				frappe.throw(
					_("Payment Gateway {0} is not configured for {1}.").format(payment_gateway, company),
					title=_("Gateway Configuration Missing"),
				)
			return (
				payment_gateway,
				payment_account,
				frappe.get_cached_doc(settings_doctype, pg.gateway_controller),
			)

	gateways = frappe.get_all(
		"Payment Gateway",
		filters={"gateway_settings": settings_doctype},
		fields=["name", "gateway_controller"],
	)
	gateway_map = {g.name: g.gateway_controller for g in gateways if g.gateway_controller}
	if gateway_map:
		pga = frappe.db.get_value(
			"Payment Gateway Account",
			{"company": company, "payment_gateway": ("in", list(gateway_map))},
			["payment_gateway", "payment_account"],
			as_dict=True,
			order_by="is_default desc, creation asc",
		)
		if pga:
			controller = gateway_map[pga.payment_gateway]
			return (
				pga.payment_gateway,
				pga.payment_account,
				frappe.get_cached_doc(settings_doctype, controller),
			)

	# Single-company fallback for POS or minimal setups without a Payment Gateway Account row yet.
	if frappe.db.count("Company") <= 1:
		controller = frappe.db.get_value(settings_doctype, {"enabled": 1}, "name", order_by="creation asc")
		if controller:
			gw_name = f"{provider}-{controller}"
			mode_name = mode_for_provider(provider)
			payment_account = (
				frappe.db.get_value(
					"Mode of Payment Account", {"parent": mode_name, "company": company}, "default_account"
				)
				if mode_name
				else None
			)
			return (
				gw_name if frappe.db.exists("Payment Gateway", gw_name) else None,
				payment_account,
				frappe.get_cached_doc(settings_doctype, controller),
			)

	frappe.throw(
		_("No enabled {0} configuration was found for {1}.").format(settings_doctype, company),
		title=_("Gateway Configuration Missing"),
	)


def qr_svg(payload: str, scale: int = 6) -> str:
	"""Render a QR payload string as a responsive inline SVG with viewBox and quiet zone."""
	buffer = io.BytesIO()
	pyqrcode.create(payload, error="M").svg(
		buffer, scale=scale, background="#fff", xmldecl=False, svgns=True, omithw=True
	)
	return buffer.getvalue().decode()


@contextmanager
def as_administrator():
	"""Temporarily elevate session user to Administrator for background/webhook settlements."""
	user = frappe.session.user
	frappe.session.user = "Administrator"
	frappe.local.user_perms = None
	frappe.local.role_permissions = {}
	try:
		yield
	finally:
		frappe.session.user = user
		frappe.local.user_perms = None
		frappe.local.role_permissions = {}


def _resolve_provider(mode_of_payment: str | None, provider: str | None, payment_gateway: str | None) -> str:
	resolved = provider
	if not resolved and payment_gateway:
		gs = frappe.db.get_value("Payment Gateway", payment_gateway, "gateway_settings")
		resolved = provider_for_settings(gs)
	if not resolved and mode_of_payment:
		resolved = gateway_of(mode_of_payment)
	if not resolved:
		frappe.throw(_("{0} is not a digital payment method.").format(mode_of_payment or ""))
	return resolved


def new_payment(
	mode_of_payment: str | None,
	amount,
	currency: str,
	company: str,
	*,
	provider: str | None = None,
	payment_gateway: str | None = None,
	gateway_controller: str | None = None,
	**values,
):
	"""Create and issue a new Payment Transaction dynamic QR attempt."""
	resolved_provider = _resolve_provider(mode_of_payment, provider, payment_gateway)
	remarks_val = values.get("remarks")
	if remarks_val is not None and not isinstance(remarks_val, str):
		frappe.throw(_("Valid remarks are required."), frappe.ValidationError)
	numeric_amount = flt(amount)
	if not math.isfinite(numeric_amount) or numeric_amount <= 0:
		frappe.throw(_("The payment amount must be greater than zero."))
	get_provider_class(resolved_provider).validate_currency(currency)

	if gateway_controller:
		settings_dt = PROVIDER_SETTINGS_DOCTYPE[resolved_provider]
		settings_doc = frappe.get_cached_doc(settings_dt, gateway_controller)
		resolved_pg = payment_gateway or settings_doc.payment_gateway_name
	else:
		resolved_pg, _acct, settings_doc = resolve_gateway_for_provider(
			company, resolved_provider, payment_gateway=payment_gateway
		)
	settings_doc.client()

	resolved_mode = mode_of_payment or mode_for_provider(resolved_provider)
	validity = max(
		cint(settings_doc.get("qr_validity")) or DEFAULT_QR_VALIDITY_MINUTES, MIN_QR_VALIDITY_MINUTES
	)
	doc_dict = {
		"doctype": "Payment Transaction",
		"provider": resolved_provider,
		"payment_gateway": resolved_pg,
		"gateway_settings": settings_doc.doctype,
		"gateway_controller": settings_doc.name,
		"company": company,
		"method": DYNAMIC_QR,
		"mode_of_payment": resolved_mode,
		"amount": flt(amount),
		"currency": currency,
		"expires_at": add_to_date(now_datetime(), minutes=validity),
		**values,
	}

	payment = None
	for attempt in range(1, 7):
		payment = frappe.get_doc(dict(doc_dict))
		payment.flags.provider_ref_attempt = attempt
		frappe.db.savepoint("ptx_insert")
		try:
			payment.insert(ignore_permissions=True)
		except frappe.UniqueValidationError:
			frappe.db.rollback(save_point="ptx_insert")
			if attempt == 6:
				raise
		else:
			frappe.db.release_savepoint("ptx_insert")
			break

	payment.issue()
	payment.reload()
	return payment
