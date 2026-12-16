"""Signed checkout URLs and guest-safe status endpoint for Payment Request QR checkout."""

import hashlib
import hmac
import time
from urllib.parse import quote, urlparse

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import flt, get_url
from frappe.utils.password import get_encryption_key

from payments_integration.gateways.base import OPEN_STATES, PAID
from payments_integration.payments_integration.doctype.payment_transaction.payment_transaction import (
	as_administrator,
	qr_svg,
)

CHECKOUT_LINK_TTL_SECONDS = 7 * 24 * 3600


def _signing_secret() -> bytes:
	key = get_encryption_key() or frappe.local.conf.get("secret_key")
	if not key:
		frappe.throw(_("Site encryption key is not configured."), frappe.PermissionError)
	return str(key).encode()


def _checkout_hmac(target: str, kind: str, exp: int) -> str:
	return hmac.new(
		_signing_secret(), f"qr_checkout:{kind}:{target}:{exp}".encode(), hashlib.sha256
	).hexdigest()


def sign_checkout_token(
	target: str, kind: str = "pr", *, ttl_seconds: int = CHECKOUT_LINK_TTL_SECONDS
) -> str:
	"""Create an expiring HMAC token for a hosted checkout link."""
	exp = int(time.time()) + int(ttl_seconds)
	return f"{exp}.{_checkout_hmac(target, kind, exp)}"


def verify_checkout_token(target: str, token: str, kind: str = "pr") -> bool:
	"""Verify an HMAC checkout token and enforce its embedded expiry timestamp."""
	if (
		not isinstance(target, str)
		or not isinstance(token, str)
		or not isinstance(kind, str)
		or not target
		or not token
	):
		return False
	exp_str, sep, digest = token.partition(".")
	if not sep or not exp_str.isdigit() or not digest:
		return False
	exp = int(exp_str)
	if exp < int(time.time()):
		return False
	expected = _checkout_hmac(target, kind, exp)
	return hmac.compare_digest(expected, digest)


def safe_redirect_url(url: str | None) -> str | None:
	"""Return url only if it is a safe relative path or matches the current site origin."""
	if not isinstance(url, str):
		return None
	target = url.strip()
	if not target or any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
		return None
	parsed = urlparse(target)
	if not parsed.scheme and not parsed.netloc:
		path_part = target.split("?", 1)[0].split("#", 1)[0]
		if target.startswith(("//", "/\\")) or "\\" in path_part:
			return None
		return target if target.startswith("/") else None
	site = urlparse(get_url())
	if (
		parsed.scheme in ("http", "https")
		and parsed.netloc == site.netloc
		and not parsed.username
		and not parsed.password
	):
		return target
	return None


def verify_checkout_request(pr: str | None, tx: str | None, sig: str | None) -> tuple[str, str]:
	"""Validate mutual exclusivity, types, and HMAC signature for public checkout calls."""
	if bool(pr) == bool(tx):
		frappe.throw(_("Invalid or expired checkout link."), frappe.PermissionError)
	kind, target = ("pr", pr) if pr else ("tx", tx)
	if (
		not isinstance(target, str)
		or not isinstance(sig, str)
		or not verify_checkout_token(target, sig, kind=kind)
	):
		frappe.throw(_("Invalid or expired checkout link."), frappe.PermissionError)
	return kind, target


def checkout_url_for_pr(payment_request: str) -> str:
	sig = sign_checkout_token(payment_request, kind="pr")
	return get_url(f"/qr_checkout?pr={quote(payment_request, safe='')}&sig={quote(sig, safe='')}")


def checkout_url_for_gateway_kwargs(settings_doc, **kwargs) -> str:
	ref_dt = kwargs.get("reference_doctype")
	ref_dn = kwargs.get("reference_docname")
	if ref_dt == "Payment Request" and ref_dn:
		return checkout_url_for_pr(ref_dn)
	if ref_dt and ref_dn:
		from payments_integration.payment_request import issue_standalone_webform_qr

		payment = issue_standalone_webform_qr(
			settings_doc=settings_doc,
			reference_doctype=ref_dt,
			reference_name=ref_dn,
			amount=flt(kwargs.get("amount")),
			currency=kwargs.get("currency") or "NPR",
			redirect_to=kwargs.get("redirect_to"),
		)
		sig = sign_checkout_token(payment.name, kind="tx")
		return get_url(f"/qr_checkout?tx={quote(payment.name, safe='')}&sig={quote(sig, safe='')}")
	frappe.throw(_("Missing payment reference to generate checkout URL."))


