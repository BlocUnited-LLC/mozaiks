---
title: Workflow Routing Transitions
status: Authoritative - Pre-Production
created: 2026-04-13
updated: 2026-07-31
depends_on: ../frontend/ui-system/generated-frontend-surface-contract.md, session-router.md
---

# Workflow Routing Transitions

The global workflow routing layer lives in
`factory_app/workflows/extended_orchestration/extension_registry.json`.
App/workspace roots may overlay it with their own
`workflows/extended_orchestration/extension_registry.json`.

It is not agent routing, not app navigation, and not workflow-local task batching.

## Overlay Contract

App/product workspaces that need hosted or operator-specific workflow entries
without copying the shared factory registry declare:

```json
{
  "extends": "mozaiks.default_workflow_registry"
}
```

The OSS loader then builds one effective registry:

- `workflows[]`, `entrypoints[]`, `workflow_sequences[]`, and `transitions[]`
  merge by `id`.
- `{ "id": "...", "remove": true }` removes an inherited item.
- `artifact_dependency_graph` merges by family key.
- App-local workflow folders override matching inherited workflow folders.
- Referenced inherited factory workflows resolve from packaged
  `factory_app/workflows/`.

Do not copy default factory workflow registry entries into an app repo just to
make hosted routes work.

## Authenticated Launches

Shell entrypoints, in-chat transitions, and refinement requests use the shared
API adapter's `authFetch` with the current ChatUI auth adapter. Supplying
`app_id` and `user_id` in a launch payload does not authenticate the request;
the runtime validates the bearer token and checks that the requested scope
matches the authenticated principal. Local no-auth operation remains governed
by runtime configuration, not by a browser-side bypass.

### Starting a Factory app from Studio

The Factory app-type selector registers a draft through `POST /api/studio/apps`
before resolving the chosen journey. Its third `onResolve` argument carries
`{build_registry_id}` as launch metadata. The shell retains that selector across
chained transitions and retries and sends it at the top level of
`POST /api/transitions/resolve`, outside workflow context.

The existing `chat_session_fields` hook has a read-only `route` phase to resolve
the owned target before selecting a target-scoped router. It does not allocate a
build or an active chat. The `prepare` phase establishes the build binding when
the actual workflow and chat are known. Missing or foreign targets fail closed.
Retrying a failed transition keeps the draft and user choices; it does not
register another app or relax target ownership.

### Failed Workflow Retry

Studio's existing `POST /api/workflows/trigger` accepts `retry_failed: true`
with `trigger_source: "manual"`, the execution `app_id`, `workflow_id`, and
`source_chat_id`. The source must be that principal's failed session (status
`2`) for the same host and workflow, with a current registered build binding.
The optional `build_registry_id` is a selector, not target authority. Retry
rejects context, trigger payload, journey, action, and artifact-key overrides.
Ordinary source-chat launches without this flag retain their existing behavior.

Reopening a failed chat uses the existing authenticated chat metadata route.
Its optional `failure_message` is the nonblank string named by the loaded
workflow's validated `failure_message_key`, read from the same scoped session
snapshot as status `2`. Missing workflow configuration, absent text, and other
statuses return no failure detail. No context object or guessed feedback field
is exposed. Studio shows this text in a collapsed details card only when the
current transcript has no visible `workflow_failure` message; changing the
session or receiving nonfailed metadata clears the fallback. This projection
does not write session state or insert synthetic messages into model history.

A genesis retry starts with fresh execution state and preserves the saved
`coding_participation` choice (`autonomous` or `guided`) and `builder_options`
(a JSON object) from the owner's failed chat through the existing launch-context
authority check. The retry request cannot replace those choices. Missing choices
retain the workflow default and invalid stored values fail before launch.
The operator's monetization setting is resolved afresh. Other failed-run state
is not copied. Approved concept, design, theme and subscription inputs continue to
resolve through the workflow's existing artifact references.

For a failed genesis SubscriptionContractDesigner run, Studio also restores
`design_docs_artifact_version_id`. A saved design ID and parent chat must
agree with the completed DesignDocs session for the same host, owner and
build. If an older retry lost both, exactly one such session must exist.
Studio verifies that the session produced the current design before the
failed chat started and checks the stored projections against its reviewed
summary. Only the ID enters the retry. The designer loads and validates the
record again when building the feature inventory and saving a proposal.
Missing, ambiguous or conflicting evidence blocks the retry before launch.
A failed proposal, owner edit state and repair attempts never cross chats.

ThemeCapture's existing `before_chat` preloader also restores a missing concept
for a bound greenfield genesis run. It reads only the newest CURRENT concept
build record and requires an approved summary equal to the completed ValueEngine
source session's manifest. The source must match the execution app, owner, and
entire current build binding. A pending, cancelled, or mismatched current record
cannot fall back to an older approval. Only concept inputs are projected; failed
outputs and attempt counters are never copied. Existing concept inputs,
brownfield inputs, and refinement theme inputs remain unchanged. This restores
retry context; it does not correct or relax structured-output validation.

