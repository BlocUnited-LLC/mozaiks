# App Bundle Declaratives

App bundle declaratives are the files under an app workspace's active app root
that describe an app without requiring changes to framework runtime code.

## Purpose

Declarative files should describe durable app intent:

- what pages exist
- what workflows exist
- what module actions or backend actions are callable
- what events are emitted or handled
- what shell, theme, and admin defaults apply

Runtime code can then load and validate those files instead of relying on
hardcoded app-specific branches.

## Canonical Families

### `app/config/`

Authenticated apps declare `config/auth.yaml` using the shared typed
`mozaiks.auth.v2` contract. AppLoader validates it and checks agreement with
`app.json.authRequired`. `/api/shell-config` exposes its public browser settings
and the backend's effective auth mode. The shared shell enables local development
identity only when the backend explicitly allows it. Factory exercises these
same declarations; see [Factory security](../../guides/factory-security.md).

AppGenerator carries approved access intent in nullable `AppBuildPlan.auth_mode`,
using the runtime's `AuthMode` values. An explicit mode updates the mode and
signup handoff while retaining provider handles, routes and unrelated settings.
A null mode preserves an existing auth contract. Public signup still requires
registration to be enabled at the configured provider; email recovery requires
the provider's mail delivery setup.

Final app assembly supplies app-owned `config/ai.json` and brand identity even
without a full schema save or ThemeCapture output. The assistant uses the app's
purpose and only artifact-backed workflow references. A real model provider must
be configured separately; customer apps do not inherit builder credentials.

Initial app admin bootstrap reads `platform_user_email` from the authenticated user's
existing app-scoped backend profile. Caller/model context cannot supply this
server-owned field. Missing profile email leaves bootstrap for operator setup;
ordinary refinement retains the verified baseline admin list. A pre-app design
revision uses initial bootstrap only when the existing revision baseline owner
has verified its canonical first-generation exception. The backend's authorized
role projection drives the shell's one Admin entry. Registry child pages remain
in the portal sidebar, and module panel references must resolve before promotion.
If a module panel names an omitted registry page, bounded Factory repair belongs
to `AdminRegistryAgent` and permits only `admin/admin_registry.yaml`. The original
build-task inventory and pack module files stay unchanged; existing repair
budgets, replay guards and validation still apply.

Runtime-facing app configuration, including AI provider settings, shell config,
admin config, and theme config. When an app needs durable runtime secrets,
`app/security/secrets.yaml` declares the secret provider/vault policy, env
handles, and secret names only. It must never contain raw credential values.

Generation, validation, and runtime share `mozaiksai.core.secrets.AppSecretContract`.
The minimal contract works with environment variables and needs no cloud service:

```yaml
version: 1
secrets:
  - env: SMTP_PASSWORD
```

Optional `provider.type: azure_key_vault` declares vault policy and each entry's
`azure_key_vault.secret_name` names a stored secret. Direct environment values
have precedence. Unknown fields, string entries, duplicate env names, and malformed
manifests fail validation without echoing submitted values. A selected app never
inherits another workspace's secret manifest. Omit the file when no app-owned
policy is needed; a configured file that is missing is an error.

`app/config/integrations.yaml` is the canonical generated-app integration
requirement contract. AppGenerator materializes it during assembly from
`AppBuildPlan.external_integrations`, capability-pack `required_integrations`,
build-task `integration_needs`, and recorded task-agent needs. It contains
service ids, the declared `category`, provider-neutral purpose, required
lifecycle point, setup lane metadata, frontend-safe managed defaults, required
field names, and `required_by` references. It must never contain raw API keys, OAuth tokens,
passwords, webhook secrets, or provider SDK state.

MozaiksPay is the only payment provider. The rule is declared and structural:
every requirement declares a valid `category` (a missing or unknown one is
`INTEGRATION_CATEGORY_REQUIRED`), a requirement with `category: payments` must
name provider `mozaikspay`, and no file may live under
`services/adapters/payments/`, whatever setup lane the requirement uses. The
category, never the integration's name, decides what is a payment, so a
`payment_reminders` email connector or a maps connector called `square` is
unaffected. As a backstop, the generated bundle scanner also rejects strong
evidence of other processors listed in
`factory_app/build_context/AppGenerator/payment_provider_backstop.yaml` (Python
and npm SDK packages and imports, API hosts, credential env prefixes, webhook
signature headers, SDK calls). Processor names in client or adapter file names
and webhook routes count only alongside that evidence or a payments-declared
integration; module directories are never matched by name. Hand-written code that calls an unlisted payment host without declaring it
cannot be fully detected statically; enforcement is the declared contract, the
generator prompts and this backstop together.

`app/config/targets.json` is the canonical generated-app target intent
contract. AppGenerator materializes it during assembly from the deployment
profile and deployment target plan. It records runtime shape, health path,
deployment profile, allowed deployment lanes, expected environment variable
names, and domain intent. It does not own provider execution, hosted deployment
state, cloud tenant ids, or secret values.

`app/config/subscriptions.yaml` is the canonical generated-app SaaS plan
catalog. Present only in apps that sell their own plans or need end-user
feature gates. It declares each plan_id, its label, and the capability_ids it
grants. When the app also declares `assignment_store`, the platform loads it at
startup and wires the OSS `ConfiguredEntitlementAdapter` into
`ModuleExecutor`; the adapter reads the configured app data alias for active
subscription assignment state. Non-SaaS apps omit this file; all entitlement
gates pass unconditionally via `NoOpEntitlementAdapter`. A file that is
present but invalid fails application loading — it is never downgraded to
disabled enforcement, so a malformed contract can never silently grant gated
actions. Schema: `mozaiks.subscriptions.v1`.
Assignment stores may declare `tenant_id_field`, `workspace_id_field`, and
`user_id_field`; the configured adapter checks exact scoped assignments before
falling back to broader tenant, workspace, user, or app-level records. Module
dispatch keys that lookup by the caller's verified identity only.

