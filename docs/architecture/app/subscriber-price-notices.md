# Subscriber price notices

The generated billing portal declares a direct `subscriber_notice` rule in
`modules/billing_portal/contracts/notifications.yaml`. The notification
menu and subscription settings both lead to billing review. Opening
`/billing?review_id=<opaque identifier>` never changes a subscription. The
subscriber must sign in, review the current options, and confirm any action.

## Delivery

The authorized billing service resolves the purchased subscription, its
recipient and the corresponding app deployment. It sends an HTTPS
`POST /api/billing/fulfillment/notice` with the deployment's
`x-internal-api-key`. Browser sessions and app administrator roles cannot
send notices. The request has the following fields.

| Fields | Meaning |
| --- | --- |
| `app_id`, `user_id`, `tenant_id`, `workspace_id` | Generated app customer identity. Supply both workspace fields for a scoped purchase and omit both for a personal purchase. |
| `subscription_id`, `revision`, `stage` | Stable delivery identity. The revision is an integer. Stages are `price_change`, `consent_confirmed`, `switch_confirmed`, `cancel_confirmed` and `superseded`. |
| `review_id` | Opaque 64-character lowercase hex identifier for the server-side review. |
| `subject`, `body` | Plain text from the billing service, including the applicable terms and decision dates. |
| `email_required` | The sender's policy flag. The sender must hold any transition requiring email until it confirms that channel. |

The receiving app verifies the current profile and any workspace binding.
An installed host membership resolver controls workspace access. With no
resolver, the customer's token and attested profile must match for that
direct billing notice. This grants no access to other workspace messages.
The app does not accept a recipient address, payment credentials or a link
from the request.

The receipt includes `notice_id`, `in_app`, `email` and `replayed`.
`in_app=delivered` indicates a durable targeted inbox record. For
transactional email, configure the existing notification adapter,
`SMTP_HOST`, `SMTP_FROM`, its credentials and the generated app's public
HTTPS origin in `MOZAIKS_APP_URL`. The address comes from an authenticated,
verified customer profile. The email outcome has four possible values.

| Outcome | Handling |
| --- | --- |
| `delivered` | The SMTP server accepted the message. This does not prove that it reached the inbox. |
| `unavailable` | Verify the email address and app configuration, then replay the same request. |
| `failed` | Correct the rejection or configuration error and retry the same request. |
| `pending` | Delivery is in progress or the acknowledgement is uncertain. Recheck the receipt and reconcile with the mail service before resending. |

The receiver rejects older revisions, conflicting payloads and incompatible
decisions. A newer revision or a decision marks the prior notice read and
removes its review action. Exact retries retain the same receipt, including
when the subscriber has cleared the inbox. The billing service remains
responsible for the notice window, consent, provider state and renewal.

Existing generated apps need the current billing portal contract, review
actions, notification UI and runtime once. Refresh the authenticated
account profile to register a verified address. Missing contracts or an
unverified audience must hold a required delivery.