def _checkout_qr_svg(tx_doc) -> str:
	return qr_svg(tx_doc.qr_string) if tx_doc.qr_string and tx_doc.status in OPEN_STATES else ""


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=30, seconds=60, methods="POST")
def issue_checkout_qr(pr: str, sig: str = "") -> dict:
	"""Issue or reuse an active Payment Transaction over POST for a signed Payment Request link."""
	_kind, pr_name = verify_checkout_request(pr, None, sig)
	if not frappe.db.exists("Payment Request", pr_name):
		frappe.throw(_("Payment Request not found."), frappe.DoesNotExistError)
	pr_doc = frappe.get_doc("Payment Request", pr_name)
	if pr_doc.docstatus != 1 or pr_doc.status == "Cancelled":
		frappe.throw(_("This Payment Request is no longer active."))
	if pr_doc.status == PAID or flt(pr_doc.outstanding_amount) <= 0:
		return {"paid": True, "amount": flt(pr_doc.grand_total), "currency": pr_doc.currency, "qr_svg": ""}

	from payments_integration.payment_request import ensure_qr_for_payment_request

	with as_administrator():
		qr = ensure_qr_for_payment_request(pr_doc.name, allow_reuse=True, bypass_permissions=True)
	if qr["status"] == PAID:
		return {"paid": True, "amount": flt(pr_doc.grand_total), "currency": pr_doc.currency, "qr_svg": ""}
	return {
		"paid": False,
		"amount": flt(qr["amount"]),
		"currency": qr["currency"],
		"account_label": qr.get("account_label") or "",
		"expires_at": str(qr.get("expires_at") or ""),
		"remaining_seconds": qr.get("remaining_seconds"),
		"qr_svg": qr.get("svg") or "",
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=120, seconds=60, methods="POST")
def get_checkout_status(pr: str | None = None, tx: str | None = None, sig: str = "") -> dict:
	"""Public status read, authenticated by HMAC signature. It never calls the provider."""
	kind, target = verify_checkout_request(pr, tx, sig)

	if kind == "pr":
		if not frappe.db.exists("Payment Request", target):
			frappe.throw(_("Payment Request not found."), frappe.DoesNotExistError)
		doc = frappe.get_doc("Payment Request", target)
		tx_name = frappe.db.get_value(
			"Payment Transaction",
			{"payment_request": target},
			"name",
			order_by="creation desc",
		)
		tx_doc = frappe.get_doc("Payment Transaction", tx_name) if tx_name else None
		tx_state = tx_doc.status if tx_doc else None
		paid = doc.status == PAID or tx_state == PAID
		return {
			"pr_status": doc.status,
			"tx_status": tx_state,
			"paid": paid,
			"amount": flt(doc.outstanding_amount) if not paid else flt(doc.grand_total),
			"currency": doc.currency,
			"expires_at": str(tx_doc.expires_at) if tx_doc and tx_doc.expires_at else None,
			"remaining_seconds": tx_doc.remaining_seconds() if tx_doc else None,
			"qr_svg": _checkout_qr_svg(tx_doc) if tx_doc else "",
			"scanned": bool(tx_doc and tx_doc.scanned_at),
		}

	if not frappe.db.exists("Payment Transaction", target):
		frappe.throw(_("Payment Transaction not found."), frappe.DoesNotExistError)
	tx_doc = frappe.get_doc("Payment Transaction", target)
	return {
		"pr_status": tx_doc.status,
		"tx_status": tx_doc.status,
		"paid": tx_doc.status == PAID,
		"amount": flt(tx_doc.amount),
		"currency": tx_doc.currency,
		"expires_at": str(tx_doc.expires_at) if tx_doc.expires_at else None,
		"remaining_seconds": tx_doc.remaining_seconds(),
		"qr_svg": _checkout_qr_svg(tx_doc),
		"redirect_to": safe_redirect_url(tx_doc.redirect_to),
		"scanned": bool(tx_doc.scanned_at),
	}