A refinement retry uses the saved typed change
request, selected baseline record, and journey through
`TriggerRoutingContribution`; it does not reclassify the request or allocate a
new build. Missing, foreign, retired, or inconsistent baseline records fail
closed. Rebuild/full-restart intent is unsupported by this retry path and is
rejected rather than converted to a partial revision. The trusted contribution's
`require_exact_route` constraint runs after dependency checks but before router
state persistence or chat creation. Unmet dependencies or workflow/journey
drift reject the retry; dependency checks are not bypassed.

For a later stage of a refinement, Studio verifies the failed chat against
the registered build, saved change, and steps in the declared journey. A
successful automatic handoff records its source in `journey_parent_chat_id`
when it creates the child chat. The session store keeps that field outside
workflow context. For older chats, Studio needs an unambiguous history of
completed prerequisite stages and their saved outputs for the same owner and
build. The replacement starts at the verified stage. Any workflow plan that
authorizes a private-record write goes through review again in the new chat.

Repeating the same downstream retry addresses the same replacement chat. Studio
uses its execution lease and the registry's active-chat claim to finish a launch
interrupted after the claim, session insert, or router bind. Once publication
finishes, repeating the request returns the existing chat without resetting its
review. A later failure in that replacement can be retried from its own chat ID.

When AgentGenerator hands a reviewed workflow to AppGenerator, the workflow
record and the original app record serve different purposes. The failed app
stage must identify both. Studio verifies the workflow archive digest, its
generating session, its approved result plan, and the design and subscription
records that produced it. The original app stays bound to the change request.
A reviewed selection of zero workflows produces an empty integration catalog.
Studio verifies the same owner decision, selection hash and input records, then
checks that AgentGenerator recorded the empty outcome without an archive or registry.
A retry can fail before it persists the verified app and workflow references.
Studio follows up to 16 consecutive failed retries to the attempt that saved
both references. Each step must match the generated retry ID, owner, build,
journey and workflow predecessor. Each failure must precede the next launch.
A conflicting stored reference anywhere on that path prevents admission.
A workflow export citing a different version of those inputs cannot start an
app-stage retry.

AppGenerator's first `before_chat` hook verifies the committed baseline archive
and hydrates `generated_files`; it does not read a mutable workspace fallback.
Lifecycle hook errors are logged, and assembly repeats the verification and
rejects missing, changed, retired, or unsupported content. Archive integrity
is verified by that loader, not by the trigger's record-scope checks.

An AppGenerator stage retry can reuse a technical plan that Factory admitted
earlier in the same retry chain. Studio identifies the source from the failed
sessions it created for the same owner, app, build, change and journey. Factory
reloads the accepted app and reviewed workflow inputs, reviews the original
planner response again, and compares the resulting plan and task assignments
with the recorded admission. The reviewed workflow artifact remains the source
of permission for its private result action. Ordinary retries without a
qualifying technical plan use the workflow's declared planning entry.

A subsequent owner retry returns to ordinary planning if the previous retry
received a saved plan but failed before the batch runner recorded its admission.
When a reused plan reached the runner, its recorded plan and dispatch digests
must match the original planner session throughout the verified retry chain.

A verified plan starts the declared task batch in the replacement chat. Each
worker runs fresh under the existing dependency and file-ownership rules.
Assembly, validation and owner acceptance still apply to the resulting draft.
Prior worker outputs, execution counters and acceptance receipts stay in the
run that produced them. An idle chat in the same build preserves the current
binding.

## Contract

`extension_registry.json` has three concerns:

| Concern | Field | Owner | Purpose |
| --- | --- | --- | --- |
| Workflow registry | `workflows[]` | platform/workflow author | Known workflows and hard dependencies |
| Workflow sequencing | `workflow_sequences[]` | runtime | Auto-advance and transition checkpoints after workflow completion |
| Transition routing | `transitions[]` | platform shell author | User choices, context seeds, silent redirects, confirmations |

### Workflow Launch Taxonomy

`workflows[]` also declares how each workflow participates in the user-facing
conversation. This is first-party Mozaiks workflow metadata, not
workflow-specific product logic.

| Field | Purpose |
| --- | --- |
| `startup_mode` | Workflow start category read from the workflow's `orchestrator.yaml`; all existing orchestrator.yaml files are supported |
| `interaction_mode` | Whether the workflow is `user_guided`, `agent_directed`, or `backend_only` |
| `launch_behavior` | Whether an empty workflow chat should `auto_start`, `wait_for_user`, or never start in chat |
| `handoff_style` | Whether the workflow should feel like `continuous_chat`, a `separate_chat`, or `background` work |

`startup_mode` does not by itself decide whether the UI waits on a blank chat.
For user-reachable workflows, the registry should normally use
`launch_behavior: "auto_start"` so transition handoffs feel like the same
conversation. `UserDriven` means the user participates in the workflow; it does
not mean the user must type the first message after every transition.

For example, the brownfield intake path can route to the path selector first.
Both the Add AI Workflows and Build App Features choices seed deterministic
context such as `brownfield_build_path` and then continue into
`ExistingAppDiscovery`, which uses that selected scope while it reads the app.
The downstream build sequence can use the same context later when it hands off
into the enhancement or generation phase.

