# Configuration

## Provider Specifications

Built directly from each provider's published integration specifications:

| Gateway | Specification |
|---|---|
| Fonepay Dynamic QR | "Technical Specification Document - Fonepay Merchant Integration through Device for Dynamic QR", v1.2 (July 2025). |
| NepalPay Dynamic QR | NCHL NepalPay API Specification ([doc.connectips.com](https://doc.connectips.com/docs/NepalPAY-QR/NEPALPAY%20API%20Specification/API%20Specification%20Details)), sections 7.5 (QR generation) and 7.7 (payment confirmation). |

Neither provider publishes fixed server URLs; enter the sandbox or production HTTPS
URL assigned to your merchant account.

## 1. Bank Account & Mode of Payment

1. Ensure the receiving company **Bank Account** and ledger account exist under
   Accounting > Bank Account.
2. Installation creates `Fonepay` and `NepalPay` **Modes of Payment** with the
   `Payment Provider` (`qr_gateway`) field set. Add them to POS Profiles or link
   any custom Mode of Payment by setting **Payment Provider**.

## 2. Gateway Settings (`Fonepay Settings` / `NepalPay Settings`)

Create one settings document per merchant account. Saving an enabled settings record
automatically creates or updates the corresponding **Payment Gateway**
(`<Provider>-<Gateway Name>`) and a default **Payment Gateway Account** for the
company.

### Fonepay Settings

| Field | Purpose |
|---|---|
| Gateway Name | Unique account identifier (`Fonepay-<Gateway Name>`) |
| Enabled | Activates this merchant configuration |
| Environment | `Sandbox` or `Production` |
| Base URL | Fonepay HTTPS Dynamic QR API base URL |
| Merchant ID | Merchant code issued by Fonepay |
| API Username / API Password | Merchant API credentials |
| Merchant Secret | HMAC-SHA512 signing key from the Fonepay merchant portal |

Requests are signed using HMAC-SHA512 over comma-joined raw values. The server listens
to the QR code's Fonepay WebSocket (`thirdpartyQrWebSocketUrl`) and asks
`thirdPartyDynamicQrGetStatus` only when a check is due (see
[How payments are confirmed](#how-payments-are-confirmed)). That API answers `"failed"`
both before payment and after a failed one, so only `"success"` counts as paid. It
returns no amount: the amount in the WebSocket payment message is compared with the
QR code's amount instead.

Before a QR code is cancelled (Retry Payment, cancelling the Payment Request, or closing
an unscanned QR at the till), Fonepay is asked once whether it was paid. If Fonepay
cannot be reached, the QR code stays open for the server's next check.

### NepalPay Settings

| Field | Purpose |
|---|---|
| Gateway Name | Unique account identifier (`NepalPay-<Gateway Name>`) |
| Enabled | Activates this merchant configuration |
| Environment | `Sandbox` or `Production` |
| Base URL | NCHL HTTPS API base URL |
| Merchant ID, Acquirer ID, Merchant Name, Category Code, City, Postal Code | Registered NepalPay merchant profile |
| Store Label, Terminal ID, User ID | Assigned by NCHL |
| API Username / API Password | NCHL API credentials |
| Signing Certificate & Certificate Password | Private `.pfx` certificate for SHA256withRSA signing |
| Callback Username / Callback Password | Basic Auth credentials NCHL sends to callbacks |

NCHL's Payment Confirmation API posts to `{base_url}/nepalpay/confirm-payment`, so give
NCHL `https://<site>` as the base URL. The payment is found by NCHL's
`validationTraceId` (NCHL may send `merchantBillNo` as `NA`). A `SUCCESS` notice is
settled only after NCHL's transaction report (`POST /nQR/v1/merchanttxnreport`, by the
QR's `validationTraceId`, with the API Username and Password) confirms it. `PENDING`
and `FAILED` notices are acknowledged and change nothing, because the customer may pay
the same QR code again. A payment counts only when `debitStatus` is `000` and
`creditStatus` is `000`, `DEFER` or `999`. A QR code paid more than once is held as
Needs Review.

Not built yet, because they need values only NCHL issues: checking the signature of
NCHL's request (NCHL's public certificate) and NCHL's WebSocket (its username, API
token and public key). Until then, NepalPay shows no "scanned" status.

## How payments are confirmed

Every QR code, Fonepay or NepalPay, is payable for 2 minutes. Fonepay's apps report a QR code
as expired after 2 minutes (Fonepay support, 2026-12-17; neither provider's specification states
a validity). This is fixed, not a setting.

The provider is never polled. One background job (on the `short` queue) runs while any
QR code is open, listens to the providers' notices, and asks a provider for the status
only when a check is due:

| Event | Check |
|---|---|
| Payment notice (Fonepay WebSocket, NCHL confirmation) | At once. If the provider does not confirm it, once more 30 seconds later, then the QR code is cancelled. |
| Payment notice for a QR code already closed (NCHL confirmation) | The same two checks. A confirmed payment is settled through its Payment Request, or else held as Needs Review. |
| QR scanned (Fonepay WebSocket) | Once, 2 minutes after the scan. Not paid: the QR code is cancelled. |
| Payment refused in the customer's app | None. The QR code can be scanned again. |
| No notice at all | Once, at the QR code's expiry. Not paid: the QR code expires. |
| Provider cannot be reached | Again each minute, until 15 minutes after the expiry. Then the Refresh Payment Status button remains. |

Each Payment Transaction shows **Scanned At**, **Payment Notice At**, **Payment Notice
Amount** and **Next Status Check**. The job ends when no QR code is open; a scheduled job
starts it again each minute when it is needed (after a worker restart, for example), and
asks no provider. While a QR code is open the job keeps one `short` queue worker busy. In
the standard frappe_docker setup the `long` queue worker also runs `short` and `default`
jobs, so no extra worker is needed.

Desk and POS windows follow the server through Frappe's realtime events. The hosted
checkout page (`/qr_checkout`) is opened by guests, who get no realtime events, so it
reads the server's stored status every 5 seconds; that read never calls the provider.

## 3. Payments that need review

A payment is settled only when it matches its document exactly. When the provider
confirms money that cannot be recorded, the **Payment Transaction** gets the status
**Needs Review**, with the provider's transaction ID, a comment that gives the reason,
and one Error Log. No Payment Entry is made. This happens when:

- the amount paid differs from the QR code's amount;
- the Payment Request is cancelled, already paid, in another currency, or now has a
  different outstanding amount (ERPNext would record the whole outstanding amount);
- a closed POS QR code is paid late, when the sale has already moved on;
- a payment taken at the till is still on no sale a day after it was paid (checked daily),
  for example because the cashier closed the sale another way or the sale was cancelled;
- ERPNext refuses the Payment Entry.

An Accounts User then records the payment by hand (Payment Entry with the transaction
ID as reference) or refunds it through the provider.

## 4. Payment Gateway Account & Payment Request

On **Payment Gateway Account**, choose the company bank ledger account and set
**Payment Channel** (`Email` for hosted email links, or `Other` for in-person/counter
QR collection without outgoing email). Submitting an inward **Payment Request**
generates a signed `/qr_checkout` link and warns without blocking if email is enabled
but no default outgoing Email Account exists.

## 5. Roles & Permissions

- Creating QR codes from a **Payment Request** requires `read` on the Payment Request
  and `create` on **Payment Entry**.
- Only the cashier who started a **Payment Transaction** (or a role with write permission
  on **Payment Transaction**) can fetch display state, refresh its status, or cancel it.
- Only **System Manager** and **Accounts Manager** can read or edit `Fonepay Settings`
  and `NepalPay Settings`.
