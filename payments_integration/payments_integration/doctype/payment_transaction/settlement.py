"""ERPNext settlement via on_payment_authorized, and POS invoice linking."""

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, now_datetime

from payments_integration.gateways.base import NEEDS_REVIEW, PAID
from payments_integration.payments_integration.doctype.payment_transaction.helpers import (
	as_administrator,
	gateway_of,
)


def apply_paid(tx, result, *, closed: bool = False) -> None:
	"""Record a payment the provider confirmed.

	The money has arrived, so it is never left open or failed. It is settled only when it
	matches its document exactly; otherwise it is held as Needs Review for an accountant.
	A closed QR (expired or cancelled) is settled only through its Payment Request.
	"""
	tx.db_set(
		{
			"paid_at": now_datetime(),
			"method": result.method or tx.method,
			"transaction_id": result.transaction_id,
		}
	)
	problem = _settlement_problem(tx, result, closed)
	details = None
	if not problem:
		problem, details = _settle(tx)
	if problem:
		_hold_for_review(tx, problem, details)
		return
	tx.db_set("status", PAID)


def _settlement_problem(tx, result, closed: bool) -> str | None:
	"""Return why a confirmed payment cannot be settled automatically, or None."""
	if result.amount is not None and abs(flt(result.amount) - flt(tx.amount)) > 0.005:
		return _("The provider reports {0} paid, but the QR code was for {1}.").format(
			result.amount, tx.amount
		)
	if not tx.payment_request:
		if closed:
			return _("The payment was made after the QR code was closed.")
		return None

	pr = frappe.db.get_value(
		"Payment Request",
		tx.payment_request,
		["docstatus", "status", "outstanding_amount", "currency"],
		as_dict=True,
	)
	if not pr or pr.docstatus != 1 or pr.status == "Cancelled":
		return _("Payment Request {0} is cancelled or not submitted.").format(tx.payment_request)
	if pr.status == "Paid" or flt(pr.outstanding_amount) <= 0:
		return _("Payment Request {0} is already paid.").format(tx.payment_request)
	if pr.currency and tx.currency and pr.currency != tx.currency:
		return _("Payment Request {0} is in {1}, not {2}.").format(
			tx.payment_request, pr.currency, tx.currency
		)
	# ERPNext records the request's whole outstanding amount, so it must equal what was paid.
	if abs(flt(tx.amount) - flt(pr.outstanding_amount)) > 0.005:
		return _("Payment Request {0} has {1} outstanding, but {2} was paid.").format(
			tx.payment_request, pr.outstanding_amount, tx.amount
		)
	return None


def _settle(tx) -> tuple[str | None, str | None]:
	"""Record the payment in ERPNext; return why it failed and the traceback, or Nones."""
	frappe.db.savepoint("payment_settlement")
	try:
		if tx.payment_request and not tx.payment_entry:
			pe_name = _settle_payment_request(tx, frappe.get_doc("Payment Request", tx.payment_request))
			if not pe_name:
				raise frappe.ValidationError(_("ERPNext made no Payment Entry."))
			tx.db_set("payment_entry", pe_name)
		elif not tx.payment_request and tx.reference_doctype and tx.reference_name:
			_settle_webform_target(tx)
	except Exception as error:
		frappe.db.rollback(save_point="payment_settlement")
		return _("ERPNext could not record the payment: {0}").format(str(error)), frappe.get_traceback()
	frappe.db.release_savepoint("payment_settlement")
	return None, None


def _hold_for_review(tx, problem: str, details: str | None = None) -> None:
	"""Keep a received payment that could not be settled, for an accountant to allocate or refund."""
	tx.db_set("status", NEEDS_REVIEW)
	tx.add_comment("Comment", problem)
	frappe.log_error(
		title=_("Payment Transaction {0} needs review").format(tx.name),
		message=f"{problem}\n\n{details}" if details else problem,
		reference_doctype=tx.doctype,
		reference_name=tx.name,
	)


def hold_payments_on_no_sale():
	"""Daily: a till payment that is on no sale a day after it was paid needs an accountant.

	The customer may have paid by QR after the cashier closed the sale another way, or the
	sale was cancelled; the money is in the bank either way and must be allocated or refunded.
	"""
	names = frappe.get_all(
		"Payment Transaction",
		filters={
			"status": PAID,
			"payment_request": ("is", "not set"),
			"reference_name": ("is", "not set"),
			"paid_at": ("<", add_days(now_datetime(), -1)),
		},
		pluck="name",
	)
	for name in names:
		_hold_for_review(
			frappe.get_doc("Payment Transaction", name), _("The payment was received but is on no sale.")
		)


