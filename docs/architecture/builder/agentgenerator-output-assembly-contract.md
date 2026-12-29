# AgentGenerator Output Assembly Contract

**Status:** CANONICAL — describes what actually exists
**Last verified:** 2026-11-30
**Source files:**
- `factory_app/workflows/AgentGenerator/tools/generate_and_download.py`
- `factory_app/workflows/AgentGenerator/tools/pack_metadata.py`
- `factory_app/workflows/AgentGenerator/tools/workflow_converter.py`
- `factory_app/workflows/AgentGenerator/structured_outputs.yaml`
- `factory_app/workflows/AgentGenerator/agents.yaml`
- `factory_app/workflows/AgentGenerator/extended_orchestration/task_batches.yaml`

> **Related:** [`structured-output-extraction-contract.md`](../workflows/structured-output-extraction-contract.md) —
> the general runtime contract for structured outputs and auto-tool-call.
> This document covers the **AgentGenerator-specific** pattern where a task batch
> worker agent produces all workflow bundle files in a single structured output.

---

## Format and ownership

Use one typed, versioned contract per artifact. At the model boundary the
workflow's structured outputs compile to JSON Schema and the worker replies
with JSON. `WorkflowBundleBuilderOutput.files` still carries authored text,
including YAML, Python tools and custom React. The quality gate parses and
validates the files against the runtime contracts before export.

Keep human-edited workflow declarations in YAML, including the v1 task batch
and the versioned orchestrator and structured output documents. The workflow
loader and AG2 adapter consume those declarations. The pack loader, ZIP
exporter and AppGenerator consume `extended_orchestration/extension_registry.json`
and the approved bundle metadata. Keep those JSON paths stable. For generated
data, serialize either format deterministically from its validated values.
Use trusted, versioned Jinja only for fixed source scaffolding with validated,
target-encoded inputs. Leave workflow-specific tools, prompts and custom UI
under their declared agent contracts. Neither a parallel hand-written schema
nor a file extension migration is needed.

## How This Works

`InterviewAgent` emits `WorkflowInterviewResult`: `agent_message` contains the
user-facing question or confirmation, and `outcome` is `needs_input` or `ready`.
`record_workflow_interview` accepts the explicit `agent_message` argument so the
existing auto-tool event displays it in chat, checks it against the validated
output, and records the typed readiness value. Chat text and routing markers
are not readiness authority. An app without AI requirements returns `ready`
with a brief confirmation instead of asking for an invented workflow.

AgentGenerator first validates and reviews the workflow partition:

1. `PatternAgent` emits `PatternSelection`. Its tool validates the typed selection against the canonical DesignDocs workflow surface map before writing `workflows_spec`. Module pricing selections are validated by the subscription designer and AppGenerator with their data contract; AgentGenerator does not revalidate them.
2. Invalid selections return validation feedback to `PatternAgent`. Three total selection attempts are permitted per run; exhausted attempts fail rather than dispatching an invalid plan.
3. `ProjectOverviewAgent` presents `WorkflowPlanReview`, except for a validated empty partition in explicit autonomous mode. Approval, request-changes, and cancellation are structured UI responses correlated by `review_id` and the exact selection hash. Chat keywords cannot approve a plan.
4. For an approved non-empty partition, `PackBuildCoordinator` uses a local AG2 reply tool to verify the selection fingerprint and reviewed page bindings. It rebuilds the worker tasks from the approved plan and requires an exact match, including generated instructions, dependencies and task context. A retry must match the failed workflows and preserved predecessor contracts from the quality gate. Its reply starts `workflow_generation_tasks` with one `WorkflowBundleBuilderAgent` per workflow. An empty partition skips the batch.
5. Each worker emits `WorkflowBundleBuilderOutput` containing `CodeFile` entries. The runtime collects results in `workflow_bundle_results`, keyed by task ID.
6. `WorkflowBundleCheckAgent` runs the workflow quality gate locally before requesting metadata. It restores the full plan after a scoped repair. Only a passing pack advances to `PackMetadataAgent`. Both local agents block replay of an interrupted pending turn. The metadata agent's `record_pack_metadata` tool rechecks the current bundles and validates the typed response with the runtime pack schema. Approved producer and consumer input contracts, dependencies, startup modes, artifact references and cycles must all validate before the tool commits `workflow_registry`. Bundle repair leaves all three metadata correction attempts available.
7. `generate_and_download` validates both the workflow contracts and committed registry before writing accepted bundles, creating the ZIP, or presenting the download UI. Missing metadata blocks export. It writes `extended_orchestration/extension_registry.json` beside the workflow folders and includes that path at the ZIP root.

