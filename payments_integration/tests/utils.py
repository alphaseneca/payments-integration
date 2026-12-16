"""Test bootstrap and factories for Payments Integration."""

import frappe
from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request as erp_make_pr
from frappe.tests import IntegrationTestCase
from frappe.utils import getdate

TEST_COMPANY = "_Test Payments Company"
TEST_ITEM = "_Test QR Service"
FONEPAY_NAME = "_Test Fonepay"
FONEPAY_PG = f"Fonepay-{FONEPAY_NAME}"
NEPALPAY_NAME = "_Test NepalPay"
NEPALPAY_PG = f"NepalPay-{NEPALPAY_NAME}"

FONEPAY_CONFIG = {
	"gateway_name": FONEPAY_NAME,
	"enabled": 1,
	"environment": "Sandbox",
	"api_base_url": "https://93.184.216.34",
	"merchant_id": "fonepay123",
	"api_username": "merchant",
	"api_password": "password",
	"merchant_secret": "fonepay",
}


class PaymentsTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._original_pga_defaults = frappe.db.get_all(
			"Payment Gateway Account",
			filters={"company": company(), "is_default": 1},
			pluck="name",
		)
		frappe.db.sql(
			"UPDATE `tabPayment Gateway Account` SET is_default = 0 WHERE company = %s",
			(company(),),
		)
		pga = ensure_fonepay_gateway_account()
		frappe.db.set_value("Payment Gateway Account", pga, "is_default", 1, update_modified=False)
		frappe.db.set_value("Fonepay Settings", FONEPAY_NAME, "enabled", 1, update_modified=False)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.db.sql(
			"UPDATE `tabPayment Gateway Account` SET is_default = 0 WHERE company = %s",
			(company(),),
		)
		if getattr(cls, "_original_pga_defaults", None):
			for name in cls._original_pga_defaults:
				frappe.db.set_value("Payment Gateway Account", name, "is_default", 1, update_modified=False)
		frappe.db.commit()
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		super().tearDown()


def before_tests():
	frappe.clear_cache()
	frappe.set_user("Administrator")
	ensure_company()
	has_default = frappe.db.exists("Payment Gateway Account", {"company": company(), "is_default": 1})
	ensure_fonepay_gateway_account(is_default=0 if has_default else 1)
	frappe.db.commit()


def ensure_company():
	if frappe.db.get_single_value("Global Defaults", "default_company"):
		return
	from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

	year = getdate().year
	setup_complete(
		{
			"language": "English",
			"country": "Nepal",
			"timezone": "Asia/Kathmandu",
			"currency": "NPR",
			"full_name": "Test Administrator",
			"email": "test@example.com",
			"password": "test",
			"company_name": TEST_COMPANY,
			"company_abbr": "_TPC",
			"chart_of_accounts": "Standard",
			"fy_start_date": f"{year}-01-01",
			"fy_end_date": f"{year}-12-31",
		}
	)


def company():
	return frappe.db.get_single_value("Global Defaults", "default_company")


def bank_ledger(company_name=None, name="_Test QR Bank") -> str:
	company_name = company_name or company()
	existing = frappe.db.get_value("Account", {"account_name": f"{name} Account", "company": company_name})
	if existing:
		return existing
	parent = frappe.db.get_value("Account", {"company": company_name, "account_type": "Bank", "is_group": 1})
	return (
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": f"{name} Account",
				"parent_account": parent,
				"company": company_name,
				"account_type": "Bank",
			}
		)
		.insert()
		.name
	)


def ensure_fonepay_settings(name: str = FONEPAY_NAME, **overrides):
	if frappe.db.exists("Fonepay Settings", name):
		doc = frappe.get_doc("Fonepay Settings", name)
		if overrides:
			doc.update(overrides)
			doc.save(ignore_permissions=True)
		return doc
	return frappe.get_doc(
		{
			"doctype": "Fonepay Settings",
			**FONEPAY_CONFIG,
			"gateway_name": name,
			**overrides,
		}
	).insert(ignore_permissions=True)


