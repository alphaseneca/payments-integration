// Provider-specific dynamic QR actions on ERPNext's native Payment Request form.

const PR_API = "payments_integration.payment_request";

frappe.ui.form.on("Payment Request", {
	refresh(frm) {
		clear_qr_buttons(frm);
		if (frm.is_new() || frm.doc.docstatus !== 1 || frm.doc.payment_request_type !== "Inward") {
			return;
		}
		if (
			["Paid", "Cancelled"].includes(frm.doc.status) ||
			flt(frm.doc.outstanding_amount) <= 0
		) {
			return;
		}

		const req_id = (frm._qr_state_req = (frm._qr_state_req || 0) + 1);
		frappe
			.xcall(`${PR_API}.get_payment_request_state`, { payment_request: frm.doc.name })
			.then((state) => {
				if (frm._qr_state_req !== req_id || !state || !state.provider) return;
				clear_qr_buttons(frm);

				if (state.config_error && !state.configured && state.payable) {
					frm.set_intro(frappe.utils.escape_html(state.config_error), "orange");
				}

				if (state.show_generate_qr) {
					frm.add_custom_button(__("Generate Payment QR"), () =>
						open_qr_action(frm, "generate_payment_qr")
					).addClass("btn-primary");
				}

				if (state.show_view_qr && state.active_transaction) {
					frm.add_custom_button(__("View Payment QR"), () =>
						payments_integration.show_qr_payment(state.active_transaction.name, {
							on_paid: () => frm.reload_doc(),
						})
					).addClass("btn-primary");
				}

				if (state.show_refresh_status) {
					frm.add_custom_button(__("Refresh Payment Status"), () =>
						frappe
							.xcall(`${PR_API}.refresh_payment_status`, {
								payment_request: frm.doc.name,
							})
							.then(() => frm.reload_doc())
					);
				}

				if (state.show_retry_payment) {
					frm.add_custom_button(__("Retry Payment"), () =>
						open_qr_action(frm, "retry_payment")
					).addClass("btn-primary");
				}
			});
	},
});

function clear_qr_buttons(frm) {
	for (const label of [
		__("Generate Payment QR"),
		__("View Payment QR"),
		__("Refresh Payment Status"),
		__("Retry Payment"),
	]) {
		frm.remove_custom_button(label);
	}
}

function open_qr_action(frm, action) {
	frappe
		.xcall(`${PR_API}.${action}`, { payment_request: frm.doc.name })
		.then((qr) => payments_integration.show_qr(qr, { on_paid: () => frm.reload_doc() }));
}