The workflow BuildRecord stores the exact registry as `workflow_registry` and
the lowercase hexadecimal SHA256 of its archived UTF-8 bytes as
`workflow_registry_sha256` in commit metadata. Its BuildRecord ID identifies
the source version. App assembly mounts the archive under the workspace's
`workflows/` root; the registry remains sibling to individual workflow folders.
An approved empty workflow partition needs no registry or archive.

### Who supplies the registry fields

`PackMetadataAgent` supplies the typed routing choices, including entrypoints,
transitions, presentation, launch behavior, sequences and dependency scope.
The response schema excludes four fields that the Factory can derive directly.
The compiler uses the approved `pack_name`, registry `version` 3, the exact
`inputs[]` from each approved workflow and the `startup_mode` from its
validated `orchestrator.yaml`. It joins by workflow ID so response order can
vary. It rejects duplicate IDs, missing or mismatched orchestrators and attempts
to supply compiler-owned fields. Export revalidates the completed registry
against the current workflow files and approved plan.

Deterministic worker briefs include both consumer snapshot
projections and every producer's downstream persisted-output obligations. The
shared validator rejects undeclared or authoritative source values, missing
required projections, known full-value type mismatches and an initial parallel
phase without a serial seed workflow. Type aliases normalize; integer producers
may feed number consumers. Nested property values are checked against their
consumer type when the exact completed inputs are admitted by the router.