def ensure_fonepay_gateway_account(
	settings_name: str = FONEPAY_NAME, bank_name: str = "_Test QR Bank", *, is_default: int = 1
) -> str:
	ensure_fonepay_settings(settings_name, api_base_url=FONEPAY_CONFIG["api_base_url"])
	pg = f"Fonepay-{settings_name}"
	ledger = bank_ledger(company(), bank_name)
	existing = frappe.db.get_value("Payment Gateway Account", {"payment_gateway": pg, "company": company()})
	if existing:
		doc = frappe.get_doc("Payment Gateway Account", existing)
		doc.payment_account = ledger
		doc.is_default = is_default
		doc.save(ignore_permissions=True)
		_sync_mode_account("Fonepay", ledger)
		return doc.name
	doc = frappe.get_doc(
		{
			"doctype": "Payment Gateway Account",
			"payment_gateway": pg,
			"payment_account": ledger,
			"company": company(),
			"is_default": is_default,
			"payment_channel": "Email",
		}
	).insert(ignore_permissions=True)
	_sync_mode_account("Fonepay", ledger)
	return doc.name


def ensure_nepalpay(cert_url: str, *, name: str = NEPALPAY_NAME, bank_name: str = "_Test NepalPay Bank"):
	if frappe.db.exists("NepalPay Settings", name):
		doc = frappe.get_doc("NepalPay Settings", name)
	else:
		doc = frappe.new_doc("NepalPay Settings")
		doc.gateway_name = name
	doc.update(
		{
			"enabled": 1,
			"environment": "Sandbox",
			"api_base_url": "https://93.184.216.34",
			"merchant_id": "M001",
			"api_username": "api",
			"api_password": "api-secret",
			"acquirer_id": "00000001",
			"user_id": "U1",
			"merchant_name": "Test Merchant",
			"merchant_category_code": "5732",
			"merchant_city": "Kathmandu",
			"store_label": "Main",
			"terminal_id": "T1",
			"signing_certificate": cert_url,
			"certificate_password": "secret",
			"callback_username": "nchl",
			"callback_password": "callback-secret",
		}
	)
	doc.save(ignore_permissions=True)
	pg = doc.payment_gateway_name
	ledger = bank_ledger(company(), bank_name)
	existing = frappe.db.get_value("Payment Gateway Account", {"payment_gateway": pg, "company": company()})
	if existing:
		pga = frappe.get_doc("Payment Gateway Account", existing)
		pga.payment_account = ledger
		pga.is_default = 0
		pga.save(ignore_permissions=True)
	else:
		frappe.get_doc(
			{
				"doctype": "Payment Gateway Account",
				"payment_gateway": pg,
				"payment_account": ledger,
				"company": company(),
				"is_default": 0,
				"payment_channel": "Email",
			}
		).insert(ignore_permissions=True)
	_sync_mode_account("NepalPay", ledger)
	return doc


def _sync_mode_account(mode: str, account: str):
	if not frappe.db.exists("Mode of Payment", mode):
		return
	mop = frappe.get_doc("Mode of Payment", mode)
	if not any(row.company == company() for row in mop.accounts):
		mop.append("accounts", {"company": company(), "default_account": account})
		mop.save(ignore_permissions=True)


def _test_item_and_customer():
	if not frappe.db.exists("Item", TEST_ITEM):
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": TEST_ITEM,
				"item_group": "All Item Groups",
				"stock_uom": "Nos",
				"is_stock_item": 0,
			}
		).insert()
	customer = "_Test QR Customer"
	if not frappe.db.exists("Customer", customer):
		frappe.get_doc({"doctype": "Customer", "customer_name": customer}).insert()
	return customer


def make_order(amount=1200):
	order = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"company": company(),
			"customer": _test_item_and_customer(),
			"delivery_date": frappe.utils.add_days(frappe.utils.nowdate(), 7),
			"items": [{"item_code": TEST_ITEM, "qty": 1, "rate": amount}],
		}
	).insert()
	order.submit()
	return order


def make_invoice(amount=1500):
	customer = _test_item_and_customer()
	invoice = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"company": company(),
			"customer": customer,
			"items": [{"item_code": TEST_ITEM, "qty": 1, "rate": amount}],
		}
	).insert()
	invoice.submit()
	return invoice


def create_payment_request(
	ref_doc,
	*,
	payment_gateway: str = FONEPAY_PG,
	amount: float | None = None,
	submit: bool = True,
	make_sales_invoice: bool = False,
):
	pga_name = frappe.db.get_value(
		"Payment Gateway Account", {"payment_gateway": payment_gateway, "company": ref_doc.company}
	)
	pr = erp_make_pr(
		dt=ref_doc.doctype,
		dn=ref_doc.name,
		payment_gateway_account=pga_name,
		mute_email=1,
		submit_doc=0,
		return_doc=1,
		make_sales_invoice=1 if make_sales_invoice else 0,
	)
	if amount is not None:
		pr.grand_total = amount
	pr.save(ignore_permissions=True)
	if submit:
		pr.submit()
	return pr
