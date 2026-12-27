# MozaiksPay Provider Contract

> Superseded in part by
> [ADR 0029](../../adr/0029-deterministic-subscriptions.md) (see the
> [ADR 0004 amendment](../../adr/0004-mozaikspay-first-commercialization-boundary.md#amendment-2026-12-15-mozaikspay-only)):
> MozaiksPay is the only payment provider for apps that take money, and
> the generated-bundle check refuses any other (#1298). The `entitlement_dispatch`
> override described here is retired by ADR 0029's WP3C; until then, do not
> extend it.

MozaiksPay is the recommended managed monetization provider and the default for
generated SaaS applications. It is not mandatory: an explicit `entitlement_dispatch` choice
selects the self-managed OSS path, and a compatible provider can replace the
hosted MozaiksPay service when it satisfies the same app-facing contract.

This contract describes the public boundary a canonical app depends on. It does
not describe BlocUnited's hosted payment processor, wallet, payout, settlement,
merchant operations, fee policy, credentials, or production authority internals.

## Generated App Boundary

When Factory resolves `monetization_provider: mozaiks_pay` and the `mozaikspay`
capability pack—by default or explicit choice—the generated app receives:

- `app/services/integrations/mozaikspay_client.py`
- `app/modules/billing_portal/`
- billing, usage, and pricing pages
- `app/config/subscriptions.yaml`
- names-only deployment/env handles

Pages call the app-owned `billing_portal` module. The module calls the generated
`MozaiksPayClient`. The generated app must not call hosted product modules,
payment-provider SDKs, wallet internals, payout internals, or settlement systems
directly.

When the approved design assigns `billing_portal` to the MozaiksPay facade,
AppGenerator's plan-review repair derives its `generated_module` capability
from the pack contract before origin validation. The `mozaikspay` managed
capability and its `api_surface` client task use a separate external-integration
surface. The facade's actions and pages come from `contract.yaml`; its owned
entities come from the approved design. Displaying subscriptions, runtime usage,
or token balances does not make the facade their persistence owner.

A planner-created second facade name is consolidated only when its pages and
actions are confined to the declared facade, it owns no entities, and it has no
separately approved identity. It must also claim the facade surface or name
facade pages without a separately approved surface. Task references and module
paths then use `billing_portal`. Conflicting file owners still fail validation.
Origin validation and the build journey order are unchanged.

```text
generated page
  -> billing_portal module action
  -> services/integrations/mozaikspay_client.py
  -> MozaiksPay-compatible provider API
```

## Selection And Replacement Semantics

Factory defaults MozaiksPay for apps that need SaaS subscriptions, billing
portal redirects, token top-ups, usage status, or paid feature gates. Selection
is not activation: no account is created and the connector remains unconfigured
until an operator supplies credentials. Non-subscription and explicitly
self-managed apps receive no MozaiksPay artifacts.

The executable provider choices for subscription assignment are:

- `mozaiks_pay` — the managed MozaiksPay-compatible provider path.
- `entitlement_dispatch` — the self-managed OSS subscription assignment writer.

These choices are mutually exclusive because only one path may own subscription
assignment writes for `config/subscriptions.yaml`.

Replacement is supported at the provider boundary. A self-hosted or alternative
provider must preserve the generated app contract:

- keep the `billing_portal` facade behavior compatible
- serve the provider API paths used by `MozaiksPayClient`
- return the documented response fields
- avoid provider-internal identifiers in app-facing responses
- verify payment/subscription facts before applying provider-neutral effects
- preserve `app/config/subscriptions.yaml` as the app plan and entitlement input

Replacing the provider does not imply compatibility with BlocUnited-private
wallet, payout, settlement, merchant, or hosted billing operations.

## Configuration

The generated client resolves provider configuration from the app-scoped
`mozaikspay` connector and its scoped vault secret. Environment variable fallback
for self-hosted/local operation applies only when no connector record exists.
An incomplete saved connector, an unreadable secret, or a failed connector
lookup raises a configuration error before a provider request. Reconnect the
app's connector; process-wide credentials never fill its missing fields.

Public/app-facing handles:

- `MOZAIKSPAY_API_BASE`
- `MOZAIKS_APP_URL`

Secret handles:

- `MOZAIKSPAY_API_KEY`
- `MOZAIKSPAY_CLIENT_ID`
- `MOZAIKSPAY_CLIENT_SECRET`

Generated artifacts may declare these names. They must not contain raw API keys,
client secrets, payment-provider credentials, private keys, connection strings,
or hosted product credential topology.

## Provider API Surface

The machine-readable source of truth is:

```text
factory_app/build_context/mozaikspay/provider_api_contract.yaml
```

The current public endpoints consumed by generated apps are:

- `GET /api/mozaikspay/v1/subscription/status`
- `POST /api/mozaikspay/v1/subscription/catalog`
- `POST /api/mozaikspay/v1/subscription/review`
- `POST /api/mozaikspay/v1/subscription/decision`
- `POST /api/mozaikspay/v1/billing-portal/session`
- `POST /api/mozaikspay/v1/subscription/checkout-session`
- `POST /api/mozaikspay/v1/tokens/top-up-session`
- `GET /api/mozaikspay/v1/health`

The generated client authenticates with a MozaiksPay API key when configured, or
with the compatibility client-credentials headers described in
`provider_api_contract.yaml`.

For subscription review and decisions the generated billing service also
signs the exact request with the active deployment key. It derives user,
tenant and workspace from the authenticated session and verified host
membership. A requested scope that differs from that identity is rejected
before provider access. Decisions also require the authenticated subscriber's
POST through the module route. A workflow cannot consent, switch plans or
cancel on the subscriber's behalf. The receiver verifies
`X-Mozaiks-Subscriber-Proof` against the registered app, operation, payload
and a 90-second clock window. Only the proof crosses the network. Merchant
credentials alone cannot authorize a subscriber decision. The review
version and recorded decision still control retries and duplicate effects.

Runtime usage status is read from the app runtime through `MOZAIKS_APP_URL`; it
is not a hosted-provider ledger API.

## Facade Actions

The generated `billing_portal` module exposes the app-facing actions:

- `get_subscription_status`
- `review_subscription_change`
- `decide_subscription_change`
- `get_usage_status`
- `get_token_status`
- `list_plans`
- `start_subscription_checkout`
- `start_token_top_up`
- `open_billing_portal`

The public catalog is read-only. Private reads require `billing_portal.read`.
Checkout, top-up, billing portal and subscriber decisions require
`billing_portal.manage`.

On the authenticated billing page, `PricingCatalog` with
`subscriber_controls: true` loads renewal notices using the current account.
`/billing?review_id=<64 lowercase hex characters>` limits the read to one
review. Opening a link never confirms a decision. The generated facade sends
only the authenticated scope and approved review fields to the provider.
The provider must verify subscription ownership, review version, eligible
alternatives, notice and consent state and effective dates again before
applying any decision. A decision carries `review_id`, `version` and one of
`consent`, `cancel` or `switch`. Only a switch includes `plan_id`.
Providers must confirm execution before reporting success. Uncertain writes
are never replayed by the generated client. A cancellation ends renewal at
the paid-through date and keeps current access until then.

Existing generated apps can adopt this by updating the billing pack templates
and compatible ChatUI runtime together. An older provider must implement the
review and decision endpoints before enabling subscriber controls.

## Entitlement And Fulfillment Boundary

Generated apps express plans, limits, token allowances, token top-up products,
and assignment storage in `app/config/subscriptions.yaml`.

A compatible provider owns only the external verified fact source. After a
provider verifies a checkout, subscription change, or top-up, effects must cross
into the app/runtime through provider-neutral fulfillment and entitlement
boundaries such as `BillingFulfillmentCommand`, `EntitlementPort`, subscription
assignment records, and the OSS token wallet ledger.

Provider callbacks must fail closed when malformed or unsigned. Replayed events
must reuse the same idempotency key so `BillingFulfillmentService` can replay or
reject duplicate fulfillment commands deterministically.

The generated app should not embed provider product IDs, provider customer IDs,
payment processor IDs, wallet ledgers, payout ledgers, webhook handlers, or
payment processor SDK calls.

## Error Semantics

Provider responses must follow the response and error shapes in
`provider_api_contract.yaml`.

Stable expectations:

- authentication failures use HTTP `401`
- authorization failures use HTTP `403`
- invalid app requests use HTTP `400`
- missing app/customer/subscription facts use HTTP `404`
- application-level failures return `success: false` with safe error details

Responses must not expose raw secrets, provider customer IDs, provider
subscription IDs, payment provider IDs, session IDs, secret hashes, or internal
credential fields.
