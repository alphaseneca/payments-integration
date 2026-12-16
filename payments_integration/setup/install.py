import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from payments_integration.gateways.base import FONEPAY, GATEWAYS, NEPALPAY
from payments_integration.setup.uninstall import before_uninstall

MODES = {FONEPAY: FONEPAY, NEPALPAY: NEPALPAY}

CUSTOM_FIELDS = {
	"Mode of Payment": [
		{
			"fieldname": "qr_gateway",
			"fieldtype": "Select",
			"label": "Payment Provider",
			"options": "\n" + "\n".join(GATEWAYS),
			"insert_after": "type",
			"module": "Payments Integration",
		}
	]
}


def after_install():
	after_migrate()


def after_migrate():
	create_custom_fields(CUSTOM_FIELDS, update=True)
	for mode, gateway in MODES.items():
		if not frappe.db.exists("Mode of Payment", mode):
			frappe.get_doc(
				{"doctype": "Mode of Payment", "mode_of_payment": mode, "type": "Bank", "qr_gateway": gateway}
			).insert(ignore_permissions=True)


__all__ = ["CUSTOM_FIELDS", "MODES", "after_install", "after_migrate", "before_uninstall"]
