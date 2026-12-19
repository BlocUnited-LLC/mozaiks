# ADR 0029: Deterministic subscriptions on MozaiksPay

Date: 2026-12-15

Status: accepted (implementation staged). The work lands in the order given in
[Implementation order](#implementation-order). The rows of the
[policy table](#policy-table) take effect with the owner's sign-off, recorded
on the pull request that adds or changes them.

The Decision and Rules sections state the target. A statement about the
repository as it is today is marked **Current**: verified at `4ba07a9ba` and
cited by path and symbol. A statement about the hosted service names App Zero
(`mozaiks-app`) and was verified on its `main` at `0052e5686`. Everything else
is target state that does not exist yet; **Planned** names the work package
(WP) or pull request that delivers it.

## Decision

Model output cannot be made identical from run to run, so subscriptions and
payments stop depending on it, and models are left nothing to decide about how
money moves.

1. **One payment provider.** Every Mozaiks app that takes money uses
   MozaiksPay, selected by code from the money flows the owner approved. The
   factory offers no provider choice and never generates a payment-processor
   adapter. One account model and one credential type serve hosted and
   self-hosted apps.
2. **The model runs only where judgment is needed.** Apps that take no money,
   token-only and orders-only apps, typed Studio edits and revisions with
   nothing new to place end through a declared, code-only entry outcome before
   any agent turn. The only commercial output a model produces is a proposal:
   the lowest tier that unlocks each approved feature, an AI-usage proposal and
   typed unmet needs. A proposal compiles free until the owner confirms it.
3. **The owner types every amount.** Confirmation is a receipt bound to
   fingerprints, to the grid that was shown and to the route that confirmed it.
4. **One pure compiler.** The confirmed decision, and nothing else, compiles
   into every subscription artifact: plan file, gates, capabilities, pages and
   fingerprints. Page wiring and other model output never change who may use
   what.
5. **Proof before selling.** Every build that takes money is proven against
   scenarios derived from its own catalog, judged by an independent oracle that
   reads the plain-language policy table. Nothing sells without a passed proof,
   an owner receipt, and a running fingerprint and runtime that match what was
   proven.
6. **Typed changes against one head.** After confirmation every change is a
   typed patch applied by code against one decision head per app. Existing
   subscribers keep the terms pinned on their subscription; an edit changes
   only the offer for new sales, and only MozaiksPay can move a subscriber
   onto newer terms, at renewal
   ([ADR 0030](0030-reviewed-evidence-and-subscription-changes.md)).
7. **A fence around model-written code.** Generated code cannot reach billing
   internals, keys, routes or plan state.
8. **Enforced mechanisms only.** Guarantees rest on checks inside CI jobs that
   branch protection already requires, on runtime and provisioning refusals
   against persisted data, and on owner-only live-key steps. `CODEOWNERS` is
   advisory in this repository and carries no guarantee.
9. **MozaiksPay is the name people see.** Product surfaces, factory chat
   agents and public OSS text name MozaiksPay. Processor names remain only where
   law or detection requires them, and nothing false is ever said.
10. **One contract everywhere.** The hosted product and self-hosted apps use the
    same plan-file contract, loader, fingerprint, change rules, single writer
    and oracle.

## Context

Current:

- Selling is a server setting or a per-build choice, not the money flows the
  owner approved. `MONETIZATION_ENABLED` defaults to `false` in the
  `context_variables.yaml` of four factory workflows: `ValueEngine`,
  `DesignDocs`, `SubscriptionContractDesigner` and `AgentGenerator`. Studio's
  **Build with monetization** choice (`buildResolveContext` in
  `factory_app/workflows/extended_orchestration/ui/transitions/AppTypeSelector.js`)
  sends `monetization_enabled: true` and `builder_options.monetization.enabled`
  for one build, and the pricing designer treats either as a request to sell
  (`_monetization_requested` in
  `factory_app/workflows/SubscriptionContractDesigner/tools/save_subscription_contract.py`).
- The pricing designer no longer takes a model turn on a build that sells
  nothing (WP3E, #1302). `SubscriptionContractDesigner` is a step in eight
  build sequences in
  `factory_app/workflows/extended_orchestration/extension_registry.json` and a
  dependency of two workflows. Its `orchestrator.yaml` declares an
  `entry_outcome`, `subscription_entry_outcome` in
  `tools/save_subscription_contract.py`, which records the no-subscription
  result from code and ends the run as `not_monetized` when neither setting
  asks to sell, the run carries no change request, no saved subscription is
  being revised and no selected app's saved contract sells or is unverifiable.
  Otherwise `ContractDesignerAgent` speaks, and a structured-output failure
  there can still fail a build that sells.
- A self-managed path still exists. The `entitlement_dispatch` pack
  (`factory_app/build_context/entitlement_dispatch/`) lets an app write its own
  assignment records, and `BillingFulfillmentSource` in
  `mozaiksai/core/billing/fulfillment.py` accepts sources other than
  `mozaikspay`, including `manual`, `custom` and `test`.
- The generated-bundle check refuses any payment provider other than
  MozaiksPay (#1298). `_scan_payment_provider_leaks` in
  `factory_app/workflows/AppGenerator/tools/generated_bundle_scanner.py`
  refuses a `payments` integration other than MozaiksPay and anything under
  `services/adapters/payments/`, and the `commerce` pack's checkout is paid
  only through MozaiksPay (`CHECKOUT_PROVIDER` in
  `factory_app/build_context/commerce/templates/modules/commerce/backend/service.py`).
  The self-managed `entitlement_dispatch` provider id remains
  (`ManagedMonetizationProvider` in
  `factory_app/workflows/AppGenerator/tools/managed_monetization_contract.py`).
- Generated apps pin the runtime that built them (WP5R, #1303).
  `render_requirements` in
  `factory_app/workflows/AppGenerator/tools/requirements_scanner.py` writes the
  line `runtime_requirement` in `mozaiksai/source_revision.py` returns, which
  installs that exact commit's archive, and `read_bundle_runtime` in
  `mozaiksai/core/runtime/app/provenance.py` refuses a bundle whose runtime is
  not pinned.
- The provider id is fixed. `MOZAIKS_PAY_PROVIDER_ID = "mozaiks_pay"` in
  `factory_app/workflows/AppGenerator/tools/managed_monetization_contract.py`
  is the value the hosted service requires.
- An owner edits an accepted app's live plans without a rebuild (#1308):
  Customer plans, `CustomerPlans` in
  `mozaiksai/core/runtime/app/live_catalog.py`. See
  [Revisions, delivery and the runtime](#revisions-delivery-and-the-runtime).
- No money flow of a generated app is proven end to end, and App Zero has not
  opened subscription sales for generated apps (its
  `generated_app_subscription_sales` platform flag is off). The access, grant,
  plan-change and deletion rules were never written down in one place, so each
  layer decided them on its own.

## Rules

### Provider, accounts and credential

- MozaiksPay is the only payment provider. Code selects the `mozaikspay` pack
  from a non-empty `money_flows`; there is no provider field in any model
  schema, no processor adapter, SDK or alternative path. `monetization_provider:
  mozaiks_pay` stays the provider id. Planned: WP3C. Current (#1298): the
  generated-bundle check already refuses any other payment provider (see
  [Context](#context)); the provider field and the self-managed
  `entitlement_dispatch` choice remain until WP3C.
- Sales run on the MozaiksPay platform account. The app owner's share goes to
  their MozaiksPay wallet. A payout is a transfer to a payout account set up
  through payout onboarding, where the payee accepts the payment processor's
  terms. Planned: hosted work (WP6d). Owner payouts stay off until Mozaiks
  turns them on (policy row `payouts.owner_payouts_off_until_approved`).
- One MozaiksPay credential (client id and secret) per app and environment,
  bound to a registry record, serves hosted and self-hosted apps. Planned: WP7.

### Naming and honesty

- Product copy, chat replies, factory prompts and public OSS text name
  MozaiksPay and never the processor behind it. Answers about processors come
  from a fixed catalog rendered from the flows that actually work; a model
  never improvises them. Planned: WP3C (factory prompts and chat), WP6b
  (hosted surfaces).
- Current from this ADR's pull request: public docs, `README.md`, `CLAUDE.md`,
  `AGENTS.md` and `CHANGELOG.md` name no payment processor from the fixed list
  of names kept in `tests/test_user_facing_processor_names.py`. A name missing
  from that list is not caught, so review of the exact head remains the guard
  for any other processor. The only docs region where a processor may be named
  is [Legal and disclosure limits](#legal-and-disclosure-limits).

### The selling switch: `money_flows`

- `money_flows` is a closed list the owner approves on the concept card. It
  replaces `MONETIZATION_ENABLED`, so one process can build selling and
  non-selling apps side by side. An empty list means the app takes no money.
  Planned: WP3C.
- The list is staged: a value enters the enum only in the pull request that
  makes it work end to end. `subscriptions` and `token_purchases` enter in
  WP3C, `one_time_sales` in WP6c and `marketplace_payouts` in WP8. Until then a
  wanted flow is recorded as not available, and the concept card says so.
  Planned: WP3C, WP6c, WP8.
- Each value maps to exactly one set of compiled outputs. Planned: WP3C.

### The entry outcome

- An optional, declared `entry_outcome` in a factory workflow's orchestrator
  runs a code-only function before any agent turn. It ends no-money,
  token-only, orders-only, typed-patch and nothing-to-place runs of the pricing
  designer, so validation of model output cannot fail those builds. Current
  (WP3E, #1302): the mechanism (`OrchestratorEntryOutcomeSpec` in
  `mozaiksai/core/workflow/declarative/contracts.py`, run by
  `finish_with_entry_outcome` from `orchestration_patterns.py`) and the
  no-money case (`subscription_entry_outcome`). Planned: WP3C for the
  token-only, orders-only, typed-patch and nothing-to-place cases, which need
  `money_flows`.
- It is factory-only: generated-workflow validation refuses it
  (`ENTRY_OUTCOME_FACTORY_ONLY` in
  `mozaiksai/core/workflow/contract_validation.py`). It does not replace AG2
  execution; when the function does not end the run, the AG2 run proceeds
  unchanged. Current (WP3E, #1302). A `run_when` condition on sequence steps
  was rejected because it breaks required dependencies.

### What a model may decide

- The model proposes placements only: for each approved feature, the lowest
  tier of `free`, `basic`, `plus`, `pro` or `premium` that unlocks it, plus an
  AI-usage proposal and closed unsupported needs. Every field has a default.
  It may propose at most three paid tiers; the owner may add a fourth.
  Planned: WP3C.
- The owner types every amount: prices, currency, interval, token allowances
  and packs. No model writes an amount, a plan id, a capability id, a gate or
  any customer-facing text about payments. Planned: WP3C.

### Compiler, gates and proof

- A pure compiler (no clock, environment, filesystem, network, model output or
  page wiring) turns the confirmed decision into the plan file, gate map,
  capabilities, page variants and fingerprints. Planned: WP3C.
- Gates are a function of the confirmed decision alone. Proposed placements,
  and confirmed placements in an unpriced tier, compile free. Whether a page
  offers a gated action is a display-only note. Planned: WP3C.
- Every build that takes money is proven: contained conformance scenarios
  derived from its own catalog, judged by the oracle against the policy table,
  recorded as a proof bound to the catalog fingerprint, decision digest, source
  and runtime revision. Planned: WP5.

### Revisions, delivery and the runtime

- One decision head per app with compare-and-swap, and append-only lineage.
  Planned: WP3C, WP5.
- Existing subscribers keep their pinned terms; owners edit the offer for new
  sales (policy row `catalog.subscribers_keep_pinned_terms`,
  [ADR 0030](0030-reviewed-evidence-and-subscription-changes.md)). Current
  (#1308): Customer plans (`CustomerPlans` in
  `mozaiksai/core/runtime/app/live_catalog.py`) keeps one compare-and-swap
  catalog per app with its revision history. An owner can change plan names,
  descriptions, prices in the plan's currency and the placement of editable
  features, add plans and retire a plan for a replacement; `_proposed` refuses
  changes to other features, usage limits, token allowances, currency, free
  versus paid, and the Free plan's identity and price. The Free plan's
  editable features can move like any plan's, so an edit can make a free
  action paid. Fulfillment pins each
  subscriber's features, limits and allowances on the assignment record
  (`_plan_snapshot` in `mozaiksai/core/billing/fulfillment.py`), entitlement
  checks prefer that snapshot (`ConfiguredEntitlementAdapter._capabilities_for_record`
  in `mozaiksai/core/runtime/app/entitlements.py`), and `CustomerPlans._preview`
  refuses to publish while an affected subscriber is unpinned. Moving existing
  subscribers needs a billing adapter and the owner's separate confirmation
  (`CustomerPlans._publish`); Studio passes none (`dashboard_customer_plans` in
  `mozaiksai/hosts/studio.py`), so today an edit never changes an existing
  subscription.
- Delivery to apps is push plus signed pull: the same idempotent,
  order-independent commands reach hosted apps by push and self-hosted apps by
  signed push when reachable and signed pull at boot and every 60 seconds.
  Planned: WP4 (commands), WP7 (signed push and pull).
- A closed import allowlist keeps model-written code away from billing,
  token, entitlement and fulfillment internals, credentials and the app's own
  billing routes, and the fulfillment ingress accepts only the MozaiksPay
  producer. Planned: WP3C (static fence), WP4 (producer binding).
- An exported app pins the exact OSS commit that built and validated it, or
  export is refused by name. Current (WP5R, #1303): see [Context](#context).

### Enforcement

Guarantees rest only on:

- checks inside the CI jobs branch protection already requires (this ADR adds
  one, the [trust split](#trust-split), to the required `lint` job);
- runtime and provisioning refusals against persisted data;
- steps that need the owner's live keys.

`.github/CODEOWNERS` exists but is not enforced (Current: branch protection on
`main` does not require code-owner reviews), so no guarantee in this ADR relies
on it.

### Decisions for this round

- An upgrade applies now: a new paid period starts, with credit for the unused
  time on the old plan. A downgrade applies at the end of the paid period.
- Tokens never exceed the plan's allowance per paid period; the grant is net of
  credited time (policy row `grants.paid_period`).
- The self-hosted per-sale fee is data, equal to the hosted per-sale fee at
  launch.
- All proof runs locally against the processor's test mode; no staging
  environment is used.
- Live AI builds never run in CI. They run only at milestones the owner
  approves, on the cheapest working model, within the owner's budget.

## Policy table

`mozaiksai/core/subscriptions/policy_table.yaml`
(`schema_version: mozaiks.subscription_policy_table.v1`) states every rule
above that decides who gets access, what is granted, how plans change, how
money is split and what happens when things end, one plain-language row at a
time, with the few typed fields code will read. It names no processor.

- Current: only tests read it: `tests/test_subscription_policy_table.py` for
  parse, shape and first-match reachability of the access rows, and
  `tests/test_user_facing_processor_names.py` for naming.
  `scripts/check_subscription_trust_split.py` names its path as protected. It
  is not packaged (`MANIFEST.in` has no rule for it) and no runtime code
  reads it.
- Planned: a strict loader (`policy_spec.py`, WP3) reads it, and packaging
  includes it then. The resolver (WP3), the fulfillment writer (WP4) and the
  compiler (WP3C) read the rows through that loader. The conformance oracle
  (WP4, WP5) parses the table itself and imports no runtime code, including
  `policy_spec.py`, so the oracle never shares an interpretation of a row with
  the code it judges.
- Every row names the money flows it applies to. Rows whose flows are only
  `one_time_sales` or `marketplace_payouts` take effect when that flow ships.
- The owner signs the rows off on the pull request that adds or changes them.
  Rows (and the `money` bounds) marked `owner_decision` are defaults the owner
  confirms explicitly before live sales, with counsel where the row says so.
  Rows that set a new default beyond the agreed design carry
  `owner_decision`, and so do the `owner_share` rows that state the fee rule.
  Rows that restate existing pack behaviour, such as
  `orders.stock_reduced_once` (the `commerce` pack's inventory rule), do not.
- The fee rule is the owner's decision of 2026-12-17: one MozaiksPay fee for
  every sale, 3.5% (350 basis points) of the full sale price, rounded down to
  the cent; the seller gets the rest, and the payment processor's fee is not
  deducted first (`owner_share.<flow>`). It replaces the 2026-09-12 basis net
  of the processing fee. A record made under an earlier basis keeps its own
  arithmetic and is never repriced (`owner_share.recorded_on_each_payment`).
  Mozaiks' own sales carry no fee and no owner share
  (`owner_share.mozaiks_own_sales`). A generated app's customer buying AI
  tokens is that app owner's sale, recorded as held earnings
  (`owner_share.token_purchases`). The app owner's commission on a
  marketplace sale is also taken on the full price; that part is a default
  the owner confirms. Planned: App Zero implements the rule in
  [BlocUnited-LLC/mozaiks-app#722](https://github.com/BlocUnited-LLC/mozaiks-app/pull/722)
  (head `662e4255`, not merged), in `app/services/mozaikspay_fee.py`
  (`split_sale`). Current on App Zero `main`: the subscription take
  (`compute_subscription_take_fields`) records a gross fallback because the
  payment message never carries the processing fee; one-time checkouts take
  3.5% of the full amount (`compute_marketplace_fee_fields`); and a generated
  app customer's AI token purchase is not recorded as the owner's earning
  (`WalletService.on_checkout_payment_succeeded` skips `token_top_up`).
- A token pack grants the catalog amount and a mismatching message is
  refused (`grants.token_pack`). That is an owner decision: it conflicts with
  BlocUnited-LLC/mozaiks-app#722, which credits the amount a checkout
  recorded, so a checkout that recorded 100 tokens is credited 100 there and
  refused here once the catalog says 200. Current: the runtime credits the
  `token_amount` the message carries (`BillingFulfillmentService._apply_wallet_credit`)
  and does not compare it with the catalog.
- Safety refunds of pack tokens count what is left of each pack, never the
  balance, so tokens granted later never make a spent pack refundable
  (`lifecycle.safety_suspension_refunds`). This is a target: the token wallet
  keeps one balance (`TokenWalletLedger`), not what is left of each pack.
- Granted tokens are taken back only by a refund or a chargeback
  (`grants.taken_back_only_on_refund`). Current: a `refund_applied` or
  `chargeback_applied` fulfillment command debits its `token_amount` once
  (`_TOKEN_DEBIT_EVENTS` and `BillingFulfillmentService._apply_wallet_debit` in
  `mozaiksai/core/billing/fulfillment.py`); the ledger refuses a debit larger
  than the balance unless the wallet allows a negative balance
  (`TokenWalletLedger.debit` in `mozaiksai/core/tokens/wallet.py`). Plan
  changes and cancellations never debit.
- The renewal backstop is added once, to the period's end
  (`windows`, `limits.renewal_backstop_hours`). App Zero's hosted assignment
  rows already store the period end plus 72 hours in their own `expires_at`
  (`PROVIDER_RENEWAL_GRACE` and `provider_expiry` in
  `app/modules/hosted_billing/backend/hosted_assignment.py`), and the OSS
  runtime compares a stored `expires_at` with the current time and adds
  nothing (`ConfiguredEntitlementAdapter._check_single_plan`), so no reader
  adds the 72 hours a second time.
- Owner payouts are gated, not sales (`payouts.owner_payouts_off_until_approved`).
  Current on App Zero `main`: the `real_payouts` platform flag
  (`app/config/platform_flags.yaml`) is off, and while it is off payout
  requests, payout setup links and payout account setup are refused
  (`request_payout`, `get_connect_url` and `setup_payout_account` in
  `app/modules/wallet/backend/service.py`). The payout compliance runbook
  (`docs/operations/runbooks/mozaikspay-payout-compliance.md`) requires its
  approval, evidence stamp `MOZAIKS_PAYOUT_COMPLIANCE_APPROVED_AT`, before
  payouts are enabled for anyone. No sale, including Mozaiks' own, waits on
  payout setup.
- Two kinds of ending are kept apart. An app that stops selling, including a
  suspension for a reason other than safety, cancels customer subscriptions
  at period end (`lifecycle.app_stops_selling`). An app suspended because it
  is unsafe cuts access at once, cancels every subscription, opens refunds
  of unused paid time, unused pack tokens and unfulfilled orders within one
  business day with their status visible (money is sent when funding is
  available; unfunded refunds show "pending funding" and go to support),
  never refunds a subscription's included tokens twice, and charges those
  refunds to the app's owner. What the owner's balance and held payouts
  cannot cover is recorded as the owner's debt. Whether MozaiksPay pays
  customers before recovering it, the limit per app, who absorbs
  unrecoverable losses and who pays after a mistaken suspension are set by a
  funding policy the owner must explicitly approve; live sales stay disabled
  until then
  (`lifecycle.app_suspended_for_safety`,
  `lifecycle.safety_suspension_refunds`,
  `lifecycle.safety_suspension_costs`,
  `lifecycle.safety_suspension_shortfall`). Planned: the runtime and hosted
  support for both lands with WP4 and WP6a/WP7.
- Account deletion asks the customer to confirm a notice first (access ends
  at once, renewals stop, no automatic refund of the current period, 14 days
  to restore), keeps the account restorable for 14 days, and only then
  cancels what remains and erases billing data. Restoring brings back data,
  balances and access for the rest of a paid period, but never turns renewal
  back on without the customer's choice and never undoes a refund
  (`lifecycle.subject_deletion`, `lifecycle.subject_deletion_restore`,
  `lifecycle.subject_deletion_erasure`).
- The table is protected: see [Trust split](#trust-split).

## What is not proven

The table writes these down, but no build has proven them end to end (its
`unproven` section). Nothing here claims they work until a build proves
them.

- **Yearly billing.** `intervals` allows a yearly plan, but no yearly
  subscription has been proven. In particular, how a monthly token allowance
  is given across a yearly period is unproven: the wallet keys a monthly
  allowance by the calendar month of the fulfillment message that grants it
  (`TokenWalletLedger.ensure_plan_allowances` in
  `mozaiksai/core/tokens/wallet.py`), and a yearly plan renews once a year.
- **Currencies other than the US dollar.** The table lists five currencies,
  but every payment path exercised so far is in US dollars. App Zero's wallet, which holds owners'
  shares, is USD-only: a subscription share in another currency is parked
  (`parked_currency_unsupported` in `_journal_subscription_revenue_share`,
  `app/modules/hosted_billing/backend/service.py`) and
  `WalletService.credit_app_earnings` refuses scoped earnings in another
  currency.
- **Tokens during a free trial.** By `grants.paid_period` a trial period, for
  which nothing is paid, grants no tokens, but no build has proven what a trial
  grants. Today the runtime grants a plan's allowance on an activation or
  update message without knowing what was paid
  (`BillingFulfillmentService._apply_plan_allowances` in
  `mozaiksai/core/billing/fulfillment.py`); the net-of-credit grant is Planned
  (WP4).

## Trust split

The rules that judge subscription behaviour must not change in the same pull
request as the code they judge. Current from this ADR's pull request:
`scripts/check_subscription_trust_split.py` runs in the required `lint` job
(`.github/workflows/ci.yml`, step "Subscription trust split") and refuses a
change that touches both groups. The step runs the base commit's copy of the
check (`git show HEAD^1:scripts/check_subscription_trust_split.py`) with
`python -I`, so a pull request that edits the check is judged by the copy
already on `main`. The check must therefore stay standard-library only (a test
enforces it): a broken copy on `main` could only be replaced through
`ci.yml`. The head copy runs only while the base has none, which is
this ADR's pull request and the push run of its merge to `main`. The step runs
directly after checkout and Python setup, before any step that runs code from
the repository (installing the package, the source hygiene scan and the
governance guardrails), so nothing the pull request brings runs before the
check.

- **Protected set:** `mozaiksai/core/subscriptions/policy_table.yaml`,
  `mozaiksai/core/subscriptions/conformance/oracle.py`,
  `mozaiksai/core/subscriptions/conformance/scenarios.py`, everything under
  `tests/goldens/subscriptions/`, and the check itself.
- **Runtime code:** everything else under `mozaiksai/`, `factory_app/` and
  `mozaiks_cli/`. The pack templates and the CLI are implementation the oracle
  judges, so they count.
- **Neither:** docs, tests outside the goldens, CI configuration, `web_shell/`,
  `chat-ui/` and other scripts.
- The check diffs the head against its merge base with the base branch, with
  rename detection off, so both sides of a rename count. It fails closed (exit
  2) when git cannot answer.
- Because the base copy judges each change, a new protected path takes effect
  only once the pull request that adds it to the check has merged. Until then
  the check on `main` still counts that path as runtime code, so the path is
  added to the check before any file is created at it.

A protected change and the runtime change that goes with it land in separate
pull requests. Which lands first depends on the kind of change, so that
neither order leaves CI red in between (Planned, from WP3C, except the last
item, which is Current):

- **New compiled output** (the compiler, pack templates or serialization):
  the protected pull request lands first, with goldens under the next
  `compiler_id`; the runtime pull request that bumps `COMPILER_ID` follows
  and switches them on.
- **A changed value the runtime already reads and that alters no compiled
  output** (a value inside the typed vocabulary the loader accepts, such as a
  limit): one protected pull request. The runtime follows the table through
  the loader, so no runtime pull request is needed.
- **A new row, scenario or typed value that needs new runtime behaviour**
  (for example confirming cancel-at-once on suspension, above): the runtime
  pull request lands first. Its loader accepts the new value and its behaviour
  stays dormant until the table uses it. The protected pull request that adds
  the row or scenario follows.
- **A row or scenario for a flow the runtime does not yet support**: one
  protected pull request; binding tests skip it until the runtime declares the
  flow supported.
- **A change to the check's command line** (a new flag): the protected pull
  request that teaches the script the flag lands first, and the `ci.yml`
  change that passes it follows, because CI runs the copy of the script
  already on `main`.

The switches that make those orders safe:

- Goldens live under `tests/goldens/subscriptions/<compiler_id>/`. Scenario
  classes and table rows carry the money flows they apply to (every table row
  already does).
- Binding tests run only the entries whose `compiler_id` equals the runtime's
  declared `COMPILER_ID` and whose flows the runtime declares supported. They
  fail when no golden exists for the declared id.
- Any runtime change that alters compiled output bumps `COMPILER_ID`.
- Goldens for the currently declared `compiler_id` are never edited in place.
  The protected-only pull request after a `COMPILER_ID` bump deletes the
  goldens of the old version.
- Empty package markers for the protected modules land with the preceding
  runtime pull request: WP3 creates `mozaiksai/core/subscriptions/__init__.py`
  and `mozaiksai/core/subscriptions/conformance/__init__.py`.
- A compiler change that alters a golden's `terms_fingerprint` must name an ADR.

Residual risk. These are not protected, and review of the exact head is the
last guard for each:

- `.github/workflows/ci.yml`: a pull request can remove the step, make it
  non-failing, switch it back to the head copy, or move it after a step that
  runs repository code (which could then tamper with the checkout or the
  environment), together with runtime code.
  `tests/test_subscription_trust_split.py` refuses those edits: the exact step
  body; no `if`, `continue-on-error`, `env`, `shell` or `working-directory` on
  the step; no `if`, `continue-on-error`, `needs`, `env`, `defaults` or
  `container` on the `lint` job; no workflow-level `env` or `defaults`; and
  only checkout and Python setup before the step. The same pull request can
  edit that test too, so the test is a tripwire, not a stop. Making the check
  unbypassable needs a separately required check that runs from the base
  branch, which is a branch-protection change for the owner.
- The binding tests outside `tests/goldens/subscriptions/` and the planned
  `policy_spec.py` loader are runtime-side, so a runtime pull request can
  change how the runtime reads a row. The oracle stays independent because it
  imports neither.

## Legal and disclosure limits

This is the only section of the docs where a payment processor may be named.
Today it names none. The surfaces below are exempt from the naming rule by exact
path only, never by directory:

- Privacy policies list the processors MozaiksPay uses. The generated
  privacy-policy template's payment section carries counsel-approved text
  (Planned: WP3C), and the hosted product's privacy and terms pages do the same
  (Planned: WP6b).
- Terms of service.
- Payout setup, where a payee accepts the payment processor's terms.
- The processor's own hosted payment pages, which MozaiksPay does not control.
  The business name on customers' card statements is not exempt: the owner
  sets it to MozaiksPay in the processor account (an owner decision).
- Public git history and earlier pull request text, which stay discoverable.

Seller of record, tax and payout terms are decided by the owner with counsel
before live sales. Nothing false is said anywhere: the factory and its chat
never deny that a third-party payment processor exists, and answers about
processors come only from the fixed catalog.

## Relationship to issue #411

[Issue #411](https://github.com/BlocUnited-LLC/mozaiks/issues/411) is a design
prompt, not architecture authority. This ADR **adopts** its narrow part for
subscriptions only:

- one typed, closed decision record per app is the single authority for
  commercial meaning;
- a pure compiler derives every subscription artifact from it; model output
  enters only as proposals, which compile free;
- stable ids, canonical bytes, fingerprints and closed references, following
  the pattern of [ADR 0023](0023-approved-role-grants-for-generated-apps.md);
- typed patches against one head with compare-and-swap, and append-only
  lineage.

It **defers** the typed decision ledger. Receipts and lineage record who
confirmed which fingerprint through which channel. They carry no rationale
authority and never override the decision. There is no ledger for other
domains, and the [ADR 0007](0007-generalized-semantic-compiler.md) Slice 5
authority cutover is untouched.

| #411 question | Answer for subscriptions |
|---|---|
| 1. Single authority | The app's subscription decision head. |
| 2. Model vs ledger | Placements, owner terms and lineage live in the decision; receipts hold only who confirmed which fingerprint and how. |
| 3. Ledger to model versions | Each receipt binds a `decision_digest` and catalog fingerprint. |
| 4. Superseding | A typed patch creates a child head; lineage is append-only. |
| 5. Identity and serialization | Closed tier, plan and feature ids; canonical bytes; sha256 fingerprints; closed references. |
| 6. Prompts as inputs | Model output is a proposal that compiles free until the owner confirms it. |
| 7. Derived plans | The compiler is pure and its only input is the decision. |
| 8. Edits and drift | Compiled paths are recompiled and compared at scan; a hand-edited plan file fails to load. |
| 9. Refinement | Typed patches through a classifier-free route; free-text requests produce a proposal the owner confirms. |
| 10. What changes | `MONETIZATION_ENABLED`, the designer's output schema, the self-managed `entitlement_dispatch` pack (removed by WP3C) and the fulfillment sources other than `mozaikspay` and `test` (removed by WP4); see Implementation order. |
| 11. Proof and cutover | The work packages below, each with its own tests; deletions land in the same pull request as their replacement. |
| 12. Decided vs deferred | Decided here: the rules and mechanisms. Deferred: the ledger, other domains, and the exact schemas, which land with their work packages. |

## Relationship to other ADRs

- [ADR 0001](0001-public-architecture-and-oss-strategy-boundary.md): for apps
  that take money, this ADR reverses its "MozaiksPay ... is not mandatory"
  sentence and its rejection of "Make MozaiksPay mandatory"; see that ADR's
  amendment. Replaceability now means replacing the processor inside hosted
  MozaiksPay.
- [ADR 0004](0004-mozaikspay-first-commercialization-boundary.md): this ADR
  supersedes its default-provider clause and its `entitlement_dispatch`
  override; see that ADR's amendment.
- [ADR 0020](0020-generated-app-contained-runtime-acceptance-scope.md): to be
  amended to acceptance scope 3.0 when WP5 makes the subscription proof a
  required subresult. It is not amended before that behaviour exists.
- [ADR 0007](0007-generalized-semantic-compiler.md): the subscription compiler
  joins the B2A allow-list (WP3C); the Slice 5 cutover is unchanged.
- [ADR 0023](0023-approved-role-grants-for-generated-apps.md): a gated action
  must be callable by the roles the approved access policy grants; repairs may
  not add roles.
- [ADR 0030](0030-reviewed-evidence-and-subscription-changes.md) (proposed):
  owners edit the offer for new sales in Customer plans without a rebuild,
  existing subscribers keep their pinned terms, and only MozaiksPay moves a
  subscriber onto newer terms, at renewal. The policy row
  `catalog.subscribers_keep_pinned_terms` states the same and replaces this
  ADR's earlier rule that a sold plan id is frozen.
- [ADR 0026](0026-build-scoped-reviewed-pack-selection.md) (proposed): the
  `mozaikspay` pack is selected by code from `money_flows`, inside reviewed
  pack selection. Its provider-choice language (an explicit owner provider
  choice at design review, and a distinct self-managed assignment provider) is
  superseded from WP3C; see the note under that ADR's status.
- [ADR 0003](0003-pre-1-0-oss-proprietary-boundary-freeze.md) and
  [ADR 0005](0005-reference-factory-and-proprietary-build-intelligence-boundary.md):
  learned pricing and packaging strategy stay private; the OSS mechanism is
  rules, compiler and proof.

## Alternatives considered

- A provider choice in the decision, the `entitlement_dispatch` path or
  app-owned payment adapters: rejected; one provider means one pack, one facade
  and one fake provider, all proven on every build.
- Running platform-account and connected-account charging side by side:
  rejected; one account gives one event stream and one test-mode proof.
- Keeping several credential types side by side: rejected; one authentication
  path to secure and test.
- An exemption for internal OSS docs, or improvised chat answers about
  processors: rejected; the public repository is user-facing.
- `MONETIZATION_ENABLED`, or a model choosing packs: rejected in favour of the
  closed, staged `money_flows`.
- Ignoring the designer's output in its save tool, `run_when` on sequence
  steps, lifecycle tools or a relaxed schema alone: rejected; only a code-only
  entry outcome makes the non-selling path unable to fail.
- Per-plan design by the model with ids, prices and text: rejected; a total
  placement is the smallest closed task code can check.
- Gating only placements a page reaches: rejected; two builds of one decision
  must enforce the same access.
- Freezing every sold plan id, so that each change is a new version:
  replaced by Customer plans (#1308, ADR 0030), where owners edit the offer
  for new sales and existing subscribers keep the terms pinned on their
  records.
- Computing the owner's share net of the processing fee (the 2026-09-12
  hosted basis): replaced by the owner's 2026-12-17 full-price rule. The net
  basis needs each payment's processing fee, which the hosted service's
  payment messages do not carry.
- Granting tokens by paid value, or topping up against the old grant:
  rejected; the first leaks tokens on upgrades and the second depends on
  message order. The net-of-credit grant balances with time paid for.
- Treating `CODEOWNERS` as a stop: rejected; it is not enforced, and every
  agent pushes as the only collaborator.
- Pinning `mozaiks=={__version__}`: rejected; the proof must test what ships.
- Signed owner receipt files or recorded immutable compilers as trust anchors:
  rejected in favour of the owner-signed table and the trust split, which need
  no key management.

## Consequences

- Builds that sell nothing stop depending on a pricing model turn (WP3E), which
  directly serves the build-reliability priority.
- Owners see one payment name, one set of rules and one proof per selling build.
- Changing a rule and the code that follows it takes two pull requests, in the
  order [Trust split](#trust-split) gives for that kind of change.
- The self-managed path (WP3C), the fulfillment sources other than
  `mozaikspay` and `test` (WP4) and `MONETIZATION_ENABLED` (WP3C) are deleted
  by their replacing work packages. A self-hoster who wants a different
  payment integration owns it outside the generated billing contract, and
  Mozaiks hosting refuses apps that carry one (Planned: G15, hosted work).
- The hosted service never needs a payment's processing fee to compute an
  owner's share: one fee, 3.5% of the full price, applies to every sale
  (policy rows `owner_share.*`; Planned: BlocUnited-LLC/mozaiks-app#722).

## Implementation order

1. WP0: this ADR, the policy table, the trust-split step, neutral public text
   and the reference build prompts in `scripts/journeys/`.
2. Hosted-service fixes for its own subscriptions (hosted work; App Zero #715,
   merged, made App Zero's own Cloud subscriptions provider-only).
3. WP3E: the designer's entry outcome (merged, #1302; the no-money case).
4. WP5R: exported apps pin the runtime that proved them (merged, #1303).
5. WP3: one strict plan file and one resolver.
6. WP4: order-independent, producer-bound fulfillment and the net-of-credit
   grant; protected oracle and scenarios first.
7. The hosted product moves onto that runtime (hosted work).
8. WP3C: the compiler, the closed decision and the MozaiksPay-only factory;
   `subscriptions` and `token_purchases` enter `money_flows`. #1298 (merged)
   already refuses other payment providers in generated apps.
9. WP5: generated apps sell, and every selling build is proven.
10. Hosted selling for generated apps (hosted work).
11. WP6c: one-time orders; `one_time_sales` enters `money_flows`.
12. Owner payouts after payout onboarding and the payout compliance approval
    (hosted work; `real_payouts` stays off until then).
13. WP7: self-hosted apps sell with one credential, push and pull.
14. WP8: marketplace payouts; `marketplace_payouts` enters `money_flows`.

Current: no money flow of a generated app works end to end, and the
`money_flows` enum does not exist yet. MozaiksPay code paths exist today for
subscriptions and token top-ups (the `mozaikspay` pack and the fulfillment
commands). For one-time orders the `commerce` pack's checkout is MozaiksPay
only (#1298): `start_checkout` emits a checkout request naming MozaiksPay, and
`record_checkout_result` refuses a result from any other provider
(`CommerceService` in the pack's `backend/service.py` template). The hosted
side of order payment is WP6c; App Zero keeps buyer checkout closed (its
`generic_checkout_sales` platform flag is off). Marketplace payouts have no
path.

## Reversibility

Medium risk: the policy table, the decision record and the plan-file contract
become contracts that generated apps and the hosted service carry. Reversing
them needs a migration and communication, not a rewrite of published history.

## Affected Invariants

From `ARCHITECTURAL_INVARIANTS.md`:

- **1. Public Framework Contracts Stay Provider-Neutral.** Strengthened for
  processor neutrality: no processor mechanics in OSS contracts or generated
  apps, and no processor names outside the legal surfaces listed under Legal
  and disclosure limits. Narrowed for apps that take money: portability now
  means replacing the processor inside hosted MozaiksPay, and such apps depend
  on that service (see the ADR 0001 amendment).
- **2. Generated Artifacts Must Not Contain Raw Secrets.** Unchanged in kind;
  the fence keeps MozaiksPay credentials away from model-written code.
- **3. Agents Produce Candidates; Deterministic Code Validates and Promotes.**
  Strengthened: models only propose placements; code compiles everything else.
- **4. Public Schemas and Contracts Are Classified and Versioned.** The policy
  table and later contracts carry explicit schema versions.
- **6. Authority Bypass Semantics Must Not Expand Casually.** Fulfillment
  writes become producer-bound; no new bypass kind is added.
- **7. Mozaiks App Dogfoods Public Framework Contracts.** The hosted product
  uses the same loader, rules and oracle as generated apps.

## OSS Boundary

Keep OSS: foundational. The policy table, compiler, resolver, writer, oracle
and trust split are generic mechanism every app that takes money needs, and the
hosted service must verify with the same code. Payment-processor mechanics,
credentials, fee tables and payout execution stay in the private hosted
service.

## Validation

Current, in this ADR's pull request:

- `tests/test_subscription_policy_table.py`: the table parses with a loader
  that refuses duplicate keys; its rows are complete and consistent; every row
  names its flows; under first-match every input finds an access row and every
  access row decides some input; every flow has the stop-selling row; the fee
  rows use the full-price basis and say they are Planned; the windows name the
  period end, not a stored expiry; and the reconciled grant, catalog, payout
  and unproven entries are present.
- `tests/test_subscription_trust_split.py`: the classification matrix, real
  merge commits checked with the exact CI step body, a change that weakens the
  check itself refused by the base copy, the step's exact body and position
  (only checkout and Python setup before it), and none of the step, job or
  workflow keys listed under the residual risks above.
- `tests/test_user_facing_processor_names.py`: no listed processor name in
  public Markdown, the reference prompts or the table, outside the legal
  section above.
- `web_shell/tests/traversalScenarios.test.js`: the reference build prompts
  load through the strict scenario loader.

Planned gates, each landing with its work package: G0 money flows and pack,
G1 entry outcome and placement shape, G2 owner terms, G3 readiness, G4
revision classification, G5 compile invariants, G6 assembly, G7 scan, G8
contained conformance, G9 proof admission, G10 sale admission, G11 runtime
load, G12 explicit catalog check, G13 fulfillment ingress, G14 user-facing
naming, G15 hosted deploy admission, G16 payout admission, G17 export runtime
pin and G18 trust split (current from this ADR's pull request).
