"""QR payments at the till: ERPNext's Point of Sale page."""

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit

from payments_integration.payments_integration.doctype.payment_transaction import payment_transaction


def boot_session(bootinfo):
	"""Modes of payment collected by QR, for the Point of Sale page."""
	if frappe.session.user == "Guest":
		return
	bootinfo.qr_payment_modes = frappe.get_all(
		"Mode of Payment", filters={"qr_gateway": ("is", "set"), "enabled": 1}, pluck="name"
	)


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=60, seconds=60, methods="POST")
def start_payment(
	mode_of_payment: str, amount: float, pos_profile: str | None = None, remarks: str | None = None
) -> dict:
	"""Issue a dynamic QR for an amount at the till, settled to the till company's bank."""
	frappe.has_permission("Payment Transaction", "create", throw=True)
	if not isinstance(mode_of_payment, str) or not mode_of_payment.strip():
		frappe.throw(_("Valid Mode of Payment is required."), frappe.ValidationError)
	if remarks is not None and not isinstance(remarks, str):
		frappe.throw(_("Valid remarks are required."), frappe.ValidationError)
	company = till_company(pos_profile)
	currency = frappe.get_cached_value("Company", company, "default_currency")
	payment = payment_transaction.new_payment(mode_of_payment, amount, currency, company, remarks=remarks)
	return payment.as_display_dict()


def till_company(pos_profile: str | None) -> str:
	if pos_profile is not None:
		if not isinstance(pos_profile, str) or not pos_profile.strip():
			frappe.throw(_("Valid POS Profile is required."), frappe.ValidationError)
		ptype = "select" if frappe.only_has_select_perm("POS Profile") else "read"
		frappe.has_permission("POS Profile", ptype, doc=pos_profile, throw=True)
		company = frappe.db.get_value("POS Profile", pos_profile, "company")
		if not company:
			frappe.throw(_("POS Profile {0} was not found.").format(pos_profile), frappe.DoesNotExistError)
		return company
	company = frappe.defaults.get_user_default("company") or frappe.db.get_single_value(
		"Global Defaults", "default_company"
	)
	if not company:
		frappe.throw(_("Set a default Company before starting a POS payment."))
	ptype = "select" if frappe.only_has_select_perm("Company") else "read"
	frappe.has_permission("Company", ptype, doc=company, throw=True)
	return company
