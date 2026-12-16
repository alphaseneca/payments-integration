"""Fonepay gateway settings (one record per Fonepay merchant account)."""

from frappe.model.document import Document

from payments_integration.gateways.base import FONEPAY, GatewaySettingsMixin


class FonepaySettings(GatewaySettingsMixin, Document):
	provider_name = FONEPAY
