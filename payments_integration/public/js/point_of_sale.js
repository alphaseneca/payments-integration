// Dynamic QR and split-payment collection inside ERPNext's Point of Sale.
// Intercepts QR Mode of Payment clicks before ERPNext auto-fills unpaid rows,
// supports partial/split QR amounts, and records settled Payment Transactions.
//
// Extends erpnext.PointOfSale.Payment between loading point-of-sale.bundle.js
// and ERPNext's page initialization so each app keeps an isolated closure.
(() => {
	const erpnext_on_page_load = frappe.pages["point-of-sale"].on_page_load;

	frappe.pages["point-of-sale"].on_page_load = function (wrapper) {
		frappe.require("point-of-sale.bundle.js", () => {
			extend_payment();
			erpnext_on_page_load(wrapper);
		});
	};

	function extend_payment() {
		const Payment = erpnext.PointOfSale.Payment;
		if (Payment.payments_integration) return;

		erpnext.PointOfSale.Payment = class extends Payment {
			static payments_integration = true;

			bind_events() {
				const me = this;
				// Capture before ERPNext's .mode-of-payment handler so QR modes never select
				// numeric controls or pre-fill unpaid Paid Amount totals.
				this.$payment_modes.get(0)?.addEventListener(
					"click",
					(e) => {
						const mode_card = e.target.closest(".mode-of-payment");
						if (!mode_card) {
							if (me.qr_payment_open) e.stopImmediatePropagation();
							return;
						}
						if (me.qr_payment_open) {
							e.stopImmediatePropagation();
							e.preventDefault();
							return;
						}
						const row = me.payment_row(mode_card.dataset.mode);
						if (!me.is_qr_mode(row)) return;
						e.stopImmediatePropagation();
						e.preventDefault();
						me.selected_mode = "";
						me.$payment_modes.find(".mode-of-payment").removeClass("border-primary");
						me.take_qr_payment(row);
					},
					true
				);
				super.bind_events();
			}

			is_qr_mode(row) {
				return Boolean(
					row && (frappe.boot.qr_payment_modes || []).includes(row.mode_of_payment)
				);
			}

			is_selected_qr() {
				const selected_name = this.selected_mode?.df?.fieldname;
				if (!selected_name) return false;
				const row = this.payment_row(selected_name);
				return this.is_qr_mode(row);
			}

			// Prevent ERPNext from refocusing or editing QR rows via keypad/shortcuts.
			focus_on_default_mop() {
				if (!this.qr_payment_open) super.focus_on_default_mop();
			}

			auto_set_remaining_amount() {
				if (!this.qr_payment_open && !this.is_selected_qr()) {
					super.auto_set_remaining_amount();
				}
			}

			on_numpad_clicked(...args) {
				if (!this.qr_payment_open && !this.is_selected_qr()) {
					return super.on_numpad_clicked(...args);
				}
			}

			payment_row(mode) {
				return this.events
					.get_frm()
					.doc.payments.find(
						(p) => this.sanitize_mode_of_payment(p.mode_of_payment) === mode
					);
			}

			grand_total() {
				const doc = this.events.get_frm().doc;
				return cint(frappe.sys_defaults.disable_rounded_total)
					? doc.grand_total
					: doc.rounded_total || doc.grand_total;
			}

			amount_due(row) {
				const doc = this.events.get_frm().doc;
				const others = doc.payments
					.filter((p) => p.name !== row.name)
					.reduce((sum, p) => sum + flt(p.amount), 0);
				return flt(this.grand_total() - others, precision("amount", row));
			}

			// With "Set Grand Total to Default Mode of Payment", ERPNext pre-fills the full
			// total on the default mode; clear that automatic fill when switching to QR while
			// preserving any smaller custom split amount entered by the cashier.
			async clear_automatic_default(row) {
				if (!this.set_gt_to_default_mop) return null;
				const frm = this.events.get_frm();
				const doc = frm.doc;
				const total = flt(this.grand_total());
				const automatic = doc.payments.find(
					(p) =>
						p.default &&
						p.name !== row.name &&
						!this.is_qr_mode(p) &&
						Math.abs(flt(p.amount) - total) <= 0.01
				);
				if (!automatic) return null;
				const previous_amount = flt(automatic.amount);
				const mode = this.sanitize_mode_of_payment(automatic.mode_of_payment);
				const control = this[`${mode}_control`];
				await frappe.model.set_value(automatic.doctype, automatic.name, "amount", 0);
				control?.set_value(0);
				this.$payment_modes.find(`.${mode}-amount`).html("");
				await frm.cscript?.calculate_paid_amount?.();
				this.update_totals_section();
				return { row: automatic, amount: previous_amount };
			}

			async restore_automatic_default(saved) {
				if (!saved?.row || flt(this.events.get_frm()?.doc?.paid_amount) > 0) return;
				const { row, amount } = saved;
				const frm = this.events.get_frm();
				const mode = this.sanitize_mode_of_payment(row.mode_of_payment);
				const control = this[`${mode}_control`];
				await frappe.model.set_value(row.doctype, row.name, "amount", amount);
				control?.set_value(amount);
				await frm.cscript?.calculate_paid_amount?.();
				this.update_totals_section();
			}

			async clear_qr_row(row, control) {
				const mode = this.sanitize_mode_of_payment(row.mode_of_payment);
				control?.set_value(0);
				if (row.reference_no) {
					await frappe.model.set_value(row.doctype, row.name, {
						amount: 0,
						reference_no: "",
					});
				} else if (flt(row.amount) !== 0) {
					await frappe.model.set_value(row.doctype, row.name, "amount", 0);
				}
				this.$payment_modes.find(`.${mode}-amount`).html("");
				await this.events.get_frm().cscript?.calculate_paid_amount?.();
				this.update_totals_section();
			}

			prompt_qr_amount(row, max_amount, currency) {
				return new Promise((resolve) => {
					let submitted = false;
					const dialog = new frappe.ui.Dialog({
						title: __("{0} Payment Amount", [__(row.mode_of_payment)]),
						fields: [
							{
								fieldname: "amount",
								fieldtype: "Currency",
								label: __("Amount ({0})", [currency || "NPR"]),
								default: max_amount,
								reqd: 1,
							},
						],
						primary_action_label: __("Generate QR"),
						primary_action(values) {
							const field = dialog.get_field("amount");
							const raw_input = field?.$input?.val();
							const raw_val =
								raw_input !== undefined && raw_input !== ""
									? field.parse(raw_input)
									: values.amount;
							const chosen = flt(raw_val, precision("amount", row));
							if (chosen <= 0 || chosen > max_amount + 0.005) {
								frappe.msgprint({
									message: __("Enter an amount between {0} and {1}.", [
										format_currency(0.01, currency),
										format_currency(max_amount, currency),
									]),
									indicator: "orange",
								});
								return;
							}
							submitted = true;
							dialog.hide();
							resolve(Math.min(chosen, max_amount));
						},
						secondary_action_label: __("Cancel"),
						secondary_action: () => dialog.hide(),
					});
					dialog.onhide = () => {
						if (!submitted) resolve(null);
					};
					dialog.show();
					setTimeout(() => {
						const input = dialog.get_field("amount")?.$input;
						input?.trigger("focus");
						input?.trigger("select");
					}, 100);
				});
			}

			async take_qr_payment(row) {
				if (this.qr_payment_open) return;
				if (row.reference_no && flt(row.amount) > 0) {
					payments_integration.show_qr_payment(row.reference_no);
					return;
				}
				const mode = this.sanitize_mode_of_payment(row.mode_of_payment);
				const control = this[`${mode}_control`];
				const doc = this.events.get_frm().doc;
				this.qr_payment_open = true;
				let cleared_default = null;
				try {
					cleared_default = await this.clear_automatic_default(row);
					const remaining = this.amount_due(row);
					if (remaining <= 0) {
						this.qr_payment_open = false;
						frappe.show_alert(
							{
								message: __(
									"Remaining amount due is zero. Reduce another payment mode to collect by QR."
								),
								indicator: "orange",
							},
							5
						);
						return;
					}
					const amount = await this.prompt_qr_amount(row, remaining, doc.currency);
					if (!amount) {
						this.qr_payment_open = false;
						await this.restore_automatic_default(cleared_default);
						return;
					}
					let paid = false;
					let closed = false;
					const sale = doc.name;
					const qr = await frappe.xcall(
						"payments_integration.point_of_sale.start_payment",
						{
							mode_of_payment: row.mode_of_payment,
							amount,
							pos_profile: doc.pos_profile,
						}
					);
					// Closing the window cancels an unscanned QR. A scanned one is checked by the
					// server 2 minutes after the scan, so its payment can still arrive.
					const dialog = payments_integration.show_qr(qr, {
						listen_after_close: true,
						on_paid: (state) => {
							paid = true;
							if (closed) this.record_late_qr_payment(row, control, state, sale);
							else this.record_qr_payment(row, control, state);
						},
					});
					dialog.$wrapper.one("hidden.bs.modal", () => {
						closed = true;
						this.qr_payment_open = false;
						if (!paid) this.clear_qr_row(row, control);
					});
				} catch (error) {
					this.qr_payment_open = false;
					await this.clear_qr_row(row, control);
					await this.restore_automatic_default(cleared_default);
				}
			}

			// Put a payment that arrived after its window was closed on the sale only while
			// that sale is still open and still owes at least that much.
			async record_late_qr_payment(row, control, state, sale) {
				const doc = this.events.get_frm().doc;
				const same_sale = doc.name === sale && doc.docstatus === 0;
				if (same_sale && !row.reference_no && flt(state.amount) <= this.amount_due(row)) {
					return this.record_qr_payment(row, control, state);
				}
				frappe.msgprint({
					title: __("QR Payment Received"),
					indicator: "orange",
					message: __(
						"Payment {0} of {1} arrived after its QR was closed and is not on the current sale. Find it in Payment Transactions.",
						[state.name, format_currency(state.amount, state.currency)]
					),
				});
			}

			async record_qr_payment(row, control, state) {
				await frappe.model.set_value(row.doctype, row.name, {
					amount: state.amount,
					reference_no: state.name,
				});
				control?.set_value(state.amount);
				await this.events.get_frm().cscript?.calculate_paid_amount?.();
				this.update_totals_section();
				const fully_paid = await this.until_fully_paid();
				const doc = this.events.get_frm().doc;
				const remaining = flt(this.grand_total() - flt(doc.paid_amount));
				// Auto-complete only when the full order is covered; partial splits prompt next mode.
				if (fully_paid) {
					this.$component.find(".submit-order-btn").trigger("click");
				} else {
					frappe.show_alert(
						{
							message: __("Received {0}. Remaining due: {1}.", [
								format_currency(state.amount, doc.currency),
								format_currency(Math.max(0, remaining), doc.currency),
							]),
							indicator: "green",
						},
						6
					);
				}
			}

			// ERPNext recalculates the invoice's paid amount after a payment row changes;
			// Complete Order refuses an order it still sees as unpaid.
			until_fully_paid(timeout = 3000) {
				const doc = this.events.get_frm().doc;
				const paid = () => flt(doc.paid_amount) >= flt(this.grand_total()) - 0.005;
				return new Promise((resolve) => {
					const started = Date.now();
					const check = () => {
						if (paid()) return resolve(true);
						if (Date.now() - started > timeout) return resolve(false);
						setTimeout(check, 100);
					};
					check();
				});
			}
		};
	}
})();
