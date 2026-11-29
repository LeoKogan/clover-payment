# Privacy Policy

**ERPNext Payments** (`clover_payment`)
Effective date: 28 November 2026

This Privacy Policy describes how the open-source Frappe / ERPNext application **ERPNext Payments** (the "App") handles information when a merchant installs and uses it. The App is published by Leonardo Kogan, operating as NARDO INC, of Calgary, Alberta, Canada (the "Publisher").

The App is provided free of charge and as-is. **You use it at your own risk**, as set out in the [Terms of Use](TERMS.md).

## 1. Who this policy covers

The App is **self-hosted**. You (the merchant) install it on your own ERPNext site and operate that site. Payment requests are sent from your site to Clover's systems so a Clover terminal can take a card payment.

This policy is about the App. It is not Clover's privacy policy, and it is not a privacy policy for ERPNext itself or for any hosting provider you use. Clover's handling of information is described in Clover's own privacy policy and in your Clover merchant agreement.

## 2. The Publisher does not receive your data

The App does not send sales, customer, card, or token data to the Publisher, to NARDO INC, or to any analytics, advertising, or tracking service.

The only party the App contacts over the network, besides your own ERPNext site, is **Clover** (Clover Network, LLC / Fiserv), and only as needed to connect a Clover account or to process, void, or refund a payment.

If you email or telephone us for support, we will see whatever you choose to include in that message. We use that information only to help you and do not add it to a marketing list.

## 3. Information the App stores on your ERPNext site

All of the records below live in **your** ERPNext database, under your control. The App uses Frappe Password fields (encrypted at rest by ERPNext) for secrets and tokens. It does not store full card numbers, CVV, PIN, or magnetic-stripe / chip track data. Card details are entered only on the Clover terminal.

### Clover Settings (System Manager only)

- The Clover application secret for sandbox and/or production (encrypted).
- An optional OAuth redirect-URI override if your site is reached through a proxy.

### Clover Device (one record per stall / POS Profile)

- Device name and model, enabled flag, mode of payment, and terminal timeout.
- Clover environment (sandbox or production), merchant ID, device serial number, Remote App ID (RAID), and Clover App ID.
- OAuth access token and refresh token (encrypted), their expiry times, connection status, and the date the device was connected.
- A short-lived hash of the one-time OAuth `state` value (not the raw state) during a Connect-to-Clover attempt.
- The result of the last "Test Connection" check.

### Clover Transaction (audit log of each sale, void, or refund attempt)

- Type (Sale, Refund, or Void), status, amounts and currency, and timestamps.
- A link to the related ERPNext invoice and the cashier (the ERPNext user who started the payment).
- The optional receipt email address, if one was supplied or taken from the invoice or customer record.
- Clover's payment identifier, authorization code, card brand, and the last four digits of the card, when Clover returns them.
- Idempotency keys used so a retried request cannot charge or refund twice.
- The JSON request body sent to Clover (amount, an external payment id, optional receipt email, and void or refund parameters — not a card number).
- The raw JSON response returned by Clover, kept for audit. Clover's documented payment response typically includes a payment id, amount, outcome, card brand, and last four digits. The App does not request fuller card data. If Clover included additional fields in a response, those fields would also be in this audit log.

### POS payment row (custom fields on the ERPNext payment line)

- A link to the Clover Transaction, the Clover payment id, the authorization code, and a short card label (brand and masked last four digits).

The App may also **read** existing ERPNext data in order to work: the POS invoice and its payments, the customer's or invoice contact email (to pre-fill or send a receipt email), the POS Profile, and the current user. It does not create a separate customer database of its own.

## 4. Information sent to Clover

To connect a merchant account (OAuth v2) the App sends your Clover App ID, the application secret, and either the authorization code or a refresh token to Clover's authorization and token hosts.

To take or reverse a payment the App sends Clover the amount, the device serial, the Remote App ID, the access token, an idempotency key, and, when provided, a **receipt email** so Clover can email the customer a receipt. For a void or refund it also sends the original Clover payment id and the void or refund parameters (full refund, a partial amount, or a void reason).

Clover then processes the card on the terminal and may email a receipt to the address supplied. Clover's terms and privacy policy apply to that processing.

## 5. We do not sell data

The Publisher does not sell, rent, or trade personal information. The App has no function that would let it do so: the Publisher never receives the data in the first place. You remain responsible for how you and any processors you appoint (including Clover and your ERPNext host) use information from your own site.

## 6. Retention and deletion

The App does **not** delete Clover Device, Clover Transaction, or related payment-row fields on a schedule. How long those records are kept, backed up, or removed is controlled by you, through your ERPNext site and your own retention policy.

OAuth tokens remain in your Clover Device record until you reconnect, clear them, or delete the device. A Connect-to-Clover `state` hash expires after about ten minutes.

## 7. Where information is processed

Records the App writes stay on the ERPNext site and infrastructure **you** host or appoint. Information sent to Clover is processed in Clover's systems, which may be in the United States or other jurisdictions, under Clover's terms and privacy policy.

## 8. Security

Access and refresh tokens and the Clover application secret are stored in ERPNext Password fields, which ERPNext encrypts. The rest of the audit log is stored as ordinary ERPNext documents, visible to users who have permission to open those forms.

The Publisher does not operate your server. You are responsible for keeping your ERPNext site, users, backups, and network reasonably secure, and for following Clover's requirements for a connected point of sale.

## 9. Canadian privacy law (PIPEDA and Alberta PIPA)

The Publisher is based in Calgary, Alberta, Canada. Canada's Personal Information Protection and Electronic Documents Act (PIPEDA) and, in Alberta, the Personal Information Protection Act (PIPA) may apply to personal information handled in connection with this App.

If you are a Canadian merchant, **you** are generally the organization responsible for personal information in your ERPNext site (for example customer email addresses and transaction records). Individuals may make access, correction, or complaint requests to you in line with those laws, and may also complain to the Office of the Privacy Commissioner of Canada or, in Alberta, the Office of the Information and Privacy Commissioner of Alberta.

Questions about the App itself can be sent to the contact details below. Questions about a card payment as processed by Clover should go to Clover or to you as the merchant, as appropriate.

## 10. Children

The App is a point-of-sale integration for businesses. It is not directed at children and is not intended to be used to collect personal information from children.

## 11. Changes

We may update this policy in the public repository when the App's behaviour changes. The effective date at the top will be revised. Continued use of a new version of the App after an update means the updated policy applies to that version.

## 12. Contact

- Email: it@nardo.ca
- Support telephone: 587-830-3485
- Support hours: Mondays, 12:00 to 13:00 Mountain Time (America/Edmonton)
- Source and this policy: https://github.com/LeoKogan/clover-payment