Use this taxonomy instead of hardcoding workflow names in runtime code:

- User-facing sequence workflows usually use
  `interaction_mode: "user_guided"` or `"agent_directed"`,
  `launch_behavior: "auto_start"`, and
  `handoff_style: "continuous_chat"`.
- Standalone manual workflow starts may use
  `launch_behavior: "wait_for_user"` and `handoff_style: "separate_chat"` when
  a blank chat is intentional.
- Domain-event workflows use `startup_mode: "BackendOnly"`,
  `interaction_mode: "backend_only"`, `launch_behavior: "none"`, and
  `handoff_style: "background"`.

Workflow sequencing uses `workflow_sequences[]`.
Treat this data as workflow sequence metadata, not shell navigation or workflow-local task batching.
If a sequence includes an entry transition as its first step, `entrypoints[]`
points to that transition for actual route entry.

Workflow-local task batching lives in:

```text
<workflow>/extended_orchestration/task_batches.yaml
```

Do not put task batch graphs in the global registry.

## Hard Rules

- For shared build transition visuals, place transition components in `factory_app/workflows/extended_orchestration/ui/` and export them from `ui/index.js`.
- Keep transition UI files focused on transition screens only; keep shared runtime helpers in `chat-ui/src/platform`.
- Do not put top-level `component`, `config`, title, background, option label, or option description fields in product transition declarations.
- Do not put `entry_transition` on workflow sequence declarations.
- Do not put product-specific presets such as dogfood shortcuts in the global transition schema.
- Transition `context_variables` may seed deterministic context only when the target workflow declares those keys in `context_variables.yaml`.
- Use `entrypoints[]` entries with `transition: <id>` to enter a transition screen.
- Transition entry routes should use `meta.shellMode: "focused"` and transition
  UI should use `ui.shell_mode: "focused"` unless the transition intentionally
  needs normal product chrome.

## Transitions

Transitions are router decisions. They may render UI, but the declaration stays
semantic and workflow-agnostic.

```json
{
  "id": "app_type_selector",
  "transition_type": "user_choice_context",
  "ui": {
    "component": "AppTypeSelector",
    "mode": "screen",
    "shell_mode": "focused"
  },
  "options": [
    {
      "id": "greenfield_app",
      "route_to": "ValueEngine",
      "context_variables": { "app_type": "greenfield_app" }
    },
    {
      "id": "brownfield_app",
      "route_to": "ExistingAppDiscovery",
      "context_variables": { "app_type": "brownfield_app" }
    }
  ]
}
```

Supported target types:

- `route_to` can point to another transition id.
- `route_to` can point to a workflow id.
- The loader stamps `route_type` internally after validation.
- Transition UI emits `option_id`; it does not emit `route_to`.
- All user choice transitions declare `route_to` on each option.
- Use `user_choice_context` when the main point is deterministic context seeding, even if multiple options still route to the same next step.
- Use `user_choice_route` when the main point is branch routing across different targets.
- `options[].context_variables` is merged into the accumulated transition context before target workflow creation.
- The workflow start path filters context against the target workflow's `context_variables.yaml` definitions.
- Keep transition declarations semantic. Put branded copy/images/layout in the
  React component file referenced by `ui.component`, not in transition option routing
  fields.

The shell renders transition UI through `TransitionScreen`. `ui.component` is a
registry key, not a file path. Built-in screens such as `LauncherScreen` and
`ConfirmScreen` are available for generic cases. For product-specific visuals,
create a workflow-local transition component and export it via:

```text
factory_app/workflows/extended_orchestration/ui/index.js
```

The registry owns routing and context semantics (`transition_type`, single-route
`route_to`, `options[].route_to`, and `options[].context_variables`).

### `chat_session` Transition Type

`chat_session` launches a workflow in the current chat surface without mounting
a blocking overlay. It is the correct type for any post-generation review or
revision interaction where the user must be able to type freely in the chat.

**Declaration:**

```json
{
  "id": "app_review",
  "transition_type": "chat_session",
  "route_to": "AppReview"
}
```

**Rules:**

- `route_to` is required and must point to a registered workflow id.
- `chat_session` transitions must NOT declare a `ui` block — they never render
  an overlay component.
- `confirm_route`, `cancel_route`, `options`, `context_key`, and `routes` are
  not valid on `chat_session` transitions.

**Runtime behavior:**

1. The sequence auto-advances to the `chat_session` transition after the
   preceding workflow completes.
2. `TransitionScreen` receives the transition, detects `chat_session`, and
   immediately calls `onResolve(null)` without mounting any UI.
3. The shell calls `/api/transitions/resolve` and receives
   `resolution_type: "chat_session"` with `chat_id`, `workflow_id`, and the
   filtered `context_variables` from the active journey.
4. The shell switches the active chat session in-place to the launched
   workflow — no navigation away, no overlay, no blocked input.
5. For a `chat_session` step, JourneyOrchestrator projects the completed source
   session's context into `chat.transition_requested.context_variables` using
   the declared `route_to` workflow. Only same-name target `source.type: state`
   inputs writable by `transition_router` are carried. Server-owned identity,
   undeclared fields, and the target's computed progress state are excluded.
   This is the same launch-input projection used for direct workflow steps;
   there is no all-context copy or inferred field mapping.
