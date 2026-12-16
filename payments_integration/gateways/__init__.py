"""Registry for digital payment providers."""

import frappe
from frappe import _

from payments_integration.gateways.base import (
	FONEPAY,
	NEPALPAY,
	PROVIDER_SETTINGS_DOCTYPE,
	PaymentProvider,
)
from payments_integration.gateways.fonepay import FonepayProvider
from payments_integration.gateways.nepalpay import NepalPayProvider

PROVIDERS: dict[str, type[PaymentProvider]] = {
	FONEPAY: FonepayProvider,
	NEPALPAY: NepalPayProvider,
}

SETTINGS_TO_PROVIDER: dict[str, str] = {
	settings_dt: provider for provider, settings_dt in PROVIDER_SETTINGS_DOCTYPE.items()
}


def get_provider_class(provider: str) -> type[PaymentProvider]:
	if provider not in PROVIDERS:
		frappe.throw(_("Unsupported payment provider: {0}.").format(provider))
	return PROVIDERS[provider]


def provider_for_settings(settings_doctype: str | None) -> str | None:
	return SETTINGS_TO_PROVIDER.get(settings_doctype or "")


def build_provider(provider: str, settings_doc, *, validate: bool = True) -> PaymentProvider:
	provider_cls = get_provider_class(provider)
	if validate:
		provider_cls.validate_config(settings_doc)
	return provider_cls(settings_doc)
