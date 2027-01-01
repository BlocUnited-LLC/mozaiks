# Main branch placeholder and compatibility audit

**Snapshot:** December 26, 2026, `origin/main` at `1dfdae5a335f6bf4755a5d4f88c9283d066cfb0e`.

This is a cleanup backlog, not a behavior change. It follows the
[pre-production replacement policy](../agent-engineering-contract.md#pre-production-replacement-policy)
and updates the findings, not the historical results, of the
[July audit](dead-code-legacy-audit.md).

## Scope and evidence

Inventoried 3,719 tracked files and searched tracked Python, JavaScript/TypeScript,
declarative contracts, scripts, infrastructure, and CI for compatibility readers,
aliases, unimplemented behavior, placeholders, and no-op paths. Traced selected
hits through registrations, callers, or tests. The audit covers the OSS runtime,
platform, Studio, Factory, CLI, shared UI and web shell, and reference apps.
It does not certify all unmarked code as reachable or dead. It does not inspect
private consumers, stored deployments, untracked generated bundles, or live
provider behavior. Positive deletion recommendations below are narrow; absence
from a text search is not proof that a public or dynamically loaded surface is dead.
Code links refer to the audited snapshot.

## Remove or correct first

| Finding | Evidence and recommended change | Acceptance |
| --- | --- | --- |
| R1. Unused AppGenerator repair-loop input | `max_revision_attempts` appears only in the [quality tool signature](../../factory_app/workflows/AppGenerator/tools/review_module_contract_quality.py#L106) and is advertised by the [structured contract](../../factory_app/workflows/AppGenerator/structured_outputs.yaml#L2021) as reserved. It cannot alter attempts. Remove the field and argument together and update callers, prompt references, and fixtures that still send it. Do not add a loop to justify the field. | Tool binding and structured-output validation still succeed; passing and blocking module quality results do not change. Check `agent_message` separately as a possible output/tool protocol slot. |
| R2. Stale primitive barrel TODO | The [primitive barrel](../../chat-ui/src/ui/primitives/index.js#L14) says the registry and renderer are yet to be added. Both ship under [page-renderer](../../chat-ui/src/ui/page-renderer). Remove or correct the comment; move neither implementation. | No exports or registrations change. |

## Adjust live behavior; do not delete it as dead

| Finding | Evidence and recommended change | Acceptance |
| --- | --- | --- |
| A1. Refinement integration validation cannot pass deterministically | The [refinement runner](../../mozaiksai/control_plane/validation_runner.py#L600) skips an empty surface and returns a warning for every nonempty one. [Promotion policy](../../mozaiksai/control_plane/promotion_policy.py#L151) can require that evidence. A local composition probe confirmed the blocker (see below). This is separate from the [AppGenerator connector checkpoint](../../factory_app/workflows/AppGenerator/tools/integration_readiness.py#L57). Distinguish static contract checks from explicit review for facts that cannot be established offline. Reuse existing deterministic checks; never mark a warning as completion. | Exercise no integration, valid and invalid declarations, and manual review; verify the corresponding promotion decisions with real runner output. No paid provider calls. |
| A2. Refinement routing accepts retired field names at multiple boundaries | The [manifest models](../../mozaiksai/control_plane/schema.py#L103), [override loader](../../mozaiksai/control_plane/loader.py#L264), and [request model](../../mozaiksai/control_plane/implementations/refinement_router.py#L295) accept `artifact_kind` / `default_artifact_kind` and related request aliases in place of `build_family`, `default_build_family`, `build_key`, and `build_record_id`. This is live, including in [loader tests](../../tests/test_control_plane_loader.py#L298). Inventory authored harness packs, API callers, and resumable records before converting internal producers and deleting duplicate readers. These request aliases are not a reason to rename fields on distinct artifact-reference models. | Canonical inputs route as before, including checkpoint re-entry; obsolete inputs fail clearly, or a documented migration covers evidenced durable/external consumers. Run loader and router tests. |
| A3. Brownfield summary has two names and several readers | The [ExistingAppDiscovery prompt](../../factory_app/workflows/ExistingAppDiscovery/agents.yaml#L604) and [output model](../../factory_app/workflows/ExistingAppDiscovery/structured_outputs.yaml#L667) allow `app_summary` to mirror `analysis_summary`. The [artifact writer](../../factory_app/workflows/ExistingAppDiscovery/tools/save_existing_app_artifacts.py#L175) and [overview](../../factory_app/workflows/ExistingAppDiscovery/tools/emit_app_intelligence_overview.py#L447) still consume it. Converge new artifacts on `analysis_summary` and decide how retained discovery artifacts are read before removing fallback paths. Do not delete `adoption_level`: it is still a [live transition input](../../factory_app/workflows/ExistingAppDiscovery/transition_graph.yaml#L36), regardless of local `legacy_level` naming. | Test discovery save, overview, AppGenerator handoff and resume using canonical output; verify representative retained artifacts if they are supported. Do not change the brownfield workflow sequence in this cleanup. |
| A4. Flat module-event envelope is a live ingress contract | The [normalizer](../../mozaiksai/core/runtime/composition/module_event_provenance.py#L178) and [router](../../mozaiksai/core/runtime/composition/module_event_router.py#L1310) distinguish flat payloads, and the [webhook test](../../tests/test_module_event_router.py#L594) exercises dispatch. Inventory callback and hosted producers. If retired, migrate at ingress to an explicit envelope with equivalent provenance; do not reinterpret existing flat input as an authoritative module envelope. | Verify delivery, routing, scope, authorization and replay/idempotency before retiring flat input; keep it until producers are accounted for. |
| A5. `friends` post visibility is declared, not implemented as shared access | The [social pack](../../factory_app/build_context/social/templates/modules/user_posts/module.yaml#L44) accepts `friends`; the [policy](../../factory_app/build_context/social/templates/modules/user_posts/backend/policy.py#L25) and [reference app](../../examples/canonical-apps/community/README.md#L21) keep nonpublic content author-only. Prefer removing the unsupported choice for new writes if current requirements do not call for it. Keep existing `friends` records nonpublic, or migrate them explicitly to private. A real friends audience would be a separate authorization change. | Keep list and direct reads author-only for stored nonpublic data; align input contract, generator template, and reference app. |
| A6. Image fallback conflates planned media and load failures | The [registered Image primitive](../../chat-ui/src/ui/primitives/Image.jsx#L9) shows “Image coming soon” for any load failure and for a missing asset ID. Keep the planned-media state but use neutral unavailable copy when the renderer cannot tell a delayed asset from a failure. Check whether promotion already rejects unresolved required assets before changing any validation. | Prove valid image, missing/broken image, and planned-media behavior; preserve accessibility and never depict failed media as loaded. |

## Implemented but unfinished

A1 and A5 above already qualify: the promotion gate has an evidence producer
that cannot complete, and the social pack accepts a visibility option it does
not grant. The following are additional handoffs or features with a working
first half. A deliberate rollout gate or honest missing-data state is not a
defect by itself.

| Finding | Implemented → missing | Next decision and proof |
| --- | --- | --- |
| U1. Studio artifact-review recovery | [Studio builds](../../mozaiksai/hosts/studio.py#L944) a live review package. [Retry and Reroute](../../mozaiksai/control_plane/review_package.py#L216) are unconditional disabled descriptors; the [package test](../../tests/test_refinement_review_package.py#L73) pins Reroute as disabled. Studio's [registered journey retry](../../mozaiksai/hosts/studio.py#L4573) is a different path. | If artifact retry is required, define which staged reviews can retry, then reuse the existing coordinator where it applies. Verify one retry starts one run in the same app/workspace and cannot replay obsolete approval. Defer Reroute until its distinct state transition is defined. Otherwise stop advertising the action descriptors once API consumers are accounted for. |
| U2. Architecture profile handoff | The [router](../../mozaiksai/control_plane/implementations/refinement_router.py#L1771) seeds `llm_profile: architecture` for conceptual replans and full rebuilds. The [launcher](../../mozaiksai/core/session/launcher.py#L472) processes route context; the [refinement guide](../architecture/workflows/refinement-engine.md#L1871) records that the runner does not consume the advisory profile automatically. The [router tests](../../tests/test_refinement_router.py#L1930) check the seed, not effective model selection. | Confirm which workflow/agents should receive the override and who owns its configuration before wiring it into the existing AG2 launch path. Test the effective agent model configuration without calling a provider; ordinary patches must retain their current model. Do not make arbitrary context fields model-policy authority. |
| U3. Quota display and workflow access are two distinct gaps | The [pricing component](../../chat-ui/src/ui/primitives/PricingCatalog.jsx#L52) renders usage limits and [the pricing contract](../architecture/mozaiksai/subscription-pricing-catalog.md#L26) explicitly calls them display-only. [Designer guidance](../../factory_app/workflows/SubscriptionContractDesigner/agents.yaml#L189) also prohibits selling workflow access through plan grants because launch does not enforce them. Neither gap means existing module entitlements or token wallet metering are absent. | Do not generate copy implying enforced request quotas. Track quota counting/enforcement separately from workflow launch entitlement under [#770](https://github.com/BlocUnited-LLC/mozaiks/issues/770); align with the subscription policy work in [#1299](https://github.com/BlocUnited-LLC/mozaiks/pull/1299). Require scoped denial and retry/concurrency coverage for whichever enforcement is approved. |
| U4. Semantic projection of non-module page APIs | A deployed page can use a valid host endpoint. The [offline projector](../../mozaiksai/core/semantics/offline_projection.py#L1255) emits a typed unsupported gap instead of inventing a module action. A [test uses the committed notifications page](../../tests/test_semantic_offline_projection.py#L1368) to prove the case. | Preserve the honest gap until a canonical typed representation exists for host-owned bindings. Test that the projection preserves the real binding, that unsupported bindings remain explicit, and that neither grants module-action authority. Not a page-serving bug. |
| U5. Outcome feedback denominators | The [feedback contract](../architecture/workflows/outcome-feedback.md#L123) distinguishes offers, render receipts, and user responses. It explicitly does not persist a complete eligible/offered/unanswered cohort. | Keep response-rate claims out of existing receipts. If a consuming app needs rates, instrument the complete cohort and verify missing-ack behavior there; do not expand generic OSS telemetry into a cross-app analytics service. This is a documented capability boundary, not missing build functionality. |

**A1 reproduction (offline):** Reused the [integration staging fixture](../../tests/test_refinement_validation_runner.py#L225) and the [runner-to-promotion test pattern](../../tests/test_refinement_validation_runner.py#L511). Applied a behavior-preserving edit to `services/integrations/analytics_provider_client.py` in a temporary staged workspace, approved it, then passed the real validation evidence to the promotion policy. Result: `review=promotion_ready`, `changed=updated`, `validator=warning`, `completed=[]`, `allowed=False`, `mode=blocked_requires_validation`, reason `Promotion is missing required validation evidence.` The [positive policy test](../../tests/test_refinement_promotion_policy.py#L345) passes with an injected completed check; that does not prove the real runner can produce it. The probe did not exercise Studio HTTP or a live connector.

**Baseline tests:** `python -m pytest -q --no-cov tests/test_refinement_validation_runner.py tests/test_refinement_promotion_policy.py tests/test_refinement_review_package.py tests/test_refinement_router.py tests/test_semantic_offline_projection.py` → 216 passed. These confirm current behavior, including deliberate limitations; they do not validate a fix.

## Keep, or verify the boundary before proposing removal

| Surface | Disposition |
| --- | --- |
| [Theme font presets](../../chat-ui/src/styles/themeProvider.js#L548) | The `LEGACY_FONT_PRESETS` name is not proof of a retired contract: the active schema-theme resolver uses the table. Verify live keys before proposing consolidation or a rename. Coordinate with [#1320](https://github.com/BlocUnited-LLC/mozaiks/pull/1320). |
| [CLI optional manifests](../../mozaiks_cli/commands/init.py#L1112), [Studio zero-action identity module](../../factory_app/app/modules/factory_control_plane/backend/handler.py#L1) | Empty declarations and discovery identities are intentional. Preserve them; consider clearer naming only if needed. |
| [AG2 adapter seam](../../mozaiksai/core/adapters/ag2_network_runner.py#L213) | Keep the localized adapter until the pinned AG2 version supports the same behavior. Do not replace it with another Mozaiks-owned orchestration layer. |
| [Wallet ledger identity](../../mozaiksai/core/tokens/wallet.py#L1584) and [schema migration collection operations](../../mozaiksai/core/runtime/persistence/migrations.py#L413) | Neither is dead. Retaining a ledger key preserves grant identity; a collection operation can be declarative even when MongoDB creates collections lazily. Require a migration and replay proof before changing either. |
| [Provider auth compatibility declaration](../../factory_app/build_context/mozaikspay/provider_api_contract.yaml#L26) | An external boundary, not an OSS-only shim. Verify the actual provider and supported clients before touching it. Keep hosted implementation out of OSS. |
| [Runtime no-op hooks](../../mozaiksai/core/runtime/composition/platform_hooks.py#L11), [Mongo event-bus fallback](../../mozaiksai/core/ports/event_bus.py#L126), [artifact signing policy](../../mozaiksai/core/runtime/persistence/artifact_signer.py#L79) | Optional/runtime-only modes are distinct from configured services failing to start. Verify delivery expectations and signing policy separately; neither is a mechanical cleanup. |
| [Retired path checks](../../mozaiksai/core/runtime/app/paths.py#L93), [AgentGenerator export gate](../../factory_app/workflows/AgentGenerator/tools/workflow_quality_gate.py#L304) | These reject obsolete contracts or placeholder outputs; they do not accept or emit them. Keep. Demo-only actions, test stubs and credentials, render skeletons, path template variables, and abstract method bodies also are not unfinished runtime behavior. |
| [Reserved profile forms](../../mozaiksai/core/runtime/app/module_loader.py#L949), [semantic compiler capability interlock](../../mozaiksai/core/semantics/capabilities.py#L10) | A profile `form` is rejected rather than accepted and ignored; compiler capability advertisement is deliberately gated on an ADR rollout. Neither belongs in a last-mile cleanup PR. |

## Implementation order

1. Start implementation with A1: the local probe proves the promotion block.
   Add a regression that uses real runner evidence before changing the check.
   Keep R1 and R2 separate as small removals.
2. For further completion work, determine whether U1 or U2 affects a current
   reference journey before wiring either. Tackle A2 and A3 in separate
   contract cleanup PRs with producers, consumers, fixtures, and docs aligned.
3. Scope A6 separately. Hold A4, A5, and U3 for authority and data-contract
   review. U4 follows the compiler contract; U5 is app-owned if needed. Do
   not bundle these decisions into a generic dead-code sweep.
4. To extend the audit, run static unused-code checks and trace dynamic YAML
   tool registrations, entry points, imports, and reflective dispatch before
   deleting unmarked code. For each new candidate record its producer, consumer,
   persisted shape (if any), and a regression test. Use the
   [contributor validation commands](../../CONTRIBUTING.md#running-tests-locally)
   and the relevant acceptance path before promoting implementation PRs.

**Impact of this PR:** Documentation only. The backlog spans the universal
substrate and framework capabilities; it adds no hosted product behavior.
No sequence, transition, handoff, entrypoint, control-plane route, runtime,
platform, or workspace contract changes now. Compatibility risk belongs to
the follow-up changes, especially ingress, retained artifacts, and durable data.

## Efficiency at scale without reducing agent customization

**Target, not a result:** Test whether a warm, narrowly scoped refinement or
restart can do up to 100× less repeated work than a full rerun. Report cold
builds, warm refinements, and restart recovery separately. For example, if
exactly one of 100 equally expensive independent units needs to run again,
that's 100× fewer unit executions, not 100× faster end to end. Validation,
scheduling, provider latency, and human review still take time.

**Keep the agent contract intact.** AG2 continues to execute agents and tools.
Mozaiks continues to own artifact contracts, validation, evidence, and staged
promotion. Preserve workflow-authored prompts, model choices, tools, middleware,
transitions, context projections, approvals, and custom code. Optimize
deterministic work around those decisions, not by replacing agents, silently
changing models, or dropping context the workflow declared as required.

| Order | Proposed work | What must stay true |
| --- | --- | --- |
| 0. Measure and fix the blocked path | Use the [journey driver's timing output](../../scripts/live_journey_driver.py#L1528) and [usage ledger](../../mozaiksai/core/usage/ledger.py#L92) to find where time and model calls actually go. Fix A1 before measuring gains on integration refinements. | A stalled, incomplete, or unvalidated run is not a successful fast run. Keep approval time visible but separate from machine time. |
| 1. Recompute only the changed work | Start with one deterministic validation or materialization step. Use existing [task input evidence](../../mozaiksai/core/workflow/task_batches.py#L708) and [content-addressed revision storage](../../mozaiksai/core/artifacts/revision_store.py#L220) as anchors, not as proof that incremental reuse already exists. Reuse an unchanged result only after proving that its declared inputs and version match. Invalidate affected downstream work transitively; if dependency evidence is incomplete, rerun. | Scope reuse to the authorized app/workspace and tenant. Include relevant input content, tool and contract versions, configuration, and dependency digests in reuse identity. Never cache credentials, execute a cached side effect, or reuse a prior approval. An undeclared read or effect makes a custom step ineligible for automatic reuse. |
| 2. Repair the failed units, not the bundle | Extend the existing [bounded task recovery](../../factory_app/workflows/AppGenerator/tools/repair_policy.py#L96) only where traces show full reruns. Preserve accepted work, correct the rejected prerequisite with targeted evidence, and only rerun dependent units whose inputs changed. | Preserve retry limits, validation, and idempotent commit semantics. Never classify unknown or interrupted side effects as safe to replay. Measure waste removed per **validated** build, including failed attempts. |
| 3. Parallelize only independent work | Tune the existing [AppGenerator task-batch bounds](../../factory_app/workflows/AppGenerator/extended_orchestration/task_batches.yaml#L26) against the measured critical path before increasing concurrency. Apply backpressure across concurrent runs as well as within a batch; test mixed workloads and avoid a new scheduler. | Preserve dependency order, allow only one committed result per unit, enforce provider budgets, and prevent noisy neighbors. More parallel work isn't a win if queue time, throttling, or duplicate work rises. |
| 4. Reduce repeated model input if it remains a bottleneck | Reuse stable declared prompt prefixes through provider support where available and verify usage with existing cached-token accounting. Project only inputs a stage declares, but keep all evidence needed for its decision and repair. | Custom instructions and model choices remain authoritative. Never replay a previous model answer as a new decision or share private context across tenants. Measure actual tokens and cost; a provider prefix hit is not proof of output reuse. |

**How to prove it:** Compare pinned baseline and candidate runs on the reference
ideas in [#1198](https://github.com/BlocUnited-LLC/mozaiks/issues/1198):
tool lending, volunteer shifts, and maintenance requests. Include cold
creation, a warm leaf edit, a shared-contract edit that must invalidate
dependents, interrupted resume, and a custom workflow with changed
prompts/tools. Use equivalent inputs, model settings, runtime resources, and
acceptance gates. Start with offline fixtures and replay; use live provider
runs only with an approved budget.

- Report per-scenario machine wall time (p50/p95 with sample size), queue time,
  validated builds per hour at fixed resources, calls/tokens/cost per validated
  build, repeated units, and first-pass and final validation rates. Label small
  samples rather than treating an unstable tail estimate as proof.
- Claim **100× less repeated work** only if the baseline executes at least 100
  times as many measured units as the candidate on the stated workload. Claim
  a latency, cost, or throughput multiplier only from that metric itself.
- Before enabling reuse or higher concurrency, require equivalent validated
  artifacts and observable behavior on deterministic fixtures, including
  invalidation after custom input changes, unchanged approval boundaries, no
  duplicated effects on restart, and no reuse across isolated workspaces.
  Roll out one stage at a time with a way to disable the optimization.

**First efficiency PR after A1:** Add a paired offline benchmark around one
measured AppGenerator task or validation stage, using the existing fingerprints
and usage evidence. Let the result pick the first optimization: repair if
retries dominate, incremental reuse if unchanged work dominates, or concurrency
if independent execution is sitting idle. Do not create a second orchestration
or caching subsystem on the strength of the 100× target alone.