6. The shell submits that projection with `source_chat_id`. The server resolves
   the owned build binding again and validates the target launch context.
   SecurityReadiness populates `artifact_version_id` from its verified current
   artifact even when the optional launch selector was omitted, so AppReview
   receives the assessment and its artifact identity together. The advisory
   summary does not authorize promotion or replace server artifact validation.

AppGenerator declares and publishes `bundle_path` and `lifecycle_state` after
registering the staged app directory on the current build run. The path is the
existing `generated/apps/{app_id}/{build_id}/app` location, not a new path
inferred by the browser or SecurityReadiness. SecurityReadiness declares these
same-name review inputs together with `app_validation_status`,
`app_validation_strategy_used`, `app_validation_preview_url`,
`integration_tests_passed`, and `app_bundle_acceptance_status`. These inputs are
router-writable, not caller-writable. AppReview also explicitly permits the
router to seed its closed validation fields. Evidence is carried unchanged;
missing evidence remains missing and blocks the existing review checks rather
than becoming a successful or skipped check. The review UI labels absent
results **Missing** and reserves **Skipped** for an explicit skipped result.

A successful SecurityReadiness assessment with zero findings sets
`security_readiness_recorded=true` without dispatching finding-row writes.
`persisted=false` in that case is expected, not a permission or availability
failure. Only an actual unsuccessful recording with `persistence_error`
supports that failure message.

**When to use:**

Use `chat_session` when the interaction after transition must happen
conversationally — the user can type revision requests, the agent can respond,
and the flow can conclude through agent-authored completion signals rather than
a button-driven confirm/cancel overlay.

The canonical example is `app_review`, which launches the `AppReview` workflow
so the ReviewAgent can present a build summary artifact in chat and the user
can type revision requests or click Promote without a blocking screen.
Revision events emitted from this chat session must carry the reviewed
`artifact_key`, `artifact_version_id`, `source_surface=app_review`,
`lifecycle_state`, and staged `bundle_path` so the Refinement Engine
routes against the reviewed bundle rather than an ambient app workspace.
If the trigger response is `harness_decision`, the chat shell must feed it into
the shared pending harness decision UI before launching any downstream workflow.

The App Workbench opens on the draft preview and change request. Code, raw
diffs, validation commands, and export tools remain available through explicit
controls. Refinement acceptance and activation remain separate, server-authorized
actions. A genesis artifact can already be the current version; the user still
reviews it and explicitly activates it. Delivery confirmation remains visible
when the workflow requires it.
When a registry run is in `review` and names a saved artifact, the app's primary
Studio action opens its existing Build Review page, even if the earlier build
conversation is still recorded. Opening that page loads the saved version; it
does not start a workflow or allocate a preview. Drafts without a saved artifact
retain their existing build conversation or Building destination.
Build and integration warning details start collapsed, with their count visible;
failed and skipped checks remain visible. Expanding integration warnings reveals
the full list without changing the validation result or promotion gate.
Review notes, including text-diff omissions, remain available separately from
the always-visible validation blocker.
A failed preview attempt stops status observation and keeps its original error
until an explicit retry, stop, or version change. Preview errors are shown as
collapsed plain-text details. The chat typing indicator follows current loading
state: historical tool output cannot restart it after an interactive request or
terminal event has stopped activity.
Scoped refinement preserves the exported bundle's root `.env.example`,
`.env.staging.example`, and `.env.production.example` templates. Actual environment
files and nested credential paths remain blocked; the existing deployment
acceptance checks still reject real secret values in those templates.

## Dependencies

Dependencies are hard prerequisites and belong on workflow entries:

```json
{
  "id": "AppGenerator",
  "dependencies": ["DesignDocs", "AgentGenerator"]
}
```

SessionRouter enforces these before workflow start. Dependencies are not cards,
tabs, or transition options by default.

## Workflow Sequences

`workflow_sequences[]` is the preferred field for ordered workflow auto-advance:

```json
{
  "id": "build",
  "description": "Full build pipeline.",
  "affected_declarative_families": ["concept", "brand", "design_docs", "workflow_bundle", "app_bundle"],
  "steps": [
    { "transition": "app_type_selector" },
    { "workflows": ["ValueEngine"] },
    { "transition": "coding_journey_selector" },
    { "workflows": ["DesignDocs"] },
    { "workflows": ["AgentGenerator"] },
    { "workflows": ["AppGenerator"] }
  ]
}
```

Rules:

- Use sequences only when completion of one phase should automatically start the next phase.
- Use one workflow per step for serial execution.
- Use multiple workflows in one step only when they should run as a parallel phase, with at most eight workflows per phase. Individual initial launch into a parallel phase is rejected before build allocation; enter through a preceding serial workflow and journey advancement.
- Use `{ "transition": "<id>" }` when a completed workflow should pause on a surfaced checkpoint before the next workflow starts.
- Use `entrypoints[].sequence` to declare the default journey entered by a route.
- Use `transitions[].options[].sequence` when a user choice must switch from the route's default journey into a different authored sequence.
- Use `affected_declarative_families` on sequences when the builder control
  plane needs to derive artifact invalidation impact from the selected route.