Plans may also declare `usage_limits` for meters such as `ai_tokens`. These
limits are deterministic app intent used by admin, billing, and selected
managed-capability facade surfaces, including the MozaiksPay facade
when that pack is selected. Token measurements themselves come from runtime
AG2 1.0 usage middleware and `/api/me/usage` or `/api/admin/usage`; generated
modules must not create a second usage ledger.

Plans may also declare provider-neutral `token_allowances`, and apps may declare
`token_wallets` at the same config root. The runtime materializes allowances
into the OSS token wallet ledger and can debit those wallets from measured
usage when a wallet opts into `auto_debit_usage`. This is token accounting, not
payment processing: payment providers, checkout, invoices, and settlement remain
app-owned or hosted-product behavior.

Apps may also declare provider-neutral `add_on_products` at the same config
root for non-token purchasable services such as placements, seats, feature
unlocks, support, or credits. `pricing_catalog.groups[].add_on_ids` may
reference those add-on product ids so pricing and billing surfaces can display a
canonical product definition. Add-on products do not grant entitlements or
replace module actions; modules still own request/order state, permissions,
events, and fulfillment workflow. Payment-provider product ids, price ids,
checkout sessions, invoices, taxes, and settlement details stay in app-owned or
host-provided integration code outside `subscriptions.yaml`.

During factory builds, `SubscriptionContractDesigner` is the generic workflow
that decides whether this file is needed and emits the provider-neutral
subscription contract artifact. `AppGenerator` may then materialize exactly
`config/subscriptions.yaml` from that artifact and add matching
`actions[].entitlement_gate` values, usage/billing page requirements, and
workflow metering declarations. Non-SaaS apps produce a no-op subscription
contract and must not emit this file.

This file does not control whether the workspace is allowed to use a hosted
operator pack such as MozaiksPay. Managed capability access is enforced by the hosted
product that provides the pack. Generated app subscription config only controls
the generated app's own users, plans, usage limits, and feature gates.
When a selected managed-capability pack owns subscription assignment writes, it
declares `provides_capabilities: [subscription_write_path]` in its pack
contract. If no selected managed pack provides that capability and this file
declares `assignment_store`, the generated app must include the
`entitlement_dispatch` module so assignment writes remain deterministic without
depending on MozaiksPay or any other hosted product.

### `app/ui/pages/`

Schema-driven app pages rendered by the app UI surface.

### `workflows/`

Declarative workflow definitions for agentic execution. A workflow owns its
orchestrator config, agents, handoffs, tools, structured outputs, context
variables, hooks, and optional UI artifacts.

Builder workflows may also exist in the shared generation core, but those are
not app-owned bundle content.

### `app/modules/`

Deterministic CRUD or action surfaces that support workflows and app pages.
Modules are not AI workflows.

Canonical module companion manifests live under
`app/modules/{module}/contracts/`, not at the flat module root.

- `contracts/events.yaml` declares module-emitted event types.
- `contracts/reactions.yaml` is the canonical event-reaction contract.
- `contracts/notifications.yaml` declares notification rules derived from
  events.
- App bundles must not author `contracts/subscriptions.yaml`.
- Persistent module backends use `backend/schemas.py`, not `backend/models.py`.

### `app/brand/`

Brand assets, fonts, and theme inputs used by the shell.

`app/brand/theme_config.json` is the canonical visual identity source. It owns
brand token selection and expanded visual values: `theme.primary`,
`theme.radius`, `theme.font`, `theme.font_heading`, `theme.appearance`,
`theme.density`, plus expanded `fonts`, `colors`, `shadows`, `ui`, and
`primitives` values consumed by shared shell/chat surfaces.

Local font files live under `app/brand/fonts/` and are referenced as
`/fonts/...` from theme config. Generated artifacts must not copy font binaries
outside `brand/`. Google Fonts are declared in theme config and loaded by the
frontend theme loader. Each local font ships with its redistribution license
beside it as `<Family>-OFL.txt` or `<Family>-LICENSE.txt`;
`scripts/package_content_guard.py` enforces this for the fonts Mozaiks ships.

## Rules

- Keep one source of truth for each contract.
- Prefer explicit validation over runtime fallback branches.
- Do not encode app-specific behavior in core runtime modules.
- Do not treat app bundle files as adapters for removed contracts.
- Keep shell/navigation/chrome behavior in `app/config/shell.json`; keep visual
  tokens, typography, radius, density, shadows, and brand assets in
  `app/brand/theme_config.json`.
- Keep secret requirements and vault/provider policy in `app/security/secrets.yaml`
  when needed; generated app bundles must carry names and handles only, never
  raw API keys, tokens, passwords, connection strings, private keys, or webhook
  secrets.

## Related Docs

- [Distribution And Workspace Model](../foundations/distribution-and-workspace-model.md)
- [Canonical App Structure](canonical-app-structure.md)
- [App Manifest and Platform Targets](app-manifest-and-platform-targets.md)
- [Core, Product, and App Bundle Boundary](../foundations/core-product-app-bundle-boundary.md)
- [Workflow Authoring Contracts](../workflows/workflow-authoring-contracts.md)

