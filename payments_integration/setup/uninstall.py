"""Uninstallation clean-up for Payments Integration."""

import frappe

from payments_integration.gateways.base import FONEPAY, NEPALPAY

MODES = {FONEPAY: FONEPAY, NEPALPAY: NEPALPAY}


def before_uninstall():
	"""Remove scheduled jobs, Auth credentials, Payment Gateways, Custom Fields, and unused Modes."""
	frappe.db.delete("Scheduled Job Type", {"method": ("like", "payments_integration.%")})
	frappe.db.delete("__Auth", {"doctype": ("in", ("Fonepay Settings", "NepalPay Settings"))})
	_cleanup_payment_gateways()
	_cleanup_custom_fields()
	for mode in MODES:
		_delete_if_unused("Mode of Payment", mode)


def _cleanup_payment_gateways():
	if not frappe.db.table_exists("Payment Gateway"):
		return
	for settings_dt in ("Fonepay Settings", "NepalPay Settings"):
		for pg in frappe.get_all("Payment Gateway", filters={"gateway_settings": settings_dt}, pluck="name"):
			_cleanup_gateway_accounts(pg)
			if not _delete_if_unused("Payment Gateway", pg):
				frappe.db.set_value(
					"Payment Gateway",
					pg,
					{"gateway_settings": None, "gateway_controller": None},
					update_modified=False,
				)


def _cleanup_gateway_accounts(payment_gateway: str):
	if not frappe.db.table_exists("Payment Gateway Account"):
		return
	for pga in frappe.get_all(
		"Payment Gateway Account", filters={"payment_gateway": payment_gateway}, pluck="name"
	):
		if not _delete_if_unused("Payment Gateway Account", pga):
			frappe.db.set_value("Payment Gateway Account", pga, "is_default", 0, update_modified=False)


def _cleanup_custom_fields():
	from payments_integration.setup.install import CUSTOM_FIELDS

	if not frappe.db.table_exists("Custom Field"):
		return
	for dt, fields in CUSTOM_FIELDS.items():
		for df in fields:
			cf_name = frappe.db.get_value("Custom Field", {"dt": dt, "fieldname": df["fieldname"]}, "name")
			if cf_name:
				frappe.delete_doc("Custom Field", cf_name, ignore_permissions=True, ignore_missing=True)
		frappe.clear_cache(doctype=dt)


def _delete_if_unused(doctype, name) -> bool:
	try:
		frappe.delete_doc(doctype, name, ignore_permissions=True, ignore_missing=True)
		return True
	except frappe.LinkExistsError:
		frappe.clear_last_message()
		return False