- Do not place a workflow in the same or earlier step as one of its required dependencies.
- If `B` depends on `A`, author the sequence as `A` in an earlier step and `B` in a later step.
- Do not list the same workflow more than once in a sequence.
- Entry UI belongs to `extension_registry.json -> entrypoints[]` via `transition`. The sequence may include the same transition as its first step so the journey contract remains fully ordered.

Workflows declare cross-workflow values with `workflows[].inputs`, independently
of phase topology and artifact staleness. Each binding has `name`, a required
earlier-phase producer `workflow`, and `source: {kind: context, context_key: result}`
or `source: {kind: artifact, context_key: record_id, artifact_family: research,
artifact_key: summary}`. Artifact sources resolve an exact persisted JSON summary
BuildRecord ID and verify its manifest and producer provenance. Context sources
must be explicitly persisted informational state/computed outputs. Runtime,
configuration, secret, authorization, routing and quality state cannot be inputs.
Bindings are bounded to sixteen per consumer, 64 KiB per value and 256 KiB total.

The consumer declares `workflow_inputs` as a persisted object state variable,
`authority_class: closed_writer_routing_state`, `writer_ids: [transition_router]`,
and `model_visible: false`. Informational consumer variables use
`source: {type: data_reference, required: true, snapshot: {context_key: workflow_inputs,
path: inputs.<binding_name>.value}}` with an explicit supported value type and
agent exposure. Required snapshots fail before database fallback if the admitted
root is absent. The router resolves all named completed producers in the same
owner/app/target/build/journey instance, regardless of completion order. Missing,
duplicate, conflicting, foreign or mistyped inputs fail before phase advancement.
Persisted snapshots validate their value checksums and consumer session identity
on replay.

Private snapshots and router-only context stay on the server during surfaced
handoffs. Transition events expose only caller-writable context. The transition
launcher projects approved state from the exact owned source chat and recomputes
the declared input snapshot; workflow-target resolution remains read-only until
the final launch. Browser context is always checked as caller input, regardless
of its trigger label, while registry and router contributions use their declared
router authority.

The existing SessionStateStore atomically compares the active instance, phase,
revision and cursor timestamp before advancing. A racing completion or replay
cannot rewind the cursor or spawn the next phase. The existing JourneyOrchestrator
still dispatches the bounded phase using native AG2 workflow execution. This is
not a crash-safe dispatch outbox or durable recovery scheduler; a process failure
after the phase claim can still require an explicit operator retry. Factory's
serial DesignDocs build sequence remains unchanged.

### Brownfield Context Refresh

`brownfield_discovery_refresh` is the canonical sequence for resolving a
Refinement Engine `ContextRefreshPlan` after stale brownfield context blocks a risky
refinement. It reruns `ExistingAppDiscovery` only.

`ContextRefreshPlan` creation is planning-only. It does not start this sequence
from stale-context policy evaluation, dry-run, or refinement routing. The
sequence starts only when an operator or caller explicitly invokes
`launch_context_refresh_plan`, which resolves the registered sequence and starts
`ExistingAppDiscovery` through the normal workflow launch path.

This sequence is non-mutating by shape:

- it contains no `AppGenerator` or `AgentGenerator` step
- it creates no staged patch and no generated overlay
- it does not promote or mutate source repositories
- it refreshes app-context artifact families and registers a new
  `AppContextVersion` through `ExistingAppDiscovery` persistence
- when source files are available, it persists `source_context_bundle` before
  `app_context_graph` so refinement tools can search and read exact code

It does not run `AppGenerator`, `AgentGenerator`, or `DesignDocs`.

After workflow completion, the Refinement Engine can call `complete_context_refresh`
to compare the previous context version with the new current
`AppContextVersion` and produce a `ContextRefreshResult`. That result records
whether stale context was actually resolved. It does not relaunch workflows,
mutate source repositories, or retry the blocked refinement automatically.

Brownfield generation/build sequences remain separate:

| Sequence | Purpose |
| --- | --- |
| `brownfield_app_adoption` | Capture the app path choice first, then ask which repo to analyze, then run App Intelligence indexing and discovery chat with that scope already selected. |
| `brownfield_overlay_generation` | User-facing Add AI Workflows path. Starts at `ValueEngine`, then generates approved app-aware AI workflows, chat surfaces, and required safe adapters while the existing app remains source of truth. |
| `brownfield_module_generation` | User-facing Build App Features path. Starts at `ValueEngine`, then generates Mozaiks-owned modules, workflows, pages, data contracts, and extended functionality only for explicitly approved expansion scope. |

The `brownfield_path_selector` screen is the first brownfield decision after
the app-type selector. It should frame Add AI Workflows as the normal first
move for most existing apps. Build App Features is for intentional module and
product expansion, not an automatic full-repository rewrite. Both choices route
into `brownfield_repo_input`, which asks which repo to analyze before
`ExistingAppDiscovery` starts. The selected internal value (`light_integration`
or `full_migration`) becomes downstream scope context.

### Concept intake readiness

