# Shared Workflow Infrastructure

This document defines when shared factory workflow infrastructure belongs under
`factory_app/workflows/_shared/` instead of a workflow-local `tools/` or `ui/`
directory, another workflow folder, or the runtime core.

## Core Rule

`factory_app/workflows/_shared/` is for factory-owned builder infrastructure
consumed by multiple factory workflows.

It is not part of generated workflow bundles.

Do not confuse these three cases:

- `factory_app/workflows/_shared/`:
  factory-owned shared implementation used by AppGenerator, AgentGenerator,
  DesignDocs, ValueEngine, ThemeCapture, or other builder workflows
- `factory_app/workflows/{WorkflowName}/tools/*.py`:
  workflow-local implementation owned by one workflow pack
- `factory_app/workflows/{WorkflowName}/ui/`:
  workflow-local UI registration and workflow-specific React surfaces
- `mozaiksai.core.*`:
  runtime/framework APIs required by runtime instances beyond the builder

## What Belongs In `_shared`

Put a module in `factory_app/workflows/_shared/` only when all of these are
true:

- it is consumed by two or more factory workflows
- it is builder infrastructure, not app-specific or product-specific behavior
- it should run as part of generation/build orchestration, validation, or
  bundle assembly
- it does not belong to every runtime instance as a general framework API

Typical `_shared` examples:

- deterministic quality gates reused by multiple generator workflows
- builder-only lifecycle helpers reused across multiple factory workflows
- static audit/validation helpers shared by AppGenerator and AgentGenerator
- reusable workflow React components shared by multiple factory workflows

Current canonical examples:

- `factory_app/workflows/_shared/generated_ui_contract.py`
- `factory_app/workflows/_shared/platform/build_lifecycle.py`
- `factory_app/workflows/_shared/ui/AgentAPIKeysBundleInput.js`

## Shared Workflow UI

Reusable workflow React components belong under
`factory_app/workflows/_shared/ui/` when they are consumed by multiple factory
workflows and are not app-specific or product-specific.

Shared workflow UI is implementation only. It is not auto-discovered or
registered directly by the workflow UI registry. Each consuming workflow must
import and re-export/register the shared component from its own
`factory_app/workflows/{WorkflowName}/ui/index.js`. That keeps the runtime
component namespace workflow-scoped, for example `AgentGenerator:ComponentName`
or `AppGenerator:ComponentName`.

Do not import React components from a sibling workflow folder. If two workflows
need the same component, move the reusable implementation to `_shared/ui/` and
keep only workflow-specific wrappers or registration barrels inside each
workflow's `ui/` directory.

## ValueEngine Concept Review

`ValueEngine/tools/manifest.py` owns the concept-specific review operation. Its
`save_value_manifest` tool is response-bearing (`UI_Tool`), auto-invoked after
structured output, and not separately exposed as an agent-callable tool. One
`ConceptBlueprint` component displays the draft and collects its review; it
does not emit a second display-only surface.

The required `ConceptBlueprint.validation_plan` carries `audience`,
`assumption`, `experiment`, `success_criteria` and `reconsideration_criteria`.
The basic workflow uses supplied evidence and labels assumptions. It has no
public search tools. ValueInterviewAgent consumes the existing buildable
menu and optional workspace catalog projections declared in build contexts.
Repeated injections replace the previous block for the same marker.

The interview distinguishes an interest from a product brief. When competing
goals would change the audience, task or success measure, the interview asks
one priority question through `needs_input` unless the owner has already
chosen or delegated that choice. A sufficient brief can advance without a
saved concept, including when the owner leaves implementation details open.

The proposed test calls for a strict improvement over the current approach
and separate outcomes for success and reconsideration. A satisfactory tie
favors reuse. If neither approach meets the minimum, revisit the task.
GapAnalysisAgent gives a visible recommendation even when the optional
market provider is absent. The shared
`ValueRecommendation` component uses the task, current alternative and next
test from the concept. It appears before approval in chat and above the
comparison on the app tab. Historical versions keep their evidence without
presenting it as current advice.

On an active concept, `ValueRecommendation` can flag an arithmetic ambiguity
in the two proposed criteria. If both use the same minimum count for the
same task, the existing approach might meet that minimum even with the
stated number of misses. The note shows a possible tie for matching count
phrases. It cannot verify arbitrary prose, change a recommendation, record
an assessment or block an owner's decision.

A resolved report may include `market_decision` with a plain baseline name and
one of `try_existing`, `compare` or `verify`. Only the selected report can
provide this hint. The UI never parses free text for decisions. The saved
owner assessment state takes precedence over the initial advice. A failed
task or missed target on the approved protocol prevents an unqualified
recommendation to proceed. No recommendation changes approval or routing.

Studio exposes `GET` and `POST` on
`/api/studio/apps/{dashboard_app_id}/documents/{artifact_version_id}/observations`.
`resolve_value_engine_concept` verifies the owned app, source session, run
binding, version, author and summary integrity. POST supplies `id`,
`observation`, `review_id`, `chat_id`, `target_app_id` and `build_registry_id`.
Only the active proposal or its approved snapshot accepts a result.
The optional `benchmark` on the owner’s `approve` action sets one task, test
fixture, metric and whole-number maximum. An owner-selected report can prefill
the editor but cannot enable it or bind a Factory journey. The review writes
the approved specification alongside the concept in the same pending-review
update. The reviewed summary carries it to evaluation. Reference text and
test fixtures stay outside the generation blueprint. A new draft starts
without an approved benchmark.

