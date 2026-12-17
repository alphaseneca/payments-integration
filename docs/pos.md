# POS Integration

## ERPNext Point of Sale

1. Add `Fonepay` and/or `NepalPay` to the **POS Profile** payment methods.
2. In the POS payment screen, tapping a QR mode clears ERPNext's automatic default
   cash allocation, computes the remaining balance due, and creates an open
   **Payment Transaction** (`payments_integration.point_of_sale.start_payment`).
3. While the QR modal is visible, capture-phase click and focus guards prevent
   accidental edits to payment rows underneath.
4. The server listens to the provider for the QR code. The modal follows the server's
   `payment_transaction_update` realtime event and shows a blue `QR Scanned — Waiting
   for payment` badge when the customer scans. The browser never asks the provider.
5. Once the server confirms `Paid`, the transaction name (`reference_no`) and amount are
   written onto the POS payment row and ERPNext completes the order once the grand total
   is covered.
6. Closing the dialog unpaid resets the row to zero at once, so the cashier can go on:
   - an unscanned QR code is cancelled after the provider is asked once;
   - a scanned QR code stays with the server, which checks it 2 minutes after the scan.
     A payment found then goes on the sale if that sale is still open and still owes
     at least that much; otherwise the cashier is told to find it in Payment Transactions.
   If the provider cannot be reached, the transaction stays open for the server's next
   check. A payment still on no sale a day after it was paid is held as Needs Review.

On `Sales Invoice` / `POS Invoice` submit, every QR-mode row with a positive amount must
reference a **Paid** `Payment Transaction` for the same company, currency, mode of
payment, and unallocated amount; unpaid or tampered transactions are rejected.

## Browser Events for Counter Displays

External extensions (such as **NiziPOS Integration** for **Nizi POS Connector**) subscribe
to browser events emitted by `qr_payment.bundle.js`:

```js
$(document).on("qr_payment:shown", (e, payment) => {});    // QR modal displayed
$(document).on("qr_payment:scanned", (e, payment) => {});  // Gateway signaled scan/verified
$(document).on("qr_payment:settled", (e, state) => {});    // Paid, Needs Review, Failed, Expired, or Cancelled
$(document).on("qr_payment:closed", (e, payment) => {});   // Modal closed (last known state)
```
