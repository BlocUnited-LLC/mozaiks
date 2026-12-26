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
| A1. Refinement integration validation cannot pass deterministically | The [refinement runner](../../mozaiksai/control_plane/validation_runner.py#L600) skips an empty surface and returns a warning for every nonempty one. [Promotion policy](../../mozaiksai/control_plane/promotion_policy.py#L151) can require that evidence; [the runner test](../../tests/test_refinement_validation_runner.py#L415) confirms the warning does not count as completed. This is separate from the [AppGenerator connector checkpoint](../../factory_app/workflows/AppGenerator/tools/integration_readiness.py#L57). Reproduce a refinement touching an integration, then distinguish static contract checks from explicit manual review for facts that cannot be established offline. Reuse existing deterministic checks rather than adding a second readiness system. Never mark a warning as completion. | Exercise no integration, valid and invalid declarations, and manual review; verify the corresponding promotion decisions with `test_refinement_validation_runner.py` and `test_refinement_promotion_policy.py`. No paid provider calls. |
| A2. Refinement routing accepts retired field names at multiple boundaries | The [manifest models](../../mozaiksai/control_plane/schema.py#L103), [override loader](../../mozaiksai/control_plane/loader.py#L264), and [request model](../../mozaiksai/control_plane/implementations/refinement_router.py#L295) accept `artifact_kind` / `default_artifact_kind` and related request aliases in place of `build_family`, `default_build_family`, `build_key`, and `build_record_id`. This is live, including in [loader tests](../../tests/test_control_plane_loader.py#L298). Inventory authored harness packs, API callers, and resumable records before converting internal producers and deleting duplicate readers. These request aliases are not a reason to rename fields on distinct artifact-reference models. | Canonical inputs route as before, including checkpoint re-entry; obsolete inputs fail clearly, or a documented migration covers evidenced durable/external consumers. Run loader and router tests. |
| A3. Brownfield summary has two names and several readers | The [ExistingAppDiscovery prompt](../../factory_app/workflows/ExistingAppDiscovery/agents.yaml#L604) and [output model](../../factory_app/workflows/ExistingAppDiscovery/structured_outputs.yaml#L667) allow `app_summary` to mirror `analysis_summary`. The [artifact writer](../../factory_app/workflows/ExistingAppDiscovery/tools/save_existing_app_artifacts.py#L175) and [overview](../../factory_app/workflows/ExistingAppDiscovery/tools/emit_app_intelligence_overview.py#L447) still consume it. Converge new artifacts on `analysis_summary` and decide how retained discovery artifacts are read before removing fallback paths. Do not delete `adoption_level`: it is still a [live transition input](../../factory_app/workflows/ExistingAppDiscovery/transition_graph.yaml#L36), regardless of local `legacy_level` naming. | Test discovery save, overview, AppGenerator handoff and resume using canonical output; verify representative retained artifacts if they are supported. Do not change the brownfield workflow sequence in this cleanup. |
| A4. Flat module-event envelope is a live ingress contract | The [normalizer](../../mozaiksai/core/runtime/composition/module_event_provenance.py#L178) and [router](../../mozaiksai/core/runtime/composition/module_event_router.py#L1310) distinguish flat payloads, and the [webhook test](../../tests/test_module_event_router.py#L594) exercises dispatch. Inventory callback and hosted producers. If retired, migrate at ingress to an explicit envelope with equivalent provenance; do not reinterpret existing flat input as an authoritative module envelope. | Verify delivery, routing, scope, authorization and replay/idempotency before retiring flat input; keep it until producers are accounted for. |
| A5. `friends` post visibility is declared, not implemented as shared access | The [social pack](../../factory_app/build_context/social/templates/modules/user_posts/module.yaml#L44) accepts `friends`; the [policy](../../factory_app/build_context/social/templates/modules/user_posts/backend/policy.py#L25) and [reference app](../../examples/canonical-apps/community/README.md#L21) keep nonpublic content author-only. Prefer removing the unsupported choice for new writes if current requirements do not call for it. Keep existing `friends` records nonpublic, or migrate them explicitly to private. A real friends audience would be a separate authorization change. | Keep list and direct reads author-only for stored nonpublic data; align input contract, generator template, and reference app. |
| A6. Image fallback conflates planned media and load failures | The [registered Image primitive](../../chat-ui/src/ui/primitives/Image.jsx#L9) shows “Image coming soon” for any load failure and for a missing asset ID. Keep the planned-media state but use neutral unavailable copy when the renderer cannot tell a delayed asset from a failure. Check whether promotion already rejects unresolved required assets before changing any validation. | Prove valid image, missing/broken image, and planned-media behavior; preserve accessibility and never depict failed media as loaded. |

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

## Implementation order

1. Start with R1 and R2. Each is reviewable without a persistence or API migration.
2. Reproduce A1 end to end and prioritize it if it blocks a refinement or causes
   misleading promotion evidence. Then tackle A2 and A3 in separate PRs, each
   with canonical producers, consumers, fixtures, and docs updated together.
3. Scope A6 separately. Hold A4 and A5 for boundary review and evidence from
   affected consumers or stored data. Do not bundle auth, delivery, billing, or
   persistence decisions into a generic dead-code sweep.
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