`ValueOpeningAgent` asks what to build on an empty launch before any model
turn. A nonblank `saved_idea` from the authorized app launch supplies the
owner's starting point, so the interview can ask only for missing details.
Peer feedback alone cannot start research. A saved brief still goes through
the same interview, market comparison and owner review as a typed brief.

ValueEngine intake returns a strict `ValueInterviewResult` with `agent_message`
and `outcome: needs_input | ready`. Its workflow-local `record_value_interview`
auto tool validates the output before the existing outcome wrapper records
`interview_outcome` and the bounded `interview_attempts` counter. Both have only
deterministic tool writer authority. `ready` routes to research; `needs_input`
returns to the user; invalid output or exhausted attempts fails the workflow.
Conversation text never changes readiness. A sufficient user brief advances
without another confirmation or implementation vocabulary in the chat.

The owner's latest intent sets the comparison question. A single-task pilot
can be a new product, an improvement to today's workflow, or a particular
addition to an existing product. Only the last asks whether the addition
itself is worth adopting. The interview acknowledges the scope, the market
card shows it, and the validation plan uses that same decision unless the
owner corrects it. This guidance grants no access to an existing app.

The Value Engine build context asks the market comparison to preserve the
owner's action, the thing it affects and the condition that makes the result
usable. For example, finding free time on two calendars may still leave too
little time to travel. The validation plan should compare the same task on
both approaches, including a case just outside that condition. Correctness
comes before counting saved clicks. These are instructions for drafting a
test. Only the owner can report what happened or approve the concept.

After a valid research turn, the workflow checks any attribution to saved
app context. If that context is absent or unavailable, the comparison keeps
the alternative as an unverified hypothesis. When the host offers a report,
the owner sees the correction inline before choosing. The same
rule applies to a new concept draft. This requires no additional turn and
does not repair malformed input or select a report for the owner.

Readiness starts concept research only. The separate structured concept review
still requires owner approval before downstream generation. No sequence,
entrypoint, or app authorization boundary changes with this intake contract.

The owner can still see the selected market report on the concept. Factory
stores the report alongside the blueprint and leaves external report text
out of theme, design and subsequent revision prompts.

Concept review `request_changes` requires nonblank feedback. The review tool
persists it as `concept_review_feedback` and returns `changes_requested`, which
routes directly back to `GapAnalysisAgent` without another chat message. The
revised concept is a new draft with a fresh review ID and no approved scope until
the owner approves that draft. Cancellation, stale or invalid responses, and the
existing three-attempt review limit still fail closed.

After a draft-bound approval and its reviewed summary are persisted, ValueEngine
updates the existing Studio app registry name through its service. The write is
conditional on the review owner, execution host, target app, registry ID and
current build ID. It changes only name metadata and timestamps, preserving app
identity, lifecycle, build history and bindings. Manual/imported names retain
precedence; stale or foreign bindings cannot rename a record or advance this
approval tool. Cancel, changes requested and failed review persistence do not
write a name. Registry list projections retain nullable names and name metadata
so unnamed builds display a readable draft label until approval. Existing saved
records are not renamed retroactively by this change.

DesignDocs uses its existing `design_docs_save_feedback` as the terminal failure
explanation, so a rejected design reports the actionable reason in the workflow UI.

### Autonomous stages with nothing to generate

Only exact `coding_participation: autonomous` suppresses the extra review for
two validated empty decisions. SubscriptionContractDesigner records an explicit
no-contract result as `not_required`, with `user_confirmed: false`, after its
existing concept and contract guards. AgentGenerator records a validated empty
workflow partition as `not_required` and uses its existing `no_workflows` route.
Both must persist their actual disposition before completing. Nonempty plans,
collaborative mode, and missing or unknown modes retain their existing reviews.
App validation, final artifact review, acceptance, and promotion gates still apply.

When the build does not request monetization, SubscriptionContractDesigner ends
through its `entry_outcome` in every participation mode. It treats monetization
as requested when `monetization_enabled` (the `MONETIZATION_ENABLED` operator
switch) is true, or when the Studio choice sets `builder_options.monetization.enabled`
or a `monetization` entry in `builder_options.provider_backed_capabilities`. Code records the same
`not_required` no-contract result, and `subscription_contract_entry_outcome`
is `not_monetized`. No agent turn runs and no review card is shown. The designer
agent still runs for a run that carries a change request (`refinement_request`
text, a `subscription_patch` or `subscription_revision` sequence, or a
`subscription_contract` request), for a subscription revision, and for a
selected app whose saved contract sells or cannot be verified.

In the designer, an explicit owner edit returns `review_changes` and
preserves the automatic repair count. Invalid contracts and incomplete
decisions return `changes_requested` and consume the three-attempt budget.
Both return to the designer within the six-turn limit. Neither authorizes
generation. Repairs retain the latest owner instruction, and a failed repair
shows a category-specific message without copying the owner's text into
the failure display.

