// QR dialog and status listener for Payment Transactions in ERPNext Desk.

frappe.provide("payments_integration");

payments_integration.method = (name) =>
	`payments_integration.payments_integration.doctype.payment_transaction.payment_transaction.${name}`;

// The server listens to the provider and checks the payment; this window shows what it reports.
// listen_after_close: after the window is closed, keep listening until the server settles a
// scanned QR (the POS: the customer may still be confirming it); an unscanned QR is cancelled.
payments_integration.show_qr = function (qr, { on_paid, listen_after_close } = {}) {
	const e = frappe.utils.escape_html;
	const dialog = new frappe.ui.Dialog({
		title: __("Pay with {0}", [__(qr.provider)]),
		fields: [{ fieldname: "qr", fieldtype: "HTML" }],
		secondary_action_label: __("Close"),
		secondary_action: () => dialog.hide(),
	});
	dialog.fields_dict.qr.$wrapper.html(`
		<div class="text-center qr-payment">
			<div class="qr-payment-code" style="max-width: 260px; margin: 0 auto;">${qr.svg}</div>
			<div class="mt-3" style="font-size: var(--text-2xl); font-weight: 600;">
				${format_currency(qr.amount, qr.currency)}
			</div>
			<div class="text-muted small">${e(qr.account_label || "")}</div>
			<div class="qr-payment-status mt-3"></div>
		</div>`);
	dialog.$wrapper.find(".qr-payment-code svg").css({ width: "100%", height: "auto" });
	const $status = dialog.$wrapper.find(".qr-payment-status");

	const deadline_for = (state) =>
		typeof state?.remaining_seconds === "number"
			? Date.now() + state.remaining_seconds * 1000
			: new Date(state.expires_at).getTime();

	let settled = false;
	let scanned = Boolean(qr.scanned);
	let last_state = qr;
	let deadline = deadline_for(qr);

	const expires_in = () => {
		const seconds = Math.max(0, Math.round((deadline - Date.now()) / 1000));
		const clock = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
		return __("Expires in {0}", [clock]);
	};
	const render = (state) => {
		last_state = state;
		const colours = {
			Paid: "green",
			"Needs Review": "orange",
			Pending: scanned ? "blue" : "orange",
			"Verification Pending": "yellow",
		};
		const label =
			state.status === "Pending"
				? scanned
					? __("QR Scanned — Waiting for payment")
					: __("Waiting for payment")
				: __(state.status);
		let detail = "";
		if (state.status === "Paid" && state.transaction_id) {
			detail = `<div class="text-muted small mt-1">${__("Transaction ID: {0}", [
				e(state.transaction_id),
			])}</div>`;
		} else if (state.status === "Pending") {
			detail = `<div class="text-muted small mt-1">${expires_in()}</div>`;
		}
		$status.html(
			`<span class="indicator-pill ${
				colours[state.status] || "red"
			}">${label}</span>${detail}`
		);
	};

	let clock = null;
	let closed = false;

	const on_update = (state) => {
		if (!state || state.name !== qr.name) return;
		const newly_scanned = Boolean(state.scanned) && !scanned;
		scanned = Boolean(state.scanned);
		settle(state);
		if (newly_scanned) $(document).trigger("qr_payment:scanned", [state]);
	};
	// After a dropped realtime connection, read the state the server kept meanwhile.
	const resync = () =>
		frappe
			.xcall(payments_integration.method("get_display"), { name: qr.name })
			.then(on_update)
			.catch(() => {});
	frappe.realtime.on("payment_transaction_update", on_update);
	frappe.realtime.socket?.on("connect", resync);

	const stop = () => {
		clearInterval(clock);
		clock = null;
		frappe.realtime.off("payment_transaction_update", on_update);
		frappe.realtime.socket?.off("connect", resync);
	};
	const settle = (state) => {
		if (typeof state?.remaining_seconds === "number" || state?.expires_at) {
			deadline = deadline_for(state);
		}
		render(state);
		if (
			["Pending", "Initiated", "Created", "Verification Pending"].includes(state.status) ||
			settled
		)
			return;
		settled = true;
		stop();
		$(document).trigger("qr_payment:settled", [state]);
		if (state.status === "Paid") {
			if (!closed) setTimeout(() => dialog.hide(), 1200);
			on_paid && on_paid(state);
		}
	};
	// Asks the provider once, then cancels. If the provider cannot be reached the
	// transaction stays open for the server's next check, and the sale goes without it.
	const cancel_unpaid = () =>
		frappe
			.xcall(payments_integration.method("cancel"), { name: qr.name })
			.then(settle)
			.catch(() => {})
			.finally(() => !settled && stop());

	render(qr);
	dialog.show();
	$(document).trigger("qr_payment:shown", [qr]);
	clock = setInterval(() => !settled && render(last_state), 1000);
	dialog.onhide = () => {
		closed = true;
		$(document).trigger("qr_payment:closed", [last_state]);
		if (settled) return;
		if (!listen_after_close) {
			stop();
		} else if (scanned) {
			// The server checks a scanned QR 2 minutes after the scan and reports the result.
			clearInterval(clock);
			clock = null;
		} else {
			cancel_unpaid();
		}
	};
	return dialog;
};

payments_integration.show_qr_payment = function (name, options) {
	frappe
		.xcall(payments_integration.method("get_display"), { name })
		.then((qr) => payments_integration.show_qr(qr, options));
};
