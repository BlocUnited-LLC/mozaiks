# Subscription Pricing Catalog

Mozaiks apps use `app/config/subscriptions.yaml` as the canonical subscription
and entitlement contract. The contract answers:

- which plans exist
- which plan is the default
- which capabilities each plan grants
- which usage limits and token allowances apply
- which provider-neutral non-token add-on products can be displayed or requested
- which provider-neutral usage charge policies apply
- where active subscription assignments are read from

Public pricing pages often need a different shape than enforcement. A hosted
product may sell platform access, token packs, hosting, domains, marketing, or
other service lines on one page. Those service lines should not become separate
entitlement files unless they are genuinely separate apps.

In generated apps, SubscriptionContractDesigner selects approved
`included_features` per plan. The factory derives the capability IDs and
`plans[].capabilities` written to this runtime file; the designer does not
author free-text capability IDs. Only approved module actions are selectable;
workflow features cannot be sold until launch enforces plan grants
([#770](https://github.com/BlocUnited-LLC/mozaiks/issues/770)). Initially shared actions omit a static
manifest gate. The configured runtime also checks every compiled module feature
against the live plans. Pricing groups and usage limits are display-only. Usage limits do
not currently enforce quotas ([#770](https://github.com/BlocUnited-LLC/mozaiks/issues/770)).

## Customer plans

For an accepted single-product app, open Customer plans at
`/apps/:appId/billing` in Studio. The matrix and the standalone
`SubscriptionContractDesigner` chat edit the same versioned draft. Saving a
chat review never runs a generator or publishes terms. Preview shows subscriber
impact before the owner confirms publication. Restoring an earlier revision
also produces a draft. Stale requests require a reload. Use app refinement for
new features, usage limits, protected grants, and multi-product contracts.

Each plan shows its own description beside its price. A workspace that hosts
apps can give the designer its own context, for example the terms its payment
provider applies to every sale: a `build_context/{name}/context.yaml` that lists
`SubscriptionContractDesigner` in `applies_to_workflows` and declares a
`catalog` asset with a projection to `ContractDesignerAgent` reaches the
designer in the build journey and in this chat alike. See
[build context packs](../workflows/build-context-packs.md).

The accepted configuration seeds `CustomerPlanCatalogs` in the app data database.
A single compare-and-swap update makes the approved revision visible to pricing,
checkout and module authorization. Owner, workspace, accepted build, and seller
come from the host. Regeneration preserves live terms when the implemented
feature inventory and each plan's protected grants, limits and allowances
stay compatible. Changes to those terms require explicit contract review.
New paid plans appear in the default pricing group or the first group that
accepts plans if the default group only lists add-ons.
Keep Studio and a self-hosted app on the same app data database. An app with
an authorized billing connector instead reads its provider's active catalog
over the authenticated `POST /api/mozaikspay/v1/subscription/catalog` contract.
The provider returns only the app ID, active revision and provider-neutral
catalog. A provider outage blocks affected actions and checkout.

The public billing facade projects the recurring amount, currency and interval.
Checkout must present the revision shown during review. A stale selection
requires a new quote. Managed publishers implement `CatalogPublisher` and
must verify subscriber scope, retain previous terms and reconcile partial
provider writes under the same idempotency key before reporting sync success.
Only a managed publisher can offer transitions at renewal. Existing active
subscriptions keep their pinned grants, limits and allowances, even if the
plan retires. Pin older assignments before publishing. A cancellation ends
that entitlement at its paid-through date. A new subscription uses the
then-current offer. Trials, discounts and seat changes require provider
support and separate review before a transition.

Managed fulfillment checks the installed app ID even on cancellations and
updates without a grant list. An omitted grant list uses installed grants.
An explicit empty list requests no editable features. Old revisioned receipts
that omitted the list were hashed as an empty list. Retrying such a command
after an upgrade can return a content conflict. Reconcile the original
receipt before issuing any new command.

Older apps need one upgrade to the runtime and generated billing facade,
including the matching API client, action schemas and pricing UI. Verify the
accepted bundle retains its reviewed contract and the plan capability list
includes initially shared features. Regenerate once when those inputs are
missing. Subsequent eligible plan edits require no new bundle.

## Contract Shape

`mozaiks.subscriptions.v1` supports optional `pricing_catalog` display metadata:

```yaml
schema_version: mozaiks.subscriptions.v1
label: Example SaaS
default_plan_id: free

add_on_products:
  - add_on_id: hero_weekly
    label: Hero Placement - Weekly
    description: Promoted placement for seven days.
    kind: marketplace_placement
    billing_mode: one_time
    required_capability: marketplace.placements.order
    capability_groups: [marketplace.placements]
    duration_days: 7
    price:
      amount_cents: 9900
      currency: usd
      display: "$99/week"

pricing_catalog:
  default_group_id: platform
  groups:
    - group_id: platform
      label: Platform
      description: Core app access and collaboration.
      kind: subscription
      plan_ids: [free, pro, enterprise]
      capability_groups: [platform, billing]
    - group_id: tokens
      label: AI Tokens
      description: Included managed AI usage by plan.
      kind: service
      plan_ids: [free, pro, enterprise]
      capability_groups: [ai_tokens]
    - group_id: marketing
      label: Marketing
      description: Optional marketplace promotion add-ons.
      kind: add_on
      add_on_ids: [hero_weekly]
```

`pricing_catalog` is display metadata only. It does not grant access, create
prices, create payment-provider products, or replace `plans[].capabilities`.
When root `add_on_products` are declared, `pricing_catalog.groups[].add_on_ids`
must reference those add-on ids. `add_on_products` may carry provider-neutral
cash price display metadata, but they still do not grant entitlements, reserve
inventory, create orders, start checkout, or own fulfillment state.

Usage-based customer charge policy belongs beside the plan contract, not in the
provider pricing catalog:

```yaml
usage_charge_policies:
  - meter_id: ai_tokens
    label: AI usage
    source: runtime_llm_usage
    basis: provider_cost_usd
    markup_percent: 35
    rounding: cent
```

This policy estimates what the app charges its users from measured runtime
usage. It does not store provider price IDs, checkout URLs, invoices, tax, or
payment settlement state.

Provider-cost overrides are separate from subscriptions. If an operator has
negotiated OpenAI/Anthropic rates, internal model rates, or a temporary patch for
the generated provider catalog, they should use
`MOZAIKS_USAGE_PRICING_OVERRIDE_PATH`. Do not put provider-cost overrides in
`subscriptions.yaml`; keep `subscriptions.yaml` focused on customer-facing
plans, usage allowances, and markup policy.

## Rules

- Keep one canonical `subscriptions.yaml` for plan enforcement.
- Do not create `app/config/pricing.yaml` or hardcode plan data in page YAML or
  JSX when a subscription contract exists.
- Put customer-facing usage markup in `usage_charge_policies[]`.
- Keep provider model costs in the runtime usage-pricing catalog, refreshed from
  the generated provider reference plus local overrides.
- Use `pricing_catalog.groups[]` for pricing tabs or service selectors.
- Every `group.plan_ids[]` entry must reference a declared `plans[].plan_id`.
- Which plans a tab shows is one rule, applied by the loader, the live catalog
  publisher and the renderer alike: the tab's `plan_ids`; when none are listed,
  every plan, unless the tab is `kind: add_on` or sets `show_plans: false`. A
  `show_plans: false` tab (for example an AI tab that only explains included
  usage) shows no plan cards, must not list `plan_ids`, and never receives a
  newly published plan.
- A group may carry its own display copy, with the same shapes as the
  `PricingCatalog` page section: `entry_line` (`{ text, action?: { label, href } }`,
  `href` an app path such as `/signup`), `strip` (up to four short strings),
  `faq` (up to twelve `{ question, answer }`) and `compare`
  (`{ title?, columns?, rows: [{ label, note?, values: { plan_id: true | false | text } }] }`,
  naming declared plans only, including in v2 product groups). It is display
  text only and must promise only what the plans grant.
  SubscriptionContractDesigner does not author it. Retiring a plan in Customer
  plans removes it from every compare table; a new plan joins a table only when
  the copy is edited, so copy never blocks a plan change.
- On a page, a `PricingCatalog` section's own `compare`, and its static
  groups', may name only plans in that section's static `plans`. A catalog
  read from an endpoint takes its compare copy from the `subscriptions.yaml`
  group instead.
- Put provider-neutral non-token add-on product metadata in root
  `add_on_products[]`, then reference those ids from
  `pricing_catalog.groups[].add_on_ids`.
- Add-on checkout, order state, fulfillment, inventory, and settlement behavior
  remain app-owned or provider-pack-owned.
- Provider-specific price IDs, checkout URLs, invoices, settlement, and hosted
  product policy must not live in the OSS subscription enforcement schema.
- Generated pages should render groups when present and fall back to a single
  plan-card group when absent.

MozaiksPay Checkout is the recommended hosted checkout surface for generated SaaS
subscription and token top-up flows when `monetization_provider=mozaiks_pay` is
selected. Generated apps call the MozaiksPay hosted
billing API at `/api/mozaikspay/v1/...` through the app-owned MozaiksPay client
and billing facade using `MOZAIKSPAY_API_BASE` plus an app-scoped
`MOZAIKSPAY_API_KEY`. The separate merchant payments API at
`/api/v1/mozaikspay/...` is for app/merchant payment operations and should not
be substituted into the subscription entitlement flow.

## Generation

`SubscriptionContractDesigner` owns the semantic plan decision. It reads upstream
context from `concept_overview`, `concept_blueprint`, `backend_design_document`,
`design_surface_map`, `experience_spec`, `monetization_enabled`, and
`builder_options`, then emits:

- `subscription_config_file`: provider-neutral plan design with
  `plans[].included_features` selected from the approved feature inventory;
  the save tool compiles the canonical `app/config/subscriptions.yaml` payload
- `pricing_catalog`: optional display groups inside that same payload
- `add_on_products`: optional provider-neutral non-token add-ons referenced by
  pricing groups inside that same payload
- `usage_charge_policies`: optional app-level usage markup or fixed token
  pricing policy inside that same payload
- `plan_design_rationale`: traceable reasons that map upstream signals to plan,
  entitlement, quota, and pricing group decisions

The saved contract includes derived `selected_features_by_plan`, capability
grants, and gates for module actions that differ between plans. The model does
not author those derived fields. A saved contract predating this selection
format must be rebuilt by rerunning SubscriptionContractDesigner.

When a chat UI is available, the workflow presents the normalized output as a
`SubscriptionContractReview` artifact before downstream generators consume it.
The review surface shows the subscription plans, token wallets, token
allowances, add-on products, derived gated module actions, metering
declarations, generated file preview, and guardrails. The owner must confirm
the plan. Requesting changes leaves downstream `subscription_contract` context
empty until the agent revises the contract.

On return to the chat, a cached review is read-only until the server identifies
the current review and confirms it still accepts responses. Switching views
never submits a choice. The card waits for the server to acknowledge a decision
before showing success, and keeps the owner's requested changes if the response
fails.

`AppGenerator` and `AgentGenerator` consume the saved contract. They may choose
different UI primitive variants for the pricing surface, but the data source
must remain the existing app-owned `billing_portal.list_plans` facade action
reading `config/subscriptions.yaml`. It is public-readonly, without permissions
or an entitlement gate; managed checkout stays behind the provider client.
Subscription page requirements use routes already approved in
`experience_spec.pages`, including the pricing surface designed before the
subscription contract.

## Upgrading from a locked action

The web shell installs one subscription overlay. A schema submit/delete or a
direct button call to the generated `moduleAction` opens it only for a verified
HTTP 402 `ENTITLEMENT_REQUIRED` denial that identifies the module, action,
capability and signed-in scope. Token depletion, permissions, generic payment
errors and background reads stay separate. Pages, chat tools, inline controls
and artifacts share the same helper. For a click handler that awaits other work
before calling the module, pass `{ upgradePrompt: true }` as argument five.
Use `{ upgradePrompt: false }` for background loads. Keep the original view
mounted when handling the thrown error.

The default adapter uses the app's live `billing_portal` catalog, subscription
status and version-checked checkout. Hosted products can supply their own
commercial policy via `installSubscriptionUpgrade(adapter)` from
`@mozaiks/chat-ui/ui`. Each offer must include the requested capability.
An optional `Information` component can show billing help for older events
without a scoped denial. Those events cannot start checkout or resume work.
The original tab retains its route and draft during provider checkout. By
default the return URL carries a random nonce. When the server fixes the
return route, the adapter can instead store that nonce in the checkout tab
(the fourth argument to `checkout`) and match it on return. Its
`checkoutReturn()` then supplies `{ id, cancelled }`. A 30-minute tab-local
bookmark stores identifiers and a route digest. A return signal asks the
original tab to recheck the same gate. The server resolves the current scope
and verifies the permission and entitlement through
`POST /api/subscriptions/access/{module}/{action}`, without running the action.

For automatic return to a specific draft use
`{ upgradePrompt: { resumeKey } }` and subscribe in the owning view with
`registerUpgradeResume(resumeKey, refreshView)`. Use a lowercase SHA-256 digest
of the scoped view and record IDs. Unsubscribe on unmount. Registering again
on the original route with the same key rechecks a pending checkout against
current server access, including after switching views in the same tab. The view owns its
normal draft persistence and revision checks across reloads. The callback can
refresh the same view after a verified grant. It must never submit a mutation
or treat payment as approval. Existing apps must update their shell, runtime,
module helper and billing facade together. No offer is created for a free app.

## Every plan action answers visibly

A plan button must never be silent. Within 1.5 s each enabled control
navigates, opens an on-screen dialog or result panel that holds focus, or
shows a focused on-screen `role=status` / `role=alert` message. A disabled
control names its reason with `aria-describedby`.

`PricingCatalog` enforces this for its cards. `onPlanAction` and
`onAddOnAction` may return an `ActionOutcome` object, or a Promise of one,
and the catalog renders it directly under the clicked card, scrolled into view
and focused:

| `kind` | Renders | Focus |
|---|---|---|
| `navigate` | `{ href, label?, external? }`: navigates and shows "Opening …" | the status |
| `panel` | `{ title, message?, content?, actions?, focus? }`: a labelled region | first form field, else the heading |
| `notice` | `{ message, title?, actions?, busy? }`: `role=status` | the message |
| `error` | `{ message, title?, actions?, retry? }`: `role=alert`, with Retry | the message |
| `checkout` | `{ session, adapter?, title?, description? }`: `CheckoutPanel` | the dialog heading |

While a Promise is pending the slot shows a focused, busy status. A rejected
Promise becomes an error with Retry. Returning nothing keeps the older
behaviour, so existing callers work unchanged. Optional page copy sits under
the cards: `entry_line` (a line with one in-app link, such as a free entry
point), `strip` (up to four short assurances), `faq` and `compare` (a
"compare all features" table). A pricing group carries the same fields for
its own tab (see Rules above). Copy must only promise what the plans grant.

`CheckoutPanel` is a focused dialog whose body a host adapter mounts with
`mountCheckout(container, session)`, returning `{ destroy() }`. Close and
Escape call `destroy`; a failed mount shows "Checkout could not open. Nothing
was charged." The default adapter redirects to the session's `checkout_url`.

The billing adapter (`installSubscriptionUpgrade(adapter)`, read back with
`subscriptionAdapter()`) gains `startCheckout`, `mountCheckout`,
`loadSubscription`, `changePlanHref` and `openPayments`. A schema page submit
whose `href` is the adapter's declared checkout action
(`checkoutModule`/`checkoutAction`) or payments action
(`paymentsModule`/`paymentsAction`) runs through the adapter, whatever the
control (a plan card, `ActionButton`, `Button`, `Form` or header action), and
the page shows the outcome it returns. For checkout the plan comes from the
card, the form values or the action payload (`plan_id`), and a `revision` the
control supplies wins over the section's data. A Modal footer action that
answers this way keeps the dialog open and shows the outcome inside it (a
refusal, or the checkout panel over the dialog). Only the latest action of a
section can answer: a newer click, closing or reopening the modal, or leaving
the page aborts the pending adapter call through its `signal` and drops its
late result, so an old click never replaces a newer answer or opens checkout
on its own. That covers ordinary actions too: a stale success never refetches,
closes its modal (which would cancel the newer action) or shows anything, and a
superseded workflow start (through `useWorkflowStart`'s `signal` option) never
opens its chat or shows or logs its error. The MozaiksPay pack's `/pricing` binds each plan
to `billing_portal.start_subscription_checkout` this way. Every failed section
action on a schema page now shows a focused alert.

Hosts with a fixed or sticky header set `--mozaiks-scroll-offset` once, for
example `:root { --mozaiks-scroll-offset: 72px }`. Outcome containers use it
as `scroll-margin-top`, so a result never lands under the header.

`web_shell/live-traversal/plan-journey.js` checks any subscription app the
same way:

- `assertEveryControlAnswers(page, { root, prepare, reset, exclude })` clicks
  every enabled control under `root` (on every tab) and throws a list of the
  controls that did not answer. Each control is identified by its tab and
  position, so two buttons with the same label are checked separately. A
  result counts as on screen only when `elementFromPoint` at its first line
  hits it, so a fixed header covering it fails the check. A busy status, or a
  dialog that holds an `aria-busy` element, is pending until it settles.
- `runPlanJourney({ page, plan, actor, steps: { pay, cancel, advancePastPeriodEnd, readAccess } })`
  expects access denied before paying, granted after paying and after
  cancelling, and denied after the period ends. It returns a
  `mozaiks.plan_journey.v1` receipt.
- `planStateFixtures(catalog)` builds the five pricing states: signed out,
  signed in with sales closed, sales open, dry run, and error.

The rule lives in `control-answer-probe.js`, which the Factory's own driver
also injects: builds that select the MozaiksPay pack check the generated
`/pricing` and `/billing` in the sealed preview and record the result as
`plan_controls` beside the browser check. It is evidence only and never
changes that check's status.

## Managed single-product receipts

For a managed v1 plan, a revision delivered with the deployment credential
for the loaded app can carry the purchased feature list, including an empty
list. Only features in the editable inventory may differ from an installed
plan. New generated plan IDs require an explicit, verified list and cannot
introduce usage limits or token allowances. The assignment stores those grants so reusing a plan ID for new sales
preserves a previous customer's terms. A receipt without a list uses the
installed grants. An ordinary billing administrator cannot assert a managed
revision by filling in the same fields. When a generated subscription ends,
the current default plan determines which shared features remain available.

## Boundary

OSS owns:

- loading and validating `subscriptions.yaml`
- provider-neutral entitlements, usage limits, and token allowances
- provider-neutral customer usage charge estimate policy
- provider-neutral non-token add-on product metadata
- provider-neutral pricing catalog display grouping
- generic UI primitives that can render grouped plan/add-on cards

Apps and hosted products own:

- commercial copy and exact prices
- payment provider adapters and price identifiers
- checkout, portal, invoice, refund, and settlement actions
- service-specific policies such as marketplace placements or managed hosting
