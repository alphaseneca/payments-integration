import frappe
from frappe.tests import IntegrationTestCase

from payments_integration import checkout, payment_request, point_of_sale
from payments_integration.gateways import nepalpay
from payments_integration.payments_integration.doctype.payment_transaction import payment_transaction

# Methods that mutate state accept POST only (CSRF safe).
WRITE_METHODS = (
	payment_request.generate_payment_qr,
	payment_request.retry_payment,
	payment_request.refresh_payment_status,
	payment_transaction.cancel,
	payment_transaction.get_status,
	point_of_sale.start_payment,
	checkout.issue_checkout_qr,
	checkout.get_checkout_status,
)


class TestApiMethods(IntegrationTestCase):
	def test_write_methods_are_post_only(self):
		for method in WRITE_METHODS:
			self.assertEqual(
				list(frappe.allowed_http_methods_for_whitelisted_func[method]), ["POST"], method.__name__
			)

	def test_all_whitelisted_methods_declare_http_methods(self):
		for method in frappe.whitelisted:
			if method.__module__.startswith("payments_integration"):
				self.assertIn(method, frappe.allowed_http_methods_for_whitelisted_func, method.__name__)

	def test_guest_access_is_limited_to_signed_webhook_and_signed_checkout(self):
		guest = {fn for fn in frappe.guest_methods if fn.__module__.startswith("payments_integration")}
		self.assertEqual(
			guest,
			{nepalpay.confirm_payment, checkout.get_checkout_status, checkout.issue_checkout_qr},
		)