Workflow features are excluded from generated pricing until workflow launch
enforces plan grants (#770). AgentGenerator rejects a saved contract that still
selects a workflow pricing feature and asks for SubscriptionContractDesigner to
rerun. Named event triggers carry an explicit capability ID regardless of pricing.

### Selected records and event inputs

For a read-only answer requested from a selected record, DesignDocs binds the
workflow surface to one page with `page_input`. Pattern selection requires
exactly one matching `design_surface_id`. Factory resolves the field types from
the approved collection in `data_contract`. The worker receives only the selected
names and types in its brief. Workflow review records the route, module,
collection and fields so a later change requires a new review.

AgentGenerator loads the same runtime-only review records as AppGenerator.
An exact-build review takes priority over the current design. A supplied
version must match before a selected-record request can be approved. Batch
workers verify the reviewed write rules and selected packs before generation.
Scoped repair checks only the requested workflow names while merging. It
restores the full plan before checking every page binding again.

The review card shows those inputs before approval. The workflow diagram
opens on demand, keeping the same decisions available when its renderer
is offline.

The page action starts a `UserDriven` workflow with `launch_behavior: auto_start`.
Factory declares only the approved fields as caller-supplied state. Each local
model agent reachable from the initial agent that can reach a successful answer
receives those fields through its own `context_variables.yaml` view. A verifier
can check the complete original text even if the previous agent quotes only
one word. Failure-only branches, unreachable agents, remote agents and
reply tools receive no such prompt binding. Factory resolves typed operation
routes before selecting these agents. Shared YAML anchors cannot grant another
agent a copy of a field. The initial message describes the task.
Every successful terminal agent appears in
`visual_agents` and returns a required `agent_message` string with the answer.
For live delivery and replay, the runtime shows only this field from a
validated packet. It keeps the structured object hidden. When an agent has
an automatic tool, that tool owns the presentation to avoid duplicate replies.
The runtime stores the trace and reply separately by channel and packet ID
before sending text. Reopening a paused run can replay its history without
sending the same packet again. Two different turns can still say the same thing.
Additional typed output fields and intermediate steps remain available. The
request requires no extra user turn and grants no record write. The workflow
catalog carries `page_input` alongside `workflow_name`, `design_surface_id` and
the compiled `launch_context_variables` type map for AppGenerator.

Describe record writes and answer history separately. The check leaves the
record unchanged. In the same browser tab, `RecordWorkflowAction` can reopen
the last answer for the authorized record and revision without running the
workflow again. Avoid promises of permanent or cross-device access.
AppGenerator flags adjacent literal help that says the answer is never saved
and directs the correction to the owning page. Qualified wording such as
“The answer is not saved to this record” is valid.

For module events, the host supplies the validated `event_payload` object. A
generated agent that consumes it needs both an explicit view in
`context_variables.yaml` and replayable object state. Factory assigns
`transition_router` as the only writer. A bare external placeholder would lose
the payload when a session loads, so Factory resolves it to state. Conflicting
providers, visibility, or writers fail validation. This binding applies
independently of any permission to save a result.

### Automatic results on a triggering private record

An event workflow that saves a result on a newly created private record declares
`result_write_plans` in its `WorkflowInPack` specification. Workflow plan review
shows the source module action, event, collection, record key, receiving action,
local agent, and allowed output fields. The review hash covers those values.
The builder gives the specified agent a flat structured-output model with exactly
the required result fields. The worker brief identifies the receiving module action
and the host-supplied record key. The agent reads the module event's declared
input fields from the host-seeded `event_payload` object exposed to it through
`context_variables.yaml` with `transition_router` as its writer. Factory materializes
that input and its exposure to the reviewed result agent. A BackendOnly workflow
with an empty trigger list takes its events from the approved write plan.
The roster in `agents.yaml` contains the agent's prompt and structured-output
requirement. Each repair receives the original task, the current validation
findings and bounded excerpts from the YAML files named in those findings.
The agent's prompt
requests only the approved result fields. The bundle omits worker-authored save tools and
outcome plans for that agent. Other agents keep their declared tools and outcomes.
Factory adds its workflow-local automatic tool and
pins the result plan and the result agent's compiled output schema in the workflow
bundle's integration metadata. AppGenerator compiles each receiving module's internal
action from the hydrated workflow artifact. The module worker retains the design's
custom reads and writes. Under the owning module task, Factory wires the pinned
workflow capability and event reaction after the source action and event are declared.
On a feature revision, Factory compares the approved result binding and public
writes with the selected app version before dispatch. If an app-owned module
needs a receiver or a new public write, its plan assigns the missing contract and
implementation work to the module workers. The page worker receives the module
contract as a direct dependency so it can bind controls to those public actions.
When Factory can compile a module edit from the accepted source and approved
fields, the module worker sees how the proposed actions, event declarations and
reactions compare with the accepted version. The offer includes the complete
request, the file dependencies and the module companions the build would carry
forward. For example, the worker can inspect both the fields a person may edit
and the fields a list action returns. The worker can select the proposal by
digest or author the module. Both paths run the same file, ownership and
schema checks.
Page bindings and pricing use the public design inventory. App validation compares the closed receiver input
with this schema, including nested properties, array items and enum values, and
checks the result against the private collection's declared field types.

Every successful path goes through the result agent. Factory uses the agent's
declared continuation after an applied write or an identical replay. A rejected
write, unavailable receiver, or storage error ends the workflow as failed.

AppGenerator uses that same plan to compile the matching capability reaction
and the internal module action's handler and service. Assembly checks both
against the declared event, actions, and private data collection. During
execution the host supplies the triggering record, checks the result against
the receiver input schema, and dispatches the internal action. The generated
service calls `ctx.commit_workflow_result(values)` with the validated fields.

### Apps Without AI Workflows

An explicit `workflows: []`, `is_multi_workflow: false`, and non-empty
`pack_partition_reason` is valid when the approved design requires only modules
and pages. A missing or malformed selection is not equivalent to this decision.
Unknown surface kinds and contradictions with DesignDocs fail validation.

When `coding_participation` is exactly `autonomous`, the validated empty partition
records `workflow_plan_review.status: not_required` with its selection hash and
rationale, without requesting or claiming human approval. Other modes retain
the review. After that decision or human approval, the existing artifact recorder saves
a `workflow_bundle` build record with `workflows: []`, the review disposition,
and no workflow ZIP, primary workflow, API endpoint, or websocket endpoint.
The stage completes only after this required save succeeds. It does not run the
task batch or fabricate a workflow. Downstream AppGenerator consumes the same
explicit empty integration metadata; prior workflow hints are cleared.

Review changes return to `PatternAgent`; at most three review attempts are
allowed, with retries only after `changes_requested`. These limits are runtime
execution guards, not freemium or subscription entitlements. Cancellation,
stale approval, failed recording, and exhausted attempts fail the stage.

There are no sequential planning agents scraping MongoDB. Each `WorkflowBundleBuilderAgent` instance owns its full bundle output end-to-end.

Generated workflow bundles are staged at:

```text
$MOZAIKS_GENERATED_ARTIFACTS_PATH/workflows/{app_id}/{build_id}/{workflow_name}/
```

They do not become active runtime-loaded workflows until an explicit promotion
step copies them into an active app root's `workflows/` directory.

---

## Agent Roster

| Agent | Role |
|-------|------|
| `InterviewAgent` | Clarifies missing AI requirements without inventing automation |
| `PatternAgent` | Selects zero, one, or multiple workflows inside the approved design boundary |
| `ProjectOverviewAgent` | Presents the draft-correlated workflow plan review |
| `PackBuildCoordinator` | Starts the task batch for an approved non-empty partition |
| `WorkflowBundleBuilderAgent` | Task batch worker — generates all YAML and code files for one workflow bundle |
| `WorkflowBundleCheckAgent` | Restores successful work and checks the complete pack locally before metadata generation |
| `PackMetadataAgent` | Designs routing and launch choices for the registry compiler after workflow checks pass |
| `DownloadAgent` | Triggers `generate_and_download` after pack metadata is ready |

The download agent emits `agent_message`. The export tool reads the completed
workflow files from `workflow_bundle_results` and asks for confirmation before
creating the archive. External storage is disabled by default.

---

## Task Batch: `workflow_generation_tasks`

Declared in `extended_orchestration/task_batches.yaml`.

```yaml
source:
  kind: context_variable
  path: workflows_spec
  task_model: WorkflowInPack
worker:
  mode: ag2_agent
  agent_field: initial_agent   # WorkflowBundleBuilderAgent
  prompt_field: initial_message
  response_identity:
    - {task_field: name, response_field: workflow_name}
    - {task_field: pattern_id, response_field: pattern_id, optional: true}
result:
  context_key: workflow_bundle_results
  status_key: workflow_bundle_status
```

The worker receives one reviewed `WorkflowInPack` as `current_task`. Its
`initial_message` appears once before the JSON task envelope, including any
repair instructions, accepted source and preserved producer declarations.
The envelope carries the other task fields, including input bindings and
`result_write_plans`, and each declared dependency's complete accepted output.
AG2 lifecycle events stay in runtime evidence. Prompt middleware and validation
retain the original task and dependency records.

`PatternAgent` sees every declared AI surface. A bundle worker receives
archetype instructions for a unique trigger matching its workflow name and,
when supplied, its reviewed `design_surface_id`. Ambiguous or custom names
keep the general rules without inheriting another workflow's agent roster.
Only the reviewed write plans specify automatic writes. A validated nonempty
result plan requires `BackendOnly`, so the worker skips interactive widget
catalogs while retaining progress, generated media and UI configuration rules.
A workflow name or a phrase in a brief cannot disable the catalogs.

The response remains `WorkflowBundleBuilderOutput`, including custom Python
tools, UI components, outcome plans and statusbar middleware. The runtime
assigns task identity. A mismatched `workflow_name` or `pattern_id` uses the
worker's bounded retry before any dependent workflow can consume that result.
The v1 `worker.response_identity` list binds distinct response fields to
nonempty strings or integers from the assignment. An optional binding applies
whenever the task supplies its field. A repair created without the original
pattern still binds the workflow name. At least one binding must apply.
Batches without this declaration retain their existing identity behavior.

The reviewed `depends_on` values serve both generation and runtime contracts.
The task batch uses them to schedule bundle-generation tasks within its configured
concurrency limit. `PackMetadataAgent` describes each dependency, including
its scope. The compiler checks that the required IDs exactly match the approved
prerequisites. Required producers remain dependencies regardless of role:
`primary` means user-facing, not prerequisite-free. An empty dependency list
permits independent bundle generation; it does not start the generated workflow.
Runtime sequences begin with one workflow and may fan out in later declared phases.

### Journey inputs in generated workflows

For a reviewed input named `review`, the worker lists `review` in the consuming
agent's `context_variables.yaml` variables. AgentGenerator supplies the hidden
`workflow_inputs` object, persisted and writable only by `transition_router`.
It creates a required view at `inputs.review.value` using the producer's declared
type. Artifact inputs expose the verified summary object. Existing named views,
including field-only projections, keep their scope. A conflicting variable or
a foreign snapshot source blocks assembly. A worker that places the exact
full-value projection on the root itself gets that projection split out under
the reviewed name. Agents never receive the root through that declaration.

The producer still owns saving the approved result. A plain state slot without
a tool or another declared write mechanism cannot capture an agent reply.
That defect goes back to the producer for repair. The structural check does
not prove a particular tool writes the correct business payload or performs a
permissioned module action. Test those behaviors with the generated workflow.
Metadata compilation, export and the runtime still validate the input contract
against the exact producer and journey.

---

## WorkflowBundleBuilderOutput

The serialized YAML inside each `orchestrator.yaml` file must declare top-level
`schema_version: mozaiks.orchestrator.v1`; each `structured_outputs.yaml` file
must declare `schema_version: mozaiks.structured_outputs.v1`. The assembler
validates these document versions; the outer bundle is not their authority.

The worker emits a single `WorkflowBundleBuilderOutput` structured output:

```yaml
workflow_name: str
outcome_plans: []
statusbar_middleware: []
files:
  - filename: orchestrator.yaml
    content: "..."
  - filename: agents.yaml
    content: "..."
  - filename: transition_graph.yaml
    content: "..."
  - filename: context_variables.yaml
    content: "..."
  - filename: structured_outputs.yaml
    content: "..."
  - filename: tools.yaml
    content: "..."
  - filename: middleware.yaml
    content: "..."
  - filename: ui_config.yaml
    content: "..."
  - filename: tools/some_tool.py
    content: "..."
  - filename: ui/index.js
    content: "..."
```

Each `CodeFile` has:
- `filename` — workflow-local relative path (e.g., `tools/save_result.py`, `ui/index.js`)
- `content` — full file content as a string

The outer structured response does not validate the YAML or Python inside
`content`. The quality gate parses all eight required workflow documents, plus
optional `a2a.yaml`, through the same schema parsers used by the runtime.
It also checks context references, transition compilation, and task-batch
contracts. Duplicate filenames, retired declarative JSON/YML variants, and
unrendered `.j2` files block export.

For long work, the bundle builder can declare `ui_config.yaml` `progress.stages`
and implement reporting through the runtime's `emit_tool_progress_event` helper.
The canonical `WorkflowProgressConfig` JSON schema is injected into its prompt.
There is no duplicate progress plan in the outer response. The quality gate
validates the YAML, literal tool stage references, and task-batch `progress_stage`
references before packaging. Dynamic tool stage ids are checked when emitted.
Counts come from executing code, not another model turn. A custom `progress_stepper`
remains available for detailed workflow UI; the shared status strip stays owned by
the framework. AppGenerator and AgentGenerator dogfood accepted task counts, while
ExistingAppDiscovery reports indexing stages and settled source-file checks,
including failed fetch attempts; these counts do not claim successful downloads.

Declared tools must have an included Python file and matching top-level function.
Python syntax errors and unfinished tool implementations block export. Workers
must implement the tool behavior; there is no later tool-implementation stage.
These static checks do not prove arbitrary business logic or external integrations
work. Functional execution tests remain necessary for those behaviors.

`outcome_plans` is a typed list of operation plans. Each plan names `agent`,
`function`, `context_key`, `attempts_key`, `result_field`, `error_value`,
`max_attempts`, `retry_on`, and `routes: [{value, target_agent}]`. Use an empty
list only when no operation needs outcome-dependent routing. Business-specific
outcomes are allowed; every outcome must have one known destination.

`outcome_materialization.py` deterministically generates the matching tool
outcome binding, protected context definitions, and ordinary graph transitions.
Workers omit these owned context definitions and source-agent transitions from
their raw files. They still generate the operation's implementation, tool binding,
agent definition, and structured input model. Quality gates validate the
materialized files; downloads contain those files, not a runtime dependency on
Factory or its build-time plans. Hand-authored workflows use the same runtime
`tools[].outcome` contract documented in
[Workflow Authoring Contracts](../workflows/workflow-authoring-contracts.md#operation-outcomes).

`statusbar_middleware` is a typed list of `{agent, variables}` entries. Use `[]`
when no agent needs a concise view of current workflow state. Each entry names
one exact local agent and a nonempty, unique list of existing context names.
The names must be defined, exposed to that agent in `context_variables.yaml`,
and effectively `model_visible`. Remote A2A agents and hidden context are invalid.

`statusbar_materialization.py` validates entries through the runtime's shared
`StatusbarMiddlewareSpec` and middleware parser, then writes the list into the
existing `middleware.yaml` while preserving `prompt_middleware`. Workers omit
the raw `statusbar_middleware` declaration; a conflicting raw declaration fails
assembly. Without the typed field, existing raw middleware remains unchanged.
An explicitly supplied empty list emits `statusbar_middleware: []`. Materialization
is idempotent, and the quality gate validates agent, exposure, and visibility
references using the same cross-file contract as runtime loading.

Statusbars are transient model context. They do not create UI surfaces, context
definitions, persisted plans, routing authority, or callback files. Generated
bundles contain only the runtime middleware declaration and have no Factory
dependency after assembly.

---

## workflow_bundle_results Structure

The metadata and download prompts use a temporary `[WORKFLOW BUNDLES]` summary.
Prompt middleware reads the current results on every turn, including after a
repair. It gives each workflow's name, file count and
startup mode from its unique orchestrator. An unavailable mode stays null.
The approved `workflows_spec` still supplies direct page requests, dependencies and input bindings.
The agent can choose entrypoints, transitions, sequences and presentation.
The summary never authorizes a route or replaces a file. Registry validation,
repair and export read the original full results and retain all custom source.

After the task batch completes, `context_variables["workflow_bundle_results"]` is a dict:

```python
{
    "task_id_1": {
        "workflow_name": "StoryCreator",
        "files": [
            {"filename": "orchestrator.yaml", "content": "..."},
            {"filename": "agents.yaml", "content": "..."},
            ...
        ]
    },
    "task_id_2": {
        "workflow_name": "ReviewWorkflow",
        "files": [ ... ]
    }
}
```

Keys starting with `_` are internal meta entries and are skipped during assembly.

---

## Assembly: `generate_and_download`

Reads `workflow_bundle_results` directly from context. For each bundle entry:

1. Materialize operation plans and statusbar middleware, then validate the resulting workflow contracts.
2. On failure, schedule bounded workflow repair or return to user attention.
3. `_write_bundle_to_disk(wf_name, files, base_dir)` writes accepted files under `base_dir/{wf_name}/`.
4. `_build_pack_zip(bundle_dirs, output_path)` zips the workflow directories.
5. `use_ui_tool("DownloadCenter", ...)` presents the download UI.

Assembly reads task-batch structured outputs directly from runtime context.

### Workflow Integration Metadata

During bundle assembly, `generate_and_download` derives
`workflow_integration_metadata` from each generated workflow's
`orchestrator.yaml`:

- `workflow_name`
- stable `capability_id` declared on every named event trigger of a generated workflow. Workflows without named event triggers use their kebab-case workflow name as their capability ID.
- `workflow_startup_mode`
- event triggers from the `triggers[]` block
- caller-writable launch variable names and types, projected from the generated
  `context_variables.yaml` through the runtime context authority policy. Secret
  defaults, configuration handles, and router/runtime-only state are omitted.

The normalized metadata is written back to context as:

- `workflow_integration_metadata`
- `generated_workflow_integrations`
- `generated_workflow_name`
- `generated_workflow_capability_id`
- `generated_workflow_startup_mode`
- `generated_workflow_trigger_events`

AgentGenerator persists the same metadata on the `workflow_bundle` artifact.
AppGenerator first looks for AgentGenerator output from the same app, registry,
and build run. A refinement can also select a specific workflow bundle or
inherit the workflow input recorded by its source app. A source app with no
workflow input keeps that choice. Only an unbound build can look up the app's
current workflow bundle. A pinned run must supply metadata from that exact
workflow bundle to pass app acceptance. Archiving or deleting that input
blocks subsequent refinements that depend on it.
For new registry-bearing records, AppGenerator reads the registry from that
record's manifest-verified archive. It supplies a bounded topology projection
to its page and module workers, together with the actual allowed launch inputs.
Workers bind persistent page actions to existing workflow IDs. They do not copy
sequence order, dependency policy, or artifact state into page code.
The saved app records the workflow source verified at acceptance, including
when another workflow bundle becomes current before the app is registered.
AppPlanAgent receives every workflow and assigns each named trigger to a
module contract task. ConfigMiddlewareAgent declares the corresponding workflow
capability in `module.yaml` and each assigned event-to-capability pair in
`contracts/reactions.yaml`. When two workflows subscribe to the same event,
the module declares both reactions. A workflow with no named event triggers has
no generated event reaction. AgentGenerator returns unknown event namespaces
and duplicate event-and-capability pairs to the workflow builder for repair.
AppGenerator verifies the materialized bindings before export. A generated
subscription to an external event also needs evidence from its publisher.

Smoke coverage:

```bash
python scripts/smoke_factory_artifact_lineage.py
python scripts/smoke_factory_artifact_lineage.py --real-store
python scripts/smoke_factory_artifact_lineage.py --real-store --live-agentgenerator --timeout-seconds 600
```

The first command runs the deterministic in-memory chain. The second uses the
Mongo-backed `BuildRecordStore`. The third runs live AgentGenerator AG2 calls,
persists the live workflow metadata through the real artifact store, hydrates
AppGenerator from that `workflow_bundle`, and verifies app acceptance/export and
runtime loader reaction wiring.

`generate_and_download` runs the workflow bundle quality gate before download,
artifact registration, zip creation, or promotion. The gate writes
`workflow_bundle_validation_status`, `workflow_bundle_validation_errors`, and
`workflow_bundle_semantic_drift` to context. Blocking failures return
`status: blocked`; the generated bundle is not packaged.

When blocking failures map to specific workflows, the local check, metadata auto tool or
`generate_and_download` schedules a bounded repair pass instead of broad regeneration. It writes
`workflow_bundle_repair_status: needs_revision`, increments
`workflow_bundle_repair_count`, preserves the full pre-repair
`workflow_bundle_results`, narrows `workflows_spec` to the failed workflow
specs, and routes back to `PackBuildCoordinator`. Each repaired worker receives
the exact quality-gate failures in its scoped `initial_message`. Repair dispatch
waits only for other failed workflows in that batch. Passing predecessor contracts
are supplied as exact orchestrator, context and structured-output file text in the
repair brief. The saved full plan retains the approved runtime dependencies and
input bindings. After a repair batch, the local check calls
`merge_workflow_bundle_repair_results` through the same authorized tool boundary.
The protected write must restore passing outputs and the original plan before
checking the complete pack. The merge receipt records `merged`. The check routes
`passed` to metadata, `needs_revision` to the narrowed batch and any other result
to failure. The existing no-progress guard and two-repair limit apply.

The live AgentGenerator pack smoke also emits the same `semantic_drift` report.
That report is intentionally prompt-oriented: it flags generated workflow YAML
that loads but no longer preserves the requested workflow meaning, such as event
triggers with missing `capability_id`, generic trigger descriptions, or conveyor
workflows that collapse downstream parallel work into one execution agent.
Conveyor workflows that represent heavy downstream work must declare at least
two distinct execution agents in `extended_orchestration/task_batches.yaml`;
repeating the same worker name is semantic drift. Fix those failures in
AgentGenerator prompt or structured-output contracts first, then rerun the live
smoke.

### Files Written

```
$MOZAIKS_GENERATED_ARTIFACTS_PATH/workflows/{app_id}/{build_id}/
├── extended_orchestration/
│   └── extension_registry.json ← validated pack routing and artifact topology
├── {WorkflowName}/
│   ├── orchestrator.yaml
│   ├── agents.yaml
│   ├── transition_graph.yaml
│   ├── context_variables.yaml
│   ├── structured_outputs.yaml
│   ├── tools.yaml
│   ├── middleware.yaml
│   ├── ui_config.yaml
│   ├── extended_orchestration/
│   │   └── task_batches.yaml   ← if workflow uses task batches
│   ├── tools/
│   │   └── *.py               ← tool implementations
│   └── ui/
│       ├── index.js            ← component barrel
│       └── *.jsx               ← workflow-local React components
└── {PackName}.zip             ← all workflows bundled together
```

Generated workflow tools are workflow-local. Generated bundles must not reference
`workflows/_shared`, sibling workflow tool folders, or root-level shared paths.
Reusable framework-owned support code belongs under `mozaiksai.core.*`.

---

## Workflow Name and Pack Name

- `bundle_name` is derived from `context_variables["pack_name"]` if set, otherwise from the first workflow's `workflow_name`
- All names are converted to PascalCase for the output folder and zip file name

---

## Promotion Helper in `workflow_converter.py`

`workflow_converter.py` is a promotion helper — it does NOT do assembly.
Functions exported:

| Function | Purpose |
|----------|---------|
| `promote_generated_workflow(source_dir, target_root)` | Copy a generated workflow into the active workflows root |

---

## Current Boundaries

AgentGenerator's runtime path is a compact task-batch workflow:

- `PatternAgent` selects the workflow topology and AG2 network pattern.
- `ProjectOverviewAgent` presents the generated-workflow plan for review.
- `PackBuildCoordinator` triggers `workflow_generation_tasks`.
- `WorkflowBundleBuilderAgent` workers generate complete workflow bundles in parallel.
- `WorkflowBundleCheckAgent` restores the full workflow set after a repair and checks it before metadata generation.
- `PackMetadataAgent` generates pack-level routing metadata.
- `DownloadAgent` packages the generated artifacts.

Bundle assembly is context-first: generated workflow files come from
`workflow_bundle_results`, and pack metadata comes from the committed,
validated `workflow_registry` auto-tool result. Runtime loading still requires explicit promotion into an active
workspace workflow root.

---

## Cross References

- [structured-output-extraction-contract.md](../workflows/structured-output-extraction-contract.md) — general auto-tool-call pattern
- [workflow-authoring-contracts.md](../workflows/workflow-authoring-contracts.md) — `extended_orchestration/task_batches.yaml` format
- `factory_app/workflows/AgentGenerator/tools/generate_and_download.py` — assembly and download
- `factory_app/workflows/AgentGenerator/tools/workflow_converter.py` — generated workflow promotion helper
- `factory_app/workflows/AgentGenerator/extended_orchestration/task_batches.yaml` — task batch config
- `factory_app/workflows/AgentGenerator/structured_outputs.yaml` — `WorkflowBundleBuilderOutput` model

