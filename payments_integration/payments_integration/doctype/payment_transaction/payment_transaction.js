frappe.ui.form.on("Payment Transaction", {
	refresh(frm) {
		const method =
			"payments_integration.payments_integration.doctype.payment_transaction.payment_transaction";
		if (["Created", "Initiated", "Pending", "Verification Pending"].includes(frm.doc.status)) {
			if (frm.doc.qr_string) {
				frm.add_custom_button(__("View Payment QR"), () =>
					payments_integration.show_qr_payment(frm.doc.name, {
						on_paid: () => frm.reload_doc(),
					})
				);
			}
			frm.add_custom_button(__("Refresh Payment Status"), () =>
				frappe
					.xcall(`${method}.get_status`, { name: frm.doc.name })
					.then(() => frm.reload_doc())
			);
			frm.add_custom_button(__("Cancel"), () =>
				frappe
					.xcall(`${method}.cancel`, { name: frm.doc.name })
					.then(() => frm.reload_doc())
			);
		}
	},
});
