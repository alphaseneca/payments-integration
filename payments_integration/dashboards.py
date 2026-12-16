"""Show Payment Transactions on Sales Invoice, Sales Order, and Payment Request dashboards."""


def add_payment_transactions(data):
	data.setdefault("non_standard_fieldnames", {})["Payment Transaction"] = "reference_name"
	data.setdefault("transactions", []).append(
		{"label": "Payment Transactions", "items": ["Payment Transaction"]}
	)
	return data


def add_payment_request_transactions(data):
	data.setdefault("non_standard_fieldnames", {})["Payment Transaction"] = "payment_request"
	data.setdefault("transactions", []).append(
		{"label": "Payment Transactions", "items": ["Payment Transaction"]}
	)
	return data
