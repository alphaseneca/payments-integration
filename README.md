# Payments Integration

Dynamic QR payments for ERPNext v16 via **Fonepay** and **NepalPay** (NCHL).
Integrates natively with Frappe's `payments` framework (`Payment Gateway`,
`Payment Gateway Account`), ERPNext **Payment Request**, **ERPNext Point of Sale**,
and hosted checkout links (`/qr_checkout`).

## How it works

- **Per-account Gateway Settings (`Fonepay Settings`, `NepalPay Settings`)**:
  Each merchant configuration automatically registers and manages its linked
  **Payment Gateway** (`<Provider>-<Name>`) and **Payment Gateway Account**,
  keeping credentials isolated per company bank account.
- **Native Payment Request Integration**: Submitting an inward **Payment Request**
  with a Fonepay or NepalPay gateway account prepares dynamic QR collection and
  generates HMAC-signed hosted checkout links (`/qr_checkout`). Setting **Payment
  Channel** to `Other` skips automatic emails when a customer pays in person.
- **Server-Side Listener, No Polling**: One background job listens to the provider's
  notices for every open QR code (Fonepay's WebSocket, NCHL's confirmation call) and
  asks the provider for the status only when a check is due: at once after a payment
  notice (and once more 30 seconds later before cancelling), 2 minutes after a scan,
  and at the QR code's expiry. Every QR code is payable for 2 minutes. Desk and POS windows show the result through Frappe's
  realtime events; see [docs/configuration.md](docs/configuration.md#how-payments-are-confirmed).
- **Server-Verified Settlement (`Payment Transaction`)**: Client events never mark
  a transaction `Paid`. Every settlement is verified against the gateway under a row
  lock, recorded in `Payment Transaction`, and settled through ERPNext's standard
  `on_payment_authorized` contract (`Payment Entry`) or POS invoice payment rows.
- **Counter Event Bus**: Emits `qr_payment:shown`, `qr_payment:scanned`,
  `qr_payment:settled`, and `qr_payment:closed` in the browser so companion
  integrations such as **NiziPOS Integration** can drive hardware displays.

## Requirements

- Frappe, ERPNext, and `payments` `version-16`
- A background worker for the `short` queue (the QR listener uses it while a QR code is open)

## Install

```bash
bench get-app https://github.com/alphaseneca/payments-integration.git --branch main
bench --site <site> install-app payments_integration
```

Then follow [docs/configuration.md](docs/configuration.md).

## Documentation

- [Configuration](docs/configuration.md)
- [POS Integration](docs/pos.md)

## Development

```bash
pre-commit install
bench --site <site> set-config allow_tests true
bench --site <site> run-tests --app payments_integration
```

## License

GNU General Public License v3.0. See [license.txt](license.txt).