An explicit edit keeps the last validated input terms in the current chat's
tool-owned `subscription_contract_edit_base`. The designer sees the proposed
catalog with selectable feature IDs. For a display-name-only request it emits
`plan_label_change` with the stable `plan_id` and a new `label`, leaving
`subscription_config_file` null. The save tool applies this to the reviewed
inputs, recompiles grants and gates against the approved inventory, validates
the full contract, and opens a new review. Changing other terms still needs a
full proposal. A new chat cannot apply an edit to another chat's review.
Provider-specific exclusions become a generic prohibition. Plan data and
generator instructions still have to pass the provider-neutrality check.

DesignDocs defaults `coding_participation` to `guided`. Brownfield and refinement
sequences that do not visit the participation selector therefore keep these
reviews; an explicit upstream `autonomous` choice is preserved by context relay.

### Discovery human continuation

`ExistingAppDiscovery/transition_graph.yaml` explicitly routes human replies
back to the unfinished discovery stage using `identity_complete`,
`capabilities_complete`, `plan_complete`, and `decomposition_complete`.
The runtime's initial user-to-agent dispatch is bootstrap-only. It does not
substitute for these workflow-local return edges, including after reconnect.

Selecting an `adoption_level` does not confirm the adoption plan. The planner
remains at its human review boundary until the user confirms the recommendation
and `record_adoption_plan` validates the workflow's typed `AgentAugmentationPlan`.
The tool records the existing finite adoption choice and scope together with
`plan_complete`; text alone cannot advance this stage. Embed/bridge then proceeds
to assembly. Ecosystem/gradual modernization first reviews decomposition and
records its typed `ModuleDecompositionPlan` through `record_module_decomposition`.
Both agents acknowledge successful recording conversationally. Neither uses NEXT
as a completion writer. Decomposition remains workflow-local evidence.

The recorded plan, adoption choice, and completion flags use existing deterministic
tool writer authority. Automatic structured-output projection cannot replace the
approved plan. Assembly rejects a conflicting adoption choice before persistence
and uses the recorded plan for approved scope rather than accepting scope changes
from the assembler's synthesis.

Assembly has no additional human review boundary. Its automatic save tool uses
the canonical tool outcome contract: one deterministic attempt, `saved` only
after all required artifact drafts persist and the final `AppContextVersion`
registers successfully. That outcome terminates discovery as `workflow_complete`.
Missing output, mapping/persistence errors, or a missing fresh tool result fail
closed; preloaded version references and agent text cannot report completion.
Failure leaves the prior current context intact and does not publish new save
references. The overview refresh is best effort after durable registration.
This completes discovery, without authorizing source changes, app bundle
promotion, or a cross-workflow handoff.

### Brownfield App Intelligence UX

The existing-app intake path has two user-facing context surfaces:

1. `ExistingAppDiscovery` streams a persistent inline `AppIntelligenceProgressCard`
   from normal `UI_Surface` tool-call events. When indexing reaches ready, that
   card collapses to a compact completed marker so the chat does not compete
   with the artifact panel. After the `before_chat` preload completes and
   before the first agent message, it emits `AppIntelligenceOverviewCard` in
   the artifact panel. The
   card renders the prompt-safe product readout: a concise app summary and
   major feature areas translated out of code terminology. It does not render
   raw source contents, graph metrics, source refs, scanner codes, or AI
   opportunity lists. `ValueEngine` owns enhancement recommendations after the
   user chooses an enhancement path.
2. The brownfield path now enters `brownfield_path_selector` directly after
   `app_type_selector`, then `brownfield_repo_input`, then `ExistingAppDiscovery`
   with the selected build path already set. The repo intake screen captures the
   source repo before discovery starts.

These surfaces are not AppPages. The progress card is inline workflow UI and
`AppIntelligenceOverviewCard` is artifact workflow UI owned by
`ExistingAppDiscovery`. The Refinement Engine consumes the same App
Intelligence through checkpoint tools when the user later asks to revise or
extend the app.

Existing-app discovery also materializes a local Studio app-registry record from
the shared build lifecycle event. The build-events outbox still exists for
hosted delivery, but `/apps` must not depend on that callback being configured:
as soon as `ExistingAppDiscovery` starts, the imported repository appears as an
in-progress app with a continue link back to the discovery chat.

Hosted delivery is at least once. The existing build-events outbox stores one
immutable envelope per execution host, build, and event type. Re-emitting a
lifecycle hook retains the original payload, timestamp, and idempotency key;
it does not reset delivery attempts or retry scheduling. Receivers can therefore
verify an exact replay without accepting changed data under the same key.
A successful acknowledgement is terminal: a later failed delivery cannot make
the event pending again. This is Factory callback durability, not AG2 agent
scheduling or permission to promote or deploy an app.

## Navigation Entry

The app shell enters a transition directly:

```json
{
  "entrypoints": [
    {
      "id": "create_app",
      "path": "/create",
      "label": "Create App",
      "sequence": "build",
      "transition": "app_type_selector"
    }
  ]
}
```

Optional shell CTAs are declared separately in `shell.json`:

```json
{
  "header": {
    "actions": [
      {
        "id": "create-app",
        "intent": "create_app",
        "label": "Create App",
        "path": "/create"
      }
    ]
  }
}
```

If the CTA needs to change during an active workflow session, use semantic shell
action variants in `shell.json`; do not put route override logic in the
workflow registry.

