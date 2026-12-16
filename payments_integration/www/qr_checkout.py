"""Hosted QR checkout page for Payment Request links and B2B Customer Portal."""

import frappe
from frappe import _
from frappe.utils import flt, get_datetime, now_datetime

from payments_integration.checkout import safe_redirect_url, verify_checkout_request
from payments_integration.gateways.base import PAID, PENDING, VERIFICATION_PENDING
from payments_integration.payment_request import resolve_pr_gateway
from payments_integration.payments_integration.doctype.payment_transaction.payment_transaction import qr_svg

no_cache = 1


def _remaining_seconds(expires_at) -> int | None:
	if not expires_at:
		return None
	return max(0, int((get_datetime(expires_at) - now_datetime()).total_seconds()))


def get_context(context):
	context.no_cache = 1
	pr_name = frappe.form_dict.get("pr")
	tx_name = frappe.form_dict.get("tx")
	sig = frappe.form_dict.get("sig")

	try:
		kind, target = verify_checkout_request(pr_name, tx_name, sig)
	except frappe.PermissionError:
		context.error_message = _("This payment link is invalid or has expired.")
		return

	if kind == "pr":
		if not frappe.db.exists("Payment Request", target):
			context.error_message = _("Payment Request {0} was not found.").format(target)
			return
		pr = frappe.get_doc("Payment Request", target)
		if pr.docstatus != 1 or pr.status == "Cancelled":
			context.error_message = _("This Payment Request is no longer active.")
			return
		context.pr = pr.name
		context.sig = sig
		provider, pg_name, gc = resolve_pr_gateway(pr)
		if not provider:
			context.error_message = _("This Payment Request does not use a supported QR gateway.")
			return
		context.provider = provider
		context.currency = pr.currency
		context.reference_label = f"{pr.reference_doctype} {pr.reference_name}"
		context.account_label = pg_name or gc or ""
		if pr.status == PAID or flt(pr.outstanding_amount) <= 0:
			context.paid = True
			context.amount = flt(pr.grand_total)
			return

		context.paid = False
		context.amount = flt(pr.outstanding_amount)
		# Keep GET strictly read-only; if no open QR exists yet, the browser issues one over POST.
		existing = frappe.db.get_value(
			"Payment Transaction",
			{
				"payment_request": pr.name,
				"provider": provider,
				"status": ("in", (PENDING, VERIFICATION_PENDING)),
				"amount": context.amount,
				"expires_at": (">", now_datetime()),
			},
			["qr_string", "expires_at", "payment_gateway", "gateway_controller"],
			as_dict=True,
			order_by="creation desc",
		)
		if existing and existing.qr_string:
			context.account_label = (
				existing.payment_gateway or existing.gateway_controller or context.account_label
			)
			context.qr_svg = qr_svg(existing.qr_string)
			context.expires_at = str(existing.expires_at or "")
			context.remaining_seconds = _remaining_seconds(existing.expires_at)
			context.needs_issue = False
		else:
			context.qr_svg = ""
			context.expires_at = ""
			context.remaining_seconds = None
			context.needs_issue = True
		return

	if not frappe.db.exists("Payment Transaction", target):
		context.error_message = _("Payment Transaction {0} was not found.").format(target)
		return
	tx = frappe.get_doc("Payment Transaction", target)
	context.tx = tx.name
	context.sig = sig
	context.provider = tx.provider
	context.currency = tx.currency
	context.amount = flt(tx.amount)
	context.reference_label = f"{tx.reference_doctype} {tx.reference_name}" if tx.reference_name else tx.name
	context.paid = tx.status == PAID
	context.qr_svg = qr_svg(tx.qr_string) if tx.qr_string and not context.paid else ""
	context.expires_at = str(tx.expires_at or "")
	context.remaining_seconds = _remaining_seconds(tx.expires_at) if not context.paid else None
	context.redirect_to = safe_redirect_url(tx.redirect_to)
	context.needs_issue = False
