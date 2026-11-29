# Terms of Use

**ERPNext Payments** (`clover_payment`)
Effective date: 28 November 2026

These Terms of Use (the "Terms") govern use of the open-source Frappe / ERPNext application **ERPNext Payments** (the "App"), published by Leonardo Kogan, operating as NARDO INC, of Calgary, Alberta, Canada (the "Publisher").

By installing, copying, or using the App, you agree to these Terms. If you do not agree, do not install or use it.

## 1. Use at your own risk

**This App is provided free of charge, as-is. You use it entirely at your own risk.**

You assume all risk of using the App, including payment errors, lost or duplicate charges, failed or incorrect refunds and voids, data loss, downtime, and any failure to meet legal, tax, card-brand, or PCI obligations. Test the App thoroughly in a non-production environment before you take live payments with it. The Publisher is not responsible for your results.

## 2. The software

The App is free and open-source software, licensed under the MIT License (see `license.txt` in the repository). These Terms do not limit the MIT License. Where these Terms and the MIT License conflict as to your rights to copy, modify, or distribute the source code, the MIT License controls.

The listing name of the related Clover application is **ERPNext Payments**. The App is intended for merchants who run ERPNext and accept cards on Clover terminals in Canada, using Clover REST Pay Display.

## 3. What the App does, and what it does not

The App, when installed on your ERPNext site, can:

- connect a Clover merchant account through OAuth and keep access tokens renewed;
- send a sale amount to a Clover terminal from ERPNext POS, optionally with a receipt email;
- record an audit log of each attempt (a Clover Transaction);
- queue a Clover void or refund when you submit a return in POS against a Clover-paid invoice.

The App does **not**:

- take the place of your agreement with Clover, your payment processor, or your bank;
- store or transmit full card numbers, CVV, PIN, or magnetic-stripe / chip track data (card details are entered on the Clover terminal);
- send your payment or customer data to the Publisher;
- guarantee that Clover will approve a developer application, that a given device will be reachable, or that every card payment will succeed.

## 4. Your responsibilities

You are responsible for:

- installing and running the App only on an ERPNext site you control, and keeping that site, its users, and its backups reasonably secure;
- obtaining and maintaining a valid Clover merchant account and complying with your **Clover merchant agreement**, Clover's developer and API terms, and any rules of the card brands;
- your **PCI DSS** scope and obligations. The App is a semi-integrated point-of-sale component: it talks to Clover's cloud APIs and does not handle full cardholder data. That does not remove your own PCI responsibilities for how you deploy, configure, and operate your systems;
- entering only accurate amounts, refunds, and receipt email addresses, and for notices you owe your customers about payments and receipts;
- keeping Clover application secrets and tokens confidential (they are stored encrypted in your ERPNext site, but anyone with sufficient ERPNext permissions or server access can use them);
- deciding how long to keep Clover Transaction and related records, and for responding to customer or privacy requests about data on your site.

You must not use the App for unlawful activity, to process payments you are not authorized to take, or to circumvent Clover or card-brand rules.

## 5. Privacy

Handling of information by the App is described in [PRIVACY.md](PRIVACY.md). You are responsible for providing your own customers with any privacy notice your laws require.

## 6. No warranty

THE APP IS PROVIDED "AS IS" AND "AS AVAILABLE", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE, TITLE, AND NON-INFRINGEMENT.

The Publisher does not warrant that the App will be uninterrupted, error-free, or compatible with every ERPNext version, Clover device, or network condition. Card payments depend on Clover, the terminal, the card networks, and your own site. A lost connection is logged so that a request can be replayed safely; it is still your responsibility to reconcile any transaction whose status is unknown.

## 7. No liability

TO THE MAXIMUM EXTENT PERMITTED BY APPLICABLE LAW, THE PUBLISHER, ITS DIRECTORS, AND ITS CONTRIBUTORS SHALL HAVE NO LIABILITY WHATSOEVER ARISING OUT OF OR RELATED TO THE APP OR THESE TERMS, WHETHER IN CONTRACT, TORT (INCLUDING NEGLIGENCE), OR OTHERWISE, EVEN IF ADVISED OF THE POSSIBILITY OF DAMAGES. THIS INCLUDES, WITHOUT LIMITATION, DIRECT, INDIRECT, INCIDENTAL, SPECIAL, CONSEQUENTIAL, PUNITIVE, OR EXEMPLARY DAMAGES, AND ANY LOSS OF PROFITS, REVENUE, DATA, GOODWILL, OR BUSINESS INTERRUPTION, AS WELL AS LOSS ARISING FROM PAYMENT ERRORS, LOST OR DUPLICATE CHARGES, FAILED OR INCORRECT REFUNDS OR VOIDS, DATA LOSS, DOWNTIME, OR COMPLIANCE FAILURES.

Nothing in these Terms excludes or limits liability that cannot be excluded or limited under the laws of Alberta or Canada, including liability for fraud or for death or personal injury caused by negligence, where such a limit is forbidden.

## 8. Third-party services

Clover, ERPNext, Frappe, and any host you use are third-party services. The Publisher does not control them and is not responsible for outages, changes, fees, chargebacks, holds, or decisions by Clover or a card brand (including whether a developer app is approved). Your use of those services is governed by their terms.

## 9. Changes

The Publisher may update these Terms in the public repository. The effective date at the top will be revised. If you do not agree to an update, stop using the App and do not install the newer version.

## 10. Governing law

These Terms are governed by the laws of the Province of Alberta and the federal laws of Canada applicable there, without regard to conflict-of-law rules. The courts of Alberta shall have exclusive jurisdiction over disputes arising out of or related to the App or these Terms, except that the Publisher may seek injunctive relief in any jurisdiction.

## 11. General

If a provision of these Terms is held unenforceable, the rest remains in effect. These Terms, together with the MIT License and the Privacy Policy, are the entire agreement between you and the Publisher about the App. A failure to enforce a provision is not a waiver.

## 12. Contact

- Email: it@nardo.ca
- Support telephone: 587-830-3485
- Support hours: Mondays, 12:00 to 13:00 Mountain Time (America/Edmonton)
- Source and these terms: https://github.com/LeoKogan/clover-payment
