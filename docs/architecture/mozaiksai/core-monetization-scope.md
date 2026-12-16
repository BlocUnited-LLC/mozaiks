# Core Monetization Scope

> Superseded in part by
> [ADR 0029](../../adr/0029-deterministic-subscriptions.md) (see the
> [ADR 0004 amendment](../../adr/0004-mozaikspay-first-commercialization-boundary.md#amendment-2026-12-15-mozaikspay-only)):
> MozaiksPay is the only payment provider for apps that take money, and from
> ADR 0029's WP3C the owner-approved `money_flows` list replaces `monetized`
> as the selling switch.
> Any other provider choice described here is retired by ADR 0029's WP3C;
> until then, do not extend it.

Mozaiks uses `monetized` as an intent signal, not as a build route. The OSS
factory keeps first-class monetization intentionally small: subscription access,
token/usage billing, and provider-neutral fulfillment. Other money flows remain
modular app-owned or hosted-product behavior.

## Core Routes

| `revenue_model` | Use when | Subscription contract |
| --- | --- | --- |
| `free` | No paid access, usage billing, token billing, checkout, or custom money flow is requested. | Not required |
| `subscriptions` | Recurring access, seats, paid feature gates, premium reports, account-level quotas, credits, token wallets, or token allowances. | Required |
| `usage_based` | Pay per AI token, API call, export, render, job, credit, or metered unit. | Conditional |
| `custom` | Ecommerce, bookings, one-time checkout, marketplace, sponsorship, contributions, campaign funding, revenue-share, payout policy, or any other app/operator-specific money flow. | Not required unless the same app also sells access tiers, quotas, credits, token wallets, or token allowances |
| `hybrid` | A first-class subscription/usage route plus a custom money-flow route. | Conditional |

Aliased values are mapped by agents:

- `pay_per_use` -> `usage_based`
- `one_time_purchase` -> `custom`

## Subscription Contract Rule

`app/config/subscriptions.yaml` exists only when the app needs the OSS
subscription/runtime entitlement primitives:

- recurring plans
- seats
- paid feature gates
- account-level quotas
- prepaid usage credits
- token wallets or token allowances
- usage budgets shown on billing/usage surfaces

Do not create `config/subscriptions.yaml` for custom money flows unless the same
app also sells access tiers, quotas, credits, token wallets, or token
allowances. Custom flows may declare app-owned modules, policy hooks, managed
facades, optional module-owned `contracts/service.yaml` /
`contracts/commercial.yaml`, or external adapters, but they do not expand the
OSS subscription runtime.

## Factory Flow

1. `ValueEngine` may emit `concept_blueprint.monetization_intent` as an advisory
   hint.
2. `AppGenerator.AppPlanAgent` resolves the final core `revenue_model` and optional
   `monetization_plan`.
3. `SubscriptionContractDesigner` decides whether `contract_required=true`.
   This step treats monetization as requested when the operator's
   `MONETIZATION_ENABLED` switch (`monetization_enabled`) or Studio's **Build
   with monetization** choice (`builder_options`) is on. DesignDocs reads only
   `monetization_enabled`, so the Studio choice alone adds no pricing pages.
   With neither on and no change request in the run, this step records from code
   that no subscription contract is needed (`contract_required=false`); no agent
   runs and there is nothing to approve. A revision of a selected app whose saved
   contract sells, or cannot be verified, still runs the agent. The concept's
   answer has precedence where it is specific: when monetization
   is enabled and `concept_blueprint.monetization_intent` records
   `monetized=true` and `subscription_contract_likely=true`, the contract is
   required. The save tool refuses a contradicting `contract_required=false`
   and returns it to the designer as `changes_requested` with the reason;
   `monetized` alone remains a broad signal that requires design judgment.
4. If `contract_required=true`, AppGenerator emits exactly one
   `config/subscriptions.yaml` task and gates module actions with declared
   capability ids.
5. If `contract_required=false`, AppGenerator must not create
   `config/subscriptions.yaml`, billing modules, token wallets, or metering
   declarations unless the requested change explicitly adds that scope.

## Boundary

OSS Mozaiks owns the core routes, subscription contract shape, entitlement
gates, token usage primitives, token wallet primitives, fulfillment command
shape, and generated facade rules.

Hosted product policy remains app-owned or operator-owned. For example, campaign
terms, paid-placement approval, payout rules, investment review, settlement,
regulatory handling, and marketplace promotion admin are not generic OSS
subscription primitives.

See [Monetization Contract](monetization-contract.md) for the durable boundary:
MozaiksPay is the recommended managed adapter for supported generated-app
monetization surfaces, while provider mechanics, hosted commercial policy,
payouts, campaign terms, and proprietary revenue distribution stay outside OSS.