For an action count, the owner can choose an exact public record journey or
ask Factory to use the only matching create, search or field-edit check via
`@unique-create`, `@unique-search` or `@unique-edit`. These use the
`mozaiks.record-pair.v1` fixture. They measure one supported step with two
synthetic records. Missing or ambiguous coverage stays unverified.

The owner can attach a manual `measurement` to an observation of the approved
version. Send its `benchmark_protocol_id` as `protocol_id`, a whole-number
`value`, and a boolean `correct`. Studio verifies the protocol and computes
`benchmark_result` using the shared scorer. An incorrect task misses the
target even if its value beats the maximum. This owner-reported result
remains separate from Factory measurements, peer replies, and the owner’s
assessment of whether an advantage justifies switching.

`BuilderConceptObservations` stores the origin version and deduplicates
retries by review and observation ID. Reusing an ID with different content
or a different origin returns a conflict. This operation leaves the concept,
approval state and refinement routing unchanged.

Concept endpoint hints are advisory. For ordinary module-backed capabilities,
`ConceptBlueprint.api_endpoints` is empty; `core_features` and
`surface_candidate_hints` describe the intended behavior. Downstream declared
module/action contracts own executable bindings. Endpoint hints are reserved for
an explicit existing API or required custom integration boundary with a supplied
method/path contract. If that contract is missing, the concept records the open
requirement in `constraints` instead of inventing a route. These hints do not
register routes or change module authorization.

The operation persists a draft, then binds the structured response to a fresh
`review_id`. `BuilderArtifactStore.finish_concept_review` applies the decision
only to the current pending draft and its reviewer. A unique app index keeps one
current concept record per app. Duplicate pre-1.0 concept records must be
resolved before the index can be created; they are not silently chosen between.

The existing `ToolOutcomeSpec` writes `concept_review_outcome`, and the existing
AG2 transition graph consumes it:

- `approved`: complete ValueEngine so the normal build journey can advance.
- `changes_requested`: return to the user; the next message resumes
  GapAnalysisAgent with `concept_review_feedback`.
- `cancelled` or `blocked`: end unsuccessfully; do not advance downstream.

`tools.yaml` declares three proposals per run and permits another invocation only
after `changes_requested`. This workflow execution guard is independent of
subscription entitlements and hosted revision charging. Freeform chat prose and
model-generated text do not grant approval. An approved scope is populated only
after the structured decision and required persistence succeed.

This review contract does not resolve the separate factory registration/identity
boundary: session `app_id` must not be overwritten with a generated target app ID
to make registration work. A full hosted Genesis proof still requires aligned,
server-owned build registration, artifact addressing, and usage scope. Component
tests and isolated runtime smoke tests do not prove that hosted journey.

Run the focused backend checks with `pytest tests/test_value_engine_concept_review.py
tests/test_concept_review_real_mongo.py --no-cov`; the latter uses an isolated
database on `MONGO_URI`. Run the browser checks from `web_shell` with
`npm run test:concept-review` after installing Playwright Chromium.

## What Must Stay Workflow-Local

Keep code inside `factory_app/workflows/{WorkflowName}/tools/` when any of the
following is true:

- the helper is only used by one workflow
- the helper is part of that workflow's authored contract
- the workflow manifest references the file as a workflow-local tool path
- the helper expresses workflow-specific business behavior, prompt semantics,
  or output shaping

Generated workflow bundles must keep their own helpers workflow-local.
Generated output must not emit or depend on:

- `workflows/_shared`
- `app.workflows._shared`
- sibling workflow tool folders

If a workflow manifest needs a workflow-local file path but the implementation
is shared, use this pattern:

1. put the implementation in `factory_app/workflows/_shared/...`
2. keep a thin workflow-local wrapper in `tools/...`
3. let the workflow manifest continue to reference the workflow-local file

That keeps runtime file-path expectations stable while making shared ownership
explicit.

The same ownership rule applies to workflow UI: generated workflow bundles must
own their UI locally. `factory_app/workflows/_shared/ui/` is only for the
factory repo's first-party builder workflows.

## What Belongs In `mozaiksai.core`

Promote code into `mozaiksai.core.*` only when it is required outside the
builder and is part of the runtime/framework contract itself.

Examples:

- runtime orchestration primitives
- workflow pack parsing/loading
- multi-tenant filtering and persistence namespaces
- transport, eventing, or shared framework adapters

Do not move builder-only logic into runtime core just because more than one
factory workflow uses it.

## DesignDocs Boundary

DesignDocs is not the owner of shared builder infrastructure.

DesignDocs may describe:

- surface ownership
- UI intent
- realization boundaries
- persistent app/workflow contracts

But DesignDocs does not decide where shared Python builder helpers live.
That boundary is enforced directly in the builder implementation:

- tool imports
- hooks
- deterministic quality gates
- assembly/persistence tools

If shared code participates in generation or validation, wire it into the
factory workflow tools and hooks directly. Do not rely on DesignDocs prompt
prose to make it part of the build process.

## Practical Decision Order

When adding a helper, decide placement in this order:

1. Is it used by only one workflow? Put it in that workflow's `tools/`.
2. Is it used by multiple factory workflows but only during builder execution?
   Put it in `factory_app/workflows/_shared/`.
3. Is it required as a general runtime/framework API beyond the builder?
   Put it in `mozaiksai.core.*`.

## Cross References

- [app-builder-architecture.md](app-builder-architecture.md)
- [builder-execution-model.md](builder-execution-model.md)
- [workflow-architecture.md](../workflows/workflow-architecture.md)
- [workflow-authoring-contracts.md](../workflows/workflow-authoring-contracts.md)