def _settle_payment_request(tx, pr) -> str | None:
	"""Settle Payment Request using ERPNext's standard on_payment_authorized contract."""
	existing_pe_names = set(
		frappe.get_all(
			"Payment Entry Reference",
			filters={"payment_request": pr.name, "docstatus": 1},
			pluck="parent",
		)
	)
	with as_administrator():
		if not pr.mode_of_payment and tx.mode_of_payment:
			pr.db_set("mode_of_payment", tx.mode_of_payment, update_modified=False)
		pr.run_method("on_payment_authorized", "Completed")

	pe_names = frappe.get_all(
		"Payment Entry Reference",
		filters={"payment_request": pr.name, "docstatus": 1},
		order_by="creation desc",
		pluck="parent",
	)
	pe_name = next((name for name in pe_names if name not in existing_pe_names), None)
	if not pe_name:
		# Never fall back to an older entry: it belongs to another payment.
		return None

	pe_updates = {"owner": tx.owner}
	if tx.transaction_id:
		pe_updates["reference_no"] = tx.transaction_id
	if tx.paid_at:
		pe_updates["reference_date"] = getdate(tx.paid_at)
	if tx.mode_of_payment:
		pe_updates["mode_of_payment"] = tx.mode_of_payment
	frappe.db.set_value("Payment Entry", pe_name, pe_updates, update_modified=False)
	return pe_name


def _settle_webform_target(tx) -> None:
	"""Notify non-Payment-Request Web Form targets via on_payment_authorized."""
	if not frappe.db.exists(tx.reference_doctype, tx.reference_name):
		return
	with as_administrator():
		frappe.get_doc(tx.reference_doctype, tx.reference_name).run_method(
			"on_payment_authorized", "Completed"
		)


def _validate_invoice_payment_row(doc, row, allocated_per_payment: dict):
	payment = frappe.get_doc("Payment Transaction", row.reference_no)
	if payment.mode_of_payment and row.mode_of_payment != payment.mode_of_payment:
		frappe.throw(
			_("Row {0}: Payment Transaction {1} is for {2}, not {3}.").format(
				row.idx, payment.name, payment.mode_of_payment, row.mode_of_payment
			)
		)
	if payment.status != PAID:
		frappe.throw(
			_("Row {0}: Payment Transaction {1} is {2}, not Paid.").format(
				row.idx, payment.name, payment.status
			)
		)
	if payment.payment_entry:
		frappe.throw(
			_("Row {0}: Payment Transaction {1} is already settled by Payment Entry {2}.").format(
				row.idx, payment.name, payment.payment_entry
			)
		)
	if payment.reference_name and (payment.reference_doctype, payment.reference_name) != (
		doc.doctype,
		doc.name,
	):
		frappe.throw(
			_("Row {0}: Payment Transaction {1} belongs to {2}.").format(
				row.idx, payment.name, payment.reference_name
			)
		)
	if payment.company and payment.company != doc.company:
		frappe.throw(
			_("Row {0}: Payment Transaction {1} was received for another company.").format(
				row.idx, payment.name
			)
		)
	if payment.currency and doc.get("currency") and payment.currency != doc.currency:
		frappe.throw(
			_("Row {0}: Payment Transaction {1} is in {2}, not {3}.").format(
				row.idx, payment.name, payment.currency, doc.currency
			)
		)
	allocated_per_payment[payment.name] = allocated_per_payment.get(payment.name, 0.0) + flt(row.amount)
	if allocated_per_payment[payment.name] - flt(payment.amount) > 0.005:
		frappe.throw(
			_("Row {0}: {1} exceeds the {2} received by Payment Transaction {3}.").format(
				row.idx, allocated_per_payment[payment.name], payment.amount, payment.name
			)
		)
	return payment


def link_invoice_payments(doc, method=None):
	"""Sales/POS Invoice on_submit: verify and link QR payment rows for POS compatibility."""
	if doc.get("is_consolidated"):
		return
	rows = doc.get("payments") or []
	existing_refs = {
		ref
		for ref in sorted({row.reference_no for row in rows if row.reference_no})
		if frappe.db.get_value("Payment Transaction", ref, "name", for_update=True)
	}
	allocated_per_payment = {}
	for row in rows:
		if not row.reference_no or row.reference_no not in existing_refs:
			if flt(row.amount) > 0 and gateway_of(row.mode_of_payment):
				frappe.throw(
					_("Row {0}: complete the {1} QR payment before submitting the sale.").format(
						row.idx, row.mode_of_payment
					)
				)
			continue
		if flt(row.amount) <= 0:
			frappe.throw(
				_("Row {0}: amount for Payment Transaction {1} must be positive.").format(
					row.idx, row.reference_no
				)
			)
		payment = _validate_invoice_payment_row(doc, row, allocated_per_payment)
		payment.db_set({"reference_doctype": doc.doctype, "reference_name": doc.name})


def unlink_invoice_payments(doc, method=None):
	"""Clear invoice links on Payment Transactions when an invoice is cancelled."""
	if not doc.name:
		return
	names = [row.reference_no for row in doc.get("payments") or [] if row.reference_no]
	if names:
		frappe.db.set_value(
			"Payment Transaction",
			{"name": ("in", names), "reference_doctype": doc.doctype, "reference_name": doc.name},
			{"reference_doctype": None, "reference_name": None},
		)


def unlink_payment_entry(doc, method=None):
	"""Clear payment_entry link when a Payment Entry is cancelled."""
	if not doc.name:
		return
	frappe.db.set_value("Payment Transaction", {"payment_entry": doc.name}, {"payment_entry": None})
