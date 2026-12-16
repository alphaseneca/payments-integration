import frappe


def has_app_permission() -> bool:
	"""Show the app tile to users permitted to read Payment Transactions."""
	return bool(frappe.has_permission("Payment Transaction", "read"))
