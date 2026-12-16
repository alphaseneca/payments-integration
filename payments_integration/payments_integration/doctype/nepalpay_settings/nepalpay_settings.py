"""NepalPay gateway settings (one record per NepalPay merchant account)."""

from frappe.model.document import Document

from payments_integration.gateways.base import NEPALPAY, GatewaySettingsMixin


class NepalPaySettings(GatewaySettingsMixin, Document):
	provider_name = NEPALPAY