`RouteRenderer` mounts `TransitionScreen`, and transition resolution calls
`/api/transitions/resolve`. If the result is another transition, the shell mounts
that transition. If the result is a workflow, the backend creates a chat session
and the shell navigates to chat.

The shell forwards `entrypoints[].sequence` as `journey_id` when it starts a
transition or workflow route. If a transition option declares its own
`sequence`, that option-level sequence overrides the inherited route journey for
the selected branch.

## Context Hydration

Transitions write deterministic key/value seeds into accumulated journey context.
The runtime does not mutate workflow files. Before a workflow chat session is
created, context is filtered against the target workflow's declared
`context_variables.yaml` definitions. AG2 receives only declared keys, and agent
visibility remains controlled by that workflow's `agents:` exposure map.

## Generator Rules

AgentGenerator may generate `extension_registry.json`, but it should default to:

- `workflows[]` with explicit dependencies
- `workflow_sequences[]` only when auto-advance sequencing is required
- `transitions: []` only when the generated app has no journey decisions

AgentGenerator may generate transition React stubs under
`extended_orchestration/ui` when transition visuals need product branding.
Persistent app pages still belong to AppGenerator schemas. Agent UI tools belong
to workflow-local `ui/` plus Python tools. If AgentGenerator emits a transition,
it must keep routing/context deterministic and bind `ui.component` to a
registered transition component key. Product-specific copy/images/layout belong
in the React stub.


### Refining a pending app workbench

An inline refinement of a response-required AppGenerator workbench uses the
existing `continue_inline_app_review` successor owner. The source must be owned,
in progress, and waiting on exactly one workbench for the selected baseline;
that baseline must belong to the source chat and its immutable `RunBuildBinding`.
The new AppReview session carries the refinement build identity and the saved
candidate's evidence. The registry selects it with the existing build, artifact,
lifecycle, and active-chat compare-and-set checks. It never rebinds the source
session or copies parent validation/security claims onto a child.

Only after that successor is durably selected does the server settle the exact
old waiter with a non-approval `superseded` disposition. A cold source is rechecked
under its execution lease, then its superseded failure context and terminal state
are persisted through the existing session owner. Lease contention leaves the
selected successor recoverable without terminalizing a running source.
AppGenerator independently checks its
current artifact after the wait and again before reporting ready. A superseded
build ends through the existing `workflow_failed` graph route with an explicit
reason; it does not advance the old build sequence. An already superseded build
cannot start an export after the wait. The final check prevents a ready result
if refinement wins during an export; it cannot roll back that in-flight export.
A browser cannot assert supersession when the registry still selects that build.

AppReview can download the accepted selected version through the existing owned
artifact download endpoint, which enforces validation and verifies the archive
against the canonical manifest. Downloading does not approve, activate, or finish
a workflow. If notification fails after the successor CAS, **Build Review →
Continue in chat** uses the existing manual AppReview request to verify and reuse
that exact registered successor, rebind routing, and retry source settlement.
Normal launch preparation still checks authentication, prerequisites, context
authority, and the current immutable binding before this admission; it does not
create another chat or replace the current build. A partial, foreign, expired, or
superseded handoff, caller overrides, or failed settlement returns an error rather
than creating a second review. A held source execution lease can be retried through
the same control after its holder exits.

AppReview has no completed-AppGenerator dependency: its admission requires the
owned current saved app bundle through `load_registered_review_context`. A
generation may still be waiting on the workbench whose refined child is ready
for review. Media and Security keep their generation dependencies. Removing the
review dependency neither completes generation nor bypasses artifact ownership,
current-build selection, platform prerequisites, or caller-context validation.

An interrupted manual AppReview launch that the former dependency redirected to
AppGenerator can leave that same refinement build marked `building`. Recovery
requires the exact server-persisted manual/requested-AppReview/resolved-AppGenerator
marker, owner, immutable binding, current accepted child, and saved inline-result
lineage. Under the interrupted chat's execution lease, it also requires a valid
creation timestamp and no app artifact updated at or after that timestamp. This
is a check for newer saved artifacts, not a claim that no model work occurred.
The existing registry compare-and-set selects the new review directly from that
exact active chat and building state. Only then is the misrouted chat marked
failed with a superseded diagnostic, followed by settlement of the original
workbench. Server-owned successor provenance retains that interrupted chat ID so
the same manual control can retry cleanup after selection without creating a
second successor. A live lease, missing marker, newer saved artifact, or ordinary
generation does not authorize this reconciliation.
The saved-build control may offer this request for a current accepted refinement
child while building; that offer is not proof of recoverability, and every server
admission check above still applies.

For an older inline result with no saved successor, this entrypoint may recover
the pending AppGenerator workbench only through the exact owned current child,
parent, unique validated/accepted refinement session, saved request, and persisted
inline result. It does not scan history for a plausible source. Ordinary saved
reviews without an interrupted handoff retain their normal launch behavior.
Recovery does not rerun coding or fabricate a tool approval. The review's normal
first agent turn still presents its workspace after the websocket opens. The old
build still fails the independent export/resume gates; this handoff does not rerun
Media or Security under the old generation's build identity.
