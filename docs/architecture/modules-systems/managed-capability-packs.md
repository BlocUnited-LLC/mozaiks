# Managed Capability Packs

> Superseded in part by
> [ADR 0029](../../adr/0029-deterministic-subscriptions.md) (see the
> [ADR 0004 amendment](../../adr/0004-mozaikspay-first-commercialization-boundary.md#amendment-2026-12-15-mozaikspay-only)):
> MozaiksPay is the only payment provider for apps that take money, and
> the generated-bundle check refuses any other (#1298). The `entitlement_dispatch`
> override described here is retired by ADR 0029's WP3C; until then, do not
> extend it.

Managed capability packs let generated apps consume operator-managed services
without receiving the hosted service implementation.

This is the public OSS contract. It describes the reusable pattern only. Hosted
product policy, payment-provider mechanics, payout policy, fee policy,
marketplace settlement, campaign economics, and private service registries live
outside OSS in the hosted product workspace that operates those services.

## Definition

A managed capability is a capability whose engine is operated outside the
generated app, while the generated app receives a safe app-owned surface for
calling it.

```text
generated app page
  -> generated facade module action
  -> app/services/integrations/{service}_client.py
  -> hosted service API
  -> provider/product implementation outside the generated app
```

The generated app owns its facade and local UX. The hosted product owns the
service engine.

## Ownership Boundary

| Concern | OSS owns | Hosted/operator layer owns |
| --- | --- | --- |
| Pack selection | Build-context metadata and AppBuildPlan ownership class | Which hosted services are commercially available |
| Generated app client | Thin HTTP client under `app/services/integrations/` | Hosted API implementation |
| Generated app facade | App-owned module actions and pages | Product-side module actions and provider mechanics |
| Secrets contract | Names-only env handles and connector field names | Credential issuance and secret delivery |
| Runtime effects | Provider-neutral commands and runtime enforcement | Verification of the commercial/provider fact |
| Scanner guards | Forbidden generated output rules | Private implementation inventory and readiness |

## App-Agnostic Contract

Managed capabilities must be app-agnostic at the OSS layer. A pack can be
recommended by default, but it must not become a runtime requirement or a hidden
Mozaiks product assumption.

The generic OSS contract is:

- a build-context pack descriptor that declares the capability and output rules
- app-owned facade modules that pages call through normal module actions
- thin integration clients under `app/services/integrations/`
- names-only env and secret handles
- provider-neutral runtime effects such as `BillingFulfillmentCommand`,
  `EntitlementPort`, subscription assignment records, and token-wallet debits
- scanner rules that reject hosted internals, provider SDK leakage, raw secrets,
  app-local wallet ledgers, app-local usage ledgers, and any payment provider
  other than MozaiksPay

The selected adapter owns only the external fact source. For money, that source
is MozaiksPay, the only payment provider Mozaiks apps use: a generated app never
contains another payment provider's client, adapter, webhook, SDK or
credentials, whether managed or bring-your-own-key. Non-payment entitlement
facts (an operator grant, a test fulfillment command) may come from elsewhere.
After verification, the effect must cross into OSS through the same
provider-neutral fulfillment and entitlement boundaries, so the app-facing
facade actions, `config/subscriptions.yaml`, entitlement gates, and token guard
behavior do not depend on the provider's internals.

Pack-level capability flags are the machine-readable part of that boundary.
For monetization, a managed pack that owns subscription assignment writes must
declare the following in `contract.yaml`:

```yaml
provides_capabilities:
  - subscription_write_path
```

The factory and generated bundle scanner use this flag to decide whether
`entitlement_dispatch` is required. The decision is not hardcoded to MozaiksPay:
any selected `managed_capability` pack can provide the same capability, and no
non-managed pack can bypass the generated app's self-hosted assignment writer.

## Pack Shape

Reusable packs live under a named build context:

```text
factory_app/build_context/{pack_id}/
├── context.yaml
├── contract.yaml
├── provider_api_contract.yaml      # optional public API shape
└── templates/
    ├── services/integrations/{pack_id}_client.py
    ├── modules/{facade_module}/
    ├── ui/pages/
    └── config/
```

`context.yaml` registers the pack and declares only structural metadata:

- `context_id`
- `applies_to_workflows`
- `assets[]`
- optional `pack`
- optional `capabilities`
- optional `facades`
- optional `projections.context_variables`

`contract.yaml` declares typed generation rules:

- `selection_rules`
- `required_integrations`
- `required_outputs`
- `forbidden_outputs`
- `runtime_boundaries`
- `facades`

Templates mirror the generated app tree under `app/`.

`required_outputs` entries declare who writes each path. `owner: templates`
(the default) is written from the pack's templates at every assembly;
`owner: workspace` is written from its template at genesis and then belongs to
the workspace; any other owner (`generator`) is work the pack asks a model to
author. Pack-owned outputs (template outputs, and workspace outputs the pack
ships a template for in a genesis build) are never model work: plan review
builds no task for them, a worker's copy is discarded, and assembly takes them
only from the templates. Every `owner: templates` path must ship a template.
See [AppGenerator Output Assembly Contract](../builder/appgenerator-output-assembly-contract.md#rejection-and-pack-owned-outputs).

## Factory Planning and Structured Outputs

The same build-context registry also supplies local template packs. Preserve
each descriptor's `capability_source`: a `generated_module` pack supplies app
modules, while a `managed_capability` supplies access to an external service.
The source classification does not decide which files an agent writes;
`required_outputs[].owner` and the verified templates decide that ownership.

AppGenerator's existing planning hook renders descriptors and typed contract
rules for `AppPlanAgent`. It includes output paths with their owners and applies
managed-service facade/client instructions only when a managed capability is
present. A template-backed local module must not inherit the managed-service
prohibition on generating `modules/{pack_id}/` or be scheduled for a backend
rewrite simply because its source is `generated_module`.

The agent returns the existing `AppBuildPlanOutput` structured output. Its
finite source, surface and implementation choices remain the canonical schema;
the prompt does not introduce another plan or template language. Plan admission
resolves the selected pack, removes tasks for template-owned outputs and retains
app-owned work such as pages and generator-owned smoke fixtures. Only tasks
that still own their module manifest reserve optional event companions; a
fixture-only task cannot reclaim a template-owned `contracts/events.yaml`, and
a fully supplied module does not acquire a new task for an unrequested event
file. Assembly
verifies the pack identity and materializes static files or strict Jinja
templates locally. Worker copies cannot replace pack-owned files.

Nonempty launch-time `capability_packs` are admitted selections consumed by
assembly, not just catalog suggestions. Do not project an entire catalog into
that field to offer choices. Use the catalog projections for discovery and the
existing trusted selection path for actual packs.

DesignDocs projects verified selected-pack capabilities, runtime boundaries,
surface ownership, facades and static module action identities into its agent
prompt through its workflow middleware. The action projection uses the same
verified pack module contracts used by page binding; Jinja module manifests
are not included in that static projection. Unverified pack claims and bare
app-owned `generated_module` ids do not provide pack guidance. The projection
does not select a pack, grant permissions, or constrain app-wide visual
identity. Template implementations stay in the deterministic materializer.

The formatted planning and design blocks do not establish a token or spend
cap: raw descriptor exposure and later revision/dependency context can still
include additional data or generated source. Qualify each workflow's actual
input projection before claiming complete model-driven generation.

The integration checks in `tests/test_designdocs_selected_pack_context.py`
exercise trusted selected-pack guidance through the DesignDocs prompt
middleware. `tests/test_pack_planning_structured_outputs.py`
exercise typed plan admission and ownership with the real Content pack.
`tests/test_pack_outputs_are_not_model_work.py` and
`tests/test_content_starter_materialization.py` cover local assembly and runtime
consumption. These are fixture-based proofs, not fresh model or browser builds.

## Generated App Output

A selected managed capability may generate:

- `app/services/integrations/{service}_client.py`
- `app/modules/{facade_module}/module.yaml`
- `app/modules/{facade_module}/backend/*`
- `app/ui/pages/*.yaml`
- names-only config such as `app/config/subscriptions.yaml`
- env handles in `.env.example`

It must not generate:

- hosted product modules
- provider SDK wrappers for the managed service
- payment-provider webhook handlers
- app-local wallet or payout engines
- provider customer/account IDs
- raw credentials
- hosted product fee, settlement, or campaign policy

## Facade Rule

Pages should bind to generated app facade modules, not directly to hosted
service internals.

Good:

```text
page -> /api/modules/billing_portal/create_checkout_session
     -> app/services/integrations/mozaikspay_client.py
     -> hosted MozaiksPay API
```

Bad:

```text
page -> /api/modules/hosted_billing/create_subscription_checkout_session
page -> /api/modules/mozaikspay_checkout/create_checkout_session
page -> payment-provider SDK
```

The facade keeps the generated app deterministic and replaceable. If the hosted
service changes providers, the generated app contract does not need to change.

## Auth And Secrets

Managed packs declare integration requirements as structured fields. Public
configuration may be frontend safe; secret fields must remain backend-only and
names-only in generated artifacts.

Example:

```yaml
required_integrations:
  - service: service_id
    provider: hosted_provider
    kind: api_key
    required_fields:
      - name: api_base
        type: url
        frontend_safe: true
      - name: api_key
        type: secret
        frontend_safe: false
```

Generated artifacts may include env names such as:

```text
SERVICE_API_BASE=
SERVICE_API_KEY=
```

They must not include real values.

The generated Mozaiks Cloud and MozaiksPay clients treat an app's saved connector
and its scoped vault secret as one provider configuration. Missing or unreadable
secrets, incomplete saved configuration, and connector lookup failures stop the
request with a configuration error. A process environment key cannot complete a
saved connector, including one left without a readable secret after a vault
scope migration. Reconnect that app's connector through the authorized setup
flow. Environment configuration remains available for the documented local or
self-hosted setup when no app connector record exists.

Generated Cloud deployment and domain facades bind credential lookup to the
runtime-injected `ctx.app_id`; a missing context identity stops the action.
An action's `app_id` parameter identifies the provider operation's target and
does not choose the connector, even when omitted or different from the host app.
The normal usage-report path also retains this identity: status uses `ctx.app_id`
and the background reporter requires the configured `MOZAIKS_APP_ID`. An explicit
dedicated usage key and endpoint remain a separate operator configuration.

Factory template updates apply to newly materialized bundles. Operators must
also inventory and update existing generated copies of these clients, Cloud
facade services, and usage reporter before enabling connector-dependent traffic;
rebuilding the OSS package alone does not replace those app-owned files or
migrate their credentials.

## Runtime Effects

If a managed service changes runtime state, the effect must cross the boundary
as a provider-neutral command or event.

For monetized or metered apps:

```text
trusted external fact
  -> provider-neutral fulfillment command
  -> app/config/subscriptions.yaml assignment/token effect
  -> EntitlementPort / token guard enforcement
```

The runtime should not care whether the trusted fact came from MozaiksPay, an
enterprise invoice system, a test fixture, or a custom provider adapter.

## MozaiksPay As Recommended Managed Adapter

MozaiksPay is the recommended managed monetization pack when the app needs
subscriptions, billing portal redirects, token top-ups, usage status, or paid
feature gates. It is materialized only when the structured plan explicitly sets
`monetization_provider: mozaiks_pay`.

That selection is modular:

- generated apps get a MozaiksPay client/facade
- runtime entitlements and token guards remain provider-neutral
- the payment implementation lives outside the generated bundle
- another explicitly selected adapter can satisfy the same facade/fulfillment
  boundary

The generated app should see MozaiksPay-branded API handles, not raw payment
provider details.

This default is intentional and compatible with OSS portability. OSS may contain
the public app-facing MozaiksPay capability contract, generated facade
expectations, request/response shapes, client scaffolding, provider selection
configuration, and default recommendation behavior. OSS does not need to expose
BlocUnited-only operational internals such as provider credential topology,
payment processor adapters, fee or markup implementation, merchant operations,
wallet and payout internals, settlement logic, or private operational tooling.

A self-hosted developer must be able to select or implement another compatible
payment provider where the canonical capability contract supports it. The
generated app depends on the capability/facade boundary, not on BlocUnited's
hosted money-movement implementation.

For the concrete MozaiksPay app-facing provider shape, see
[MozaiksPay Provider Contract](mozaikspay-provider-contract.md). That contract
documents the generated client, facade actions, provider API paths, replacement
semantics, and credential handles without describing hosted payment, payout,
settlement, or merchant-operation internals.

## Provider Replacement

If a user explicitly wants another provider, do not fork the runtime. Generate
an `external_adapter` boundary that satisfies the same app-facing contract:

- facade action creates checkout or portal session
- adapter verifies the provider fact
- adapter emits or applies a provider-neutral fulfillment command
- runtime entitlements and token guards remain unchanged

This keeps the framework reusable without requiring OSS to become a payment
platform.

## Scanner Requirements

Generated bundle scanners should reject managed-capability leakage:

- raw provider imports for managed services
- app-local wallet ledgers for hosted wallet services
- app-local usage ledgers when OSS runtime owns token accounting
- direct calls to hosted internals such as product module routes
- webhook handlers for managed payment/provider callbacks
- provider customer/account IDs in generated config
- raw secrets in source, config, deployment artifacts, or docs
- any payment provider other than MozaiksPay, in every bundle whether or not a
  managed lane is selected: a requirement declared `category: payments` with a
  provider other than `mozaikspay`, a requirement without a valid category,
  anything under `services/adapters/payments/`, and, as a backstop, strong
  evidence from `build_context/AppGenerator/payment_provider_backstop.yaml`
  (SDK packages and imports, API hosts, credential handles, webhook signature
  headers, SDK calls; processor-named clients, adapters and routes only with
  that evidence). Undeclared hand-written code calling an unlisted payment host
  cannot be fully detected statically

Scanner rules are contract driven. A selected managed capability pack
declares `forbidden_outputs` in its verified `contract.yaml`; the generated
bundle scanner enforces those path prefixes, and ignores a selected row's own
inline `forbidden_outputs`. Shared scanner rules also block known managed-service route patterns
such as direct `/api/modules/{hosted_internal}/...` calls.

## Decision Checklist

Use this when adding a capability to AppGenerator:

- Is the capability universal runtime/platform behavior?
  Use `host_universal`.
- Is it a reusable OSS pack with deterministic templates?
  Use `framework_pack`.
- Is it operated by a hosted product or operator service?
  Use `managed_capability`.
- Is it app-specific business logic?
  Use `generated_module`.
- Is it an app-owned direct integration with an outside provider?
  Use `external_adapter`.

For `managed_capability`, verify:

- generated app output is only client, facade, config, pages, and env handles
- provider mechanics are outside the generated app
- entitlement/token effects cross through provider-neutral runtime commands
- scanner guards block internal/provider leakage
- tests cover pack materialization and app loading

## Cross References

- [AppGenerator Capability Planning](appgenerator-capability-planning.md)
- [Module System](module-system.md)
- [MozaiksPay Provider Contract](mozaikspay-provider-contract.md)
- [Build Context Packs](../workflows/build-context-packs.md)
- [Monetization Contract](../mozaiksai/monetization-contract.md)
