# AppGenerator Output Assembly Contract

## Answers about a selected record

For an approved `page_input` workflow, AppGenerator receives the bound route,
owning module, collection and scalar fields from the pinned workflow bundle.
The module declares the workflow capability. Its custom page imports
`RecordWorkflowAction` from `@mozaiks/chat-ui` and supplies the selected
saved row, literal field names and workflow name. The literal `recordKeyField`
names the collection's canonical record key. It distinguishes two records
with identical content and stays out of the workflow inputs.

When the page owns selection, import `useRecordSelection` from
`@mozaiks/chat-ui` in place of local selection state. Supply the complete
saved rows returned by the current authorized list read, the same literal
key and the qualified collection. For example, a notes page can use
`const [row, selectRow] = useRecordSelection(rows, "sample_id", "notes.samples")`.
The hook matches a digest scoped to the app, user, path, collection and
key field against those rows. It restores only a unique match. Keep a
route-controlled selection if it already restores the authorized row.

A page that defaults to the first saved row can call `selectRow(rows[0])`
synchronously in `useEffect` when the list arrives and there is no selection. The hook
uses that default only if the saved selection cannot be restored. A user
click or an explicit clear while the lookup is pending takes precedence.

Drive list reads with stable inputs such as a page number, filter or record
key. A loader that replaces an object in its own effect dependencies can
issue another request on every response. The workflow page check rejects
direct cycles through local React state and returns the page for repair.
`useRecordSelection` retains the selected reference when a list read returns
equivalent JSON, including reordered fields. A changed field on the same
record still updates the selection. Browser tests check that reads settle
and that restoring the selection does not start another workflow.

Every projected field must be available for the action. An optional or
nullable business field can make the action conditional. If a value is
absent or null, the button names the missing fields in a visible, accessible
hint and starts no request. Zero and false are valid. Use required, non-null
business fields for actions that must work on every saved record.

The primary button starts a fresh conversation and sends only the projected
fields. Refreshing the same tab can restore the open completed answer for
the matching record. **View last answer** reopens a dismissed answer.
Changing the selection closes the old conversation. Restoration requires
Web Crypto and session storage. The tab keeps an opaque chat ID and an
answer digest under a hash of the app, user, workflow, record key, saved
timestamp when present and projected inputs. It stores no raw record key,
record text or answer body.
For this lookup, UTC timestamps with equivalent millisecond and zero-padded
microsecond values refer to the same version. A different microsecond value
still invalidates the reference. The write token always remains unchanged.

When explaining **View last answer**, tell users they can reopen the last
answer for this revision in this tab. Keep cautions about accuracy and human
approval separate from answer history. AppGenerator flags literal help beside
the bound action that calls answers transient or denies storage outright.
It sends the page back to its owner for correction and preserves qualified
explanations about leaving the record unchanged.

The read-only `GET /api/chats/answer/{app_id}/{workflow_name}/{chat_id}`
requires a matching owner, app, workflow and completed run. It checks the
hex SHA-256 of the trimmed visible UTF-8 answer supplied in
`X-Mozaiks-Answer-SHA256` against the persisted visual projection. The digest
supplements the host identity check. A failed lookup never opens a socket or
starts a run. A local anonymous app still shares one development identity.
Writing workflow results to business records requires a separate approved
write contract.

App validation resolves the route through the component registry and checks
the launch in that source file. A missing binding names the page or manifest
for scoped repair. A browser test must still verify that the right row was
selected and the response addresses its contents.

Assembly and validation tools read the complete workflow state. Their
acknowledgement prompts receive assembly status and errors, or the requested
validation strategy, respectively. Generated source, task outputs and previous
validation reports remain available to tools and scoped repairs.

## Per-task worker contracts

In `app_build_tasks`, the reviewed task type, worker and owned paths select
the response mode. A service-foundation task omits `module_contract`, a
module task omits `service_foundation_bundle`, and an API adapter omits
`app_backend_admin_config`. Split admin tasks retain the typed config and
empty `code_files`. Managed clients and module routes share the adapter
schema and get separate instructions. Module companions, fixtures, stubs,
custom actions and authored code retain their complete nested models.

AppGenerator derives these views from the registered structured outputs.
In the two workers' `agents.yaml` prompt sections, a recognized
`<mode>__` prefix scopes guidance to that mode. The `__example` section
contains the complete JSON example. The projection removes the inactive
null field from that example and schema together. Shared sections and
dynamic hooks still run. Standalone calls, scanner repair and ambiguous
assignments keep the full contract. Reviewed-file choices and retained-read
corrections have their own schemas.

The model and its tool-less correction twin use the same per-call scope.
A workflow reload evicts the projected models and their provider schemas
alongside the original model. Scope never changes the registered model.
The runner then validates the original reply against the full registered
model, restoring omitted defaults before recording completion. Only the
model-facing dependency envelope drops `_ag2_task_lifecycle`. Accepted
outputs remain in the envelope, and hooks, diagnostics and resume keep
the complete records. Scheduling and file ownership are unchanged.

For a verified initial page assignment, AppSchemaAgent reads the brief once
under `[initial_message]`. The model-facing plan references the matching
`current_task` in the same request. The task carries the complete acceptance
criteria, owned paths and dependencies. Sibling tasks and design inputs stay
visible. A differing row, a custom exposure template or a correction without
the assignment envelope retains the full plan. Revisions and recovery retain
their original instructions. This projection never edits the approved plan,
the inputs seen by hooks or the saved evidence.

When the verified assignment owns only custom routes as its page outputs,
AppSchemaAgent receives the public React component exports instead of the
declarative section property catalog. The agent still controls the layout,
interactions, semantic styling and complete JSX. Action and workflow inventories,
record identity and version rules, entitlement checks and design inputs stay
available. The full catalog remains available for declarative or mixed page
tasks, workspace prompt overrides, failed assignment checks, corrections,
recovery and revisions. A sibling declarative task keeps its own catalog.

An initial ServiceAgent task for a generated module can inherit file metadata
from its sole accepted module contract. The plan, dispatch inventory and dependency
digest must agree. Each authored path needs one matching standard handler,
service or repository stub. The agent can send `path` and complete `content`
or include the full item with its own purpose and references. The latter
must keep the declared kind. A response can mix both forms. Duplicate paths
and paths outside this assignment fail validation. An assignment conflict
retains the rejected response for bounded recovery without an immediate replay.

Only the request schema and its example change. The runner restores omitted
metadata and validates the complete `ServiceOutput` before recording completion.
The schema cache contains no module-specific values. Tasks with custom helper
paths, missing evidence, revisions or recovery keep the full response contract.
Policy generation, workspace extensions and service input rules stay the same.

## Runtime Smoke Fixture Ownership

For a new design, select packs for requested capabilities and their required
dependencies. Match data packs to the records and operations the user needs.
Before requesting approval, DesignDocs checks the proposed roles against each
mandatory pack fixture and its setup actions. Each protected action needs one
role with every required permission. A mismatch returns `reselect` to
DesignPackSelectionAgent and consumes a structural attempt. Owner-requested
changes keep their separate review path. Never create grants to make a test pass.

AppGenerator repeats the permission check against the approved design when
rendering a stock recipe. Refinements can keep an app-authored fixture and
continue to validate the actual emitted files.

`ModuleContractBundle.fixtures_yaml` is the optional typed source for
`modules/{module}/contracts/fixtures.yaml`. The module contract task reserves
that companion path when domain prerequisites need explicit inputs; ordinary
schema-driven CRUD does not require it. The file catalog, layout registry,
carry-forward readers and preservation inventory use the same path. Raw
companion files cannot substitute for typed output.

The manifest guard derives companion names from the same typed output registry
as materialization. An omitted optional fixture path stays available to its
contract task unless another task explicitly owns it. Read admission requires
exact bindings when the ordinary observer defaults cannot fit the action's
declared inputs; it does not infer business prerequisites from action names.

On the first reviewed dispatch of a generated persistent module, Factory can
complete a missing or partial list fixture after resolving action permissions.
The contract task must own the manifest and have the right to write the fixture.
The collection must have a create action and a canonical paged list returning
`items` and `total`. The list must have default access or be `public_readonly`,
with no extra permissions, subscription gate, custom filters or setup.
Only missing required `page`, `page_size` and `search` literals can be filled.
Factory uses page one, the default table size and an empty search, preserving
any compatible explicit page size. The declared query must admit these values.
Authored queries with other filters or prerequisites still need exact bindings.

Within that same task, a setup label such as `seed-task` can become `seed_task`
together with exact references to that earlier step. Collisions, dangling
references and forward references fail validation. Module and action names,
response paths, record identities and permissions never come from these labels.
The emitted fixture format and its strict loader are unchanged. Other owners,
retained fixtures, pack recipes and revisions keep their original contracts.

Canonical design, action and permission validation precedes this observational
input proof. For list actions, the fixed default `{}` is checked by the same
native JSON Schema validator as runtime; an open object alone does not require a
fixture. Reference-bearing schemas remain conservative and require an explicit
fixture, without remote schema resolution during this proof. Get actions still
require compatibility with arbitrary string IDs, including a missing-record
probe. These checks never rewrite the admitted schema or its assertions.
Assembly closes each module manifest again together with its authored
`contracts/fixtures.yaml`, so a fixture admitted at the contract task meets the
same proof at assembly. When a versioned mutation takes its record from a
generator-owned create or update in the same module, closure qualifies a
bare record ID and its matching timestamp under the declared `item` field.
This applies to setup calls and final inputs. A checkpoint keeps the original
worker output. The emitted companion contains the closed paths. Authored
responses, foreign modules and inherited manifests keep their own contracts.
The runtime validates every path exactly and never searches for missing fields.

Fixtures name exact actions and roles and supply bounded prerequisite calls
and parameter bindings. They do not grant permissions, change approved domain
requirements, define success criteria or introduce runtime services. Accepted
module request/response schemas and compiled auth grants remain authoritative.
Cross-module setup requires the relevant contract dependencies; full reference
closure occurs against the assembled bundle before any observer action runs.
The existing contained runtime observer consumes the file as declarative input
and retains independent CRUD, role and storage checks. Canonical
update/delete setup may bind declared fields of the observer's same
existing row for a required lifecycle transition; get/create/list/custom
setup cannot. Target identity remains fixed and preparation never counts
as the target's storage mutation. See
[stateful action inputs](../app/generated-app-functional-acceptance.md#runtime-smoke-gate)
for the supported bindings and evidence limits.

## Typed file generation

The Factory validates each worker response once against its output model.
Workers supply each decision or custom source file in one field. The typed
fields below replace the worker-authored `code_files` copies.

| Worker | Source | Factory output |
| --- | --- | --- |
| ConfigMiddleware | `module_contract` or `service_foundation_bundle.files` | Required module YAML, selected companion YAML or service source |
| Database | `database_files` | Approved data artifacts and additive migration JSON |
| Model | `model_files` | Module schemas not already supplied by the data contract |
| FrontendStub | `js_files`, `registration_barrel` | Authored UI files and optional `ui/index.js` |
| AdminRegistry | `admin_registry` | `admin/admin_registry.yaml` |
| RefinementHarness | `refinement_harness` | Harness YAML and declared local prompts, policies and tools |

Controller retains `code_files` for module API adapters. In
`app_backend_admin_surface` mode it returns an empty list and a typed
`app_backend_admin_config` (schema `mozaiks.admin.app_backend.v1`).
Both service files belong to one app-level `api_surface` task. The
Factory formats finite JSON values as Python literals and inserts the result
once into the version-controlled `templates/services/admin_config.py.j2`
under AppGenerator build context. The fixed `services/routes/admin.py`
route requires no interpolation. No app-provided template or Python expression
is evaluated. Module adapters cannot supply either admin file.

Use the existing YAML and JSON serializers for data. Preserve authored JS,
JSX, business logic and app-specific extensions. UI registration must compose
existing imports, pages, and pack contributions during refinement.
Task admission checks the rendered paths against the task's ownership before
saving. The internal `code_files` list still carries admitted files for
assembly, scoped repair, resume and download.

## Service Source Ownership

ServiceAgent emits each Python file once in `ServiceOutput.python_files`.
`ServiceOutput` has no model-authored `code_files` mirror. The canonical extractor
serializes the typed files into the internal `code_files` representation used by
task admission, assembly, repair persistence and export. File ownership, Python
validation and contained runtime acceptance still apply to those exact files.

On a business-services retry, the worker sees the rejected file metadata once
and the Python contents as multiline text. The candidate display is capped at
16,000 characters and marks truncation. Recovery retains the full typed
candidate, and the replacement passes the usual file ownership and Python checks.

The injected write-ownership inventory uses the same compiler decision as
materialization. It names code-owned CRUD methods to omit and protected app-wide
writes whose accepted input contracts require authored handler, service and repo
implementations. Approved role permissions remain compiler-owned for both.
An authored submission can therefore derive requester identity from `ctx.user_id`
without exposing that field as required form input. The service must enforce
ownership and allowed state transitions before persistence; role grants alone do
not enforce those business rules.

## Genesis App Lineage

A Genesis Build registers its first app bundle without an implementation parent.
The shared `artifact_version_id` can still identify an upstream design or
workflow bundle; it is not an app revision baseline outside revision mode.
Upstream dependencies remain in `canonical_inputs_version`, separate
from the app's version lineage. A carried `revision_source_artifact_version_id`
also cannot turn a non-revision build into an app revision.

For a full rebuild or conceptual replan requested against an app bundle, the
original request's `build_record_id` identifies the implementation parent until
the baseline loader pins one explicitly. Intermediate exports may advance
`artifact_version_id`. Assembly reads workspace-owned files from the verified
parent archive, while the newly generated workflow bundle remains a separate
input to the child app. The dependency graph loader and each agent's prompt
hook check this same implementation parent before attaching bounded graph
evidence. A workflow export cannot replace the app as the graph source.

This selection rule does not repair previously persisted lineage. Existing
records and their acceptance evidence remain unchanged.

## Workflow Inputs at Workspace Promotion

The terminal Factory build event also exports this exact app/workflow pair as
an immutable workspace ZIP under the configured generated-artifact root. Its
`artifacts.bundlePath` identifies the derived transport archive; the source
BuildRecord, download URL, original archives and canonical input references
remain unchanged. Ownership, complete build binding, validation, source
manifests and the exact workflow pin are checked before staging. Missing or
invalid pins fail completion rather than falling back to an app-only archive.

Publication uses a bounded, content-addressed, create-only archive outside the
active app. An exact retry reuses the same bytes; a mismatched existing file or
linked path fails without replacement. The local completion update compares
both the build ID and selected artifact version before reporting `review`.
This is generated output for review, not promotion, hosting authorization or
acceptance of a draft.

Studio promotion composes an accepted app with the exact
`canonical_inputs_version.workflow_bundle` it records. It reads the verified
app snapshot and the pinned workflow archive before writing the target. The
workflow must retain its owned AgentGenerator provenance and typed build
binding; historical superseded or stale pins remain usable, while failed,
archived, deleted, missing, or conflicting sources fail before installation.

The promoted workspace contains `app/` and sibling `workflows/`, including the
workflow registry. Binary assets retain their exact bytes. Canonical deployment
templates stay at the workspace root. The registered `bundle_path` names the
workspace root. The original app and workflow archives remain separate,
unchanged source artifacts.

A nonempty target must already match that exact composed workspace. Extra
files, empty workflow directories, different content, symlinks, and Windows
reparse points are rejected; promotion never mixes an older target into the
selected pair. Verified app-owned workflows outside the generated pack remain
part of the app snapshot, including when the generated partition is empty.
Files under a pinned pack root must match that pack exactly. Promotion does not
execute workflow tools, invoke a model, or grant hosting or provider authority.

## Implementation Baseline After Design Revision

`design_revision` can start from an owned DesignDocs artifact before the app has
an implementation. The existing AppGenerator baseline loader checks that saved
design's owner, target and registry against the server-owned refinement binding,
then queries the target's app-bundle family without filtering out failed or
retired records. Only a successful empty lookup establishes
`revision_first_generation`. This closed-writer boolean defaults to false and is
cleared and recomputed on hydration; caller/model input cannot set it.

With no app bundle, AppGenerator uses complete-plan coverage and the existing
greenfield generation instructions, as explicit full rebuilds do. The journey
remains a refinement: `build_mode`, the new build binding, the original design
request and upstream review inputs are unchanged. This does not approve or
inherit an earlier build's permission review. The first app bundle has no
implementation parent; its canonical design inputs remain separate lineage.

When a bundle exists, the loader selects the newest app-bundle record and
requires a passed, current or stale record with the exact owner and registry.
An ordinary stale record must also carry valid acceptance evidence naming that
exact record, principal, time and acceptance transition: invalidation can make an
unaccepted draft stale. Imported bundles retain their canonical accepted-source
registry receipt check. These checks also apply to every pinned baseline read.
The loader verifies the committed archive before pinning
`revision_source_artifact_version_id`. Later hydration rechecks that pinned
record rather than selecting a newer one or treating a changed upstream result
ID as implementation. Missing, foreign, failed, draft, retired or unreadable
records fail closed; they never authorize first generation or fallback to an
older bundle. Direct app-bundle revisions retain their existing selected-source
rules. Neither path changes routing, schema approval or runtime permissions.

For a feature revision confined to modules, data and schema pages, AppGenerator
can retain the accepted sign-in settings for privately owned data. It checks
the original compiled plan against the app manifest and validated auth contract
under the same owner and build registry. This applies to signed-in apps with
registration disabled and no named roles when the reviewed design also has no
role grants. A conflicting registration or role request goes back to plan
review. A revision scoped to authentication follows the regular auth plan.

Registration and export normally finish in the same tool invocation. If the
process stops after publishing the first draft bundle but before export finishes,
hydration sees that draft and refuses to reclassify the app as empty. Recovery
from that interruption is outside this first-generation admission path.

## Typed Intake Readiness

Guided intake returns `AppInterviewResult`: a short `agent_message` and an
`outcome` of `needs_input` or `ready`. `record_app_interview` validates that
declared output and the matching user-facing message. The runtime auto-tool
outcome contract writes the closed `interview_outcome` and
`interview_attempts` state, with at most ten attempts. Invalid tool results,
tool errors, and exhausted clarification attempts resolve to `blocked`.

The workflow graph sends `ready` to AppPlanAgent, `needs_input` to the user,
and `blocked` or an unmatched outcome to `workflow_failed`. A reply to a
clarification returns to InterviewAgent. Existing validation recovery retains
priority, and an explicit autonomous choice still routes directly to planning.
Readiness does not depend on an exact text marker or another approval after
the scope is already known. AppGenerator no longer declares `interview_complete`.
The interviewer preserves approved scope and asks only for missing blockers;
pack IDs and routing mechanics remain outside the user-facing message.

## Typed Page Data Sources

AppGenerator sections select `config.data_source: {module_id, action_id}` from
accepted module contracts. Planning hints carry the same typed `data_source`
separately from presentation-only `config_hint`. Submit/delete actions use their
own pair; navigation keeps its route `href`. Code emits the runtime
`/api/modules/{module_id}/{action_id}` into `api_endpoint` for reads and `href`
for mutations. Plan normalization removes `api_endpoint` and submit/delete
action `href` hints from section `config_hint` mappings, including nested
presentation hints. Navigation `href` values remain intact. DesignDocs supplies
presentation intent without endpoint URLs. Typed `data_source` references remain
authoritative; invalid references identify the page and section in feedback.
For a declarative `ActionButton`, each write belongs in an `actions[]` entry
with its own `data_source`. DesignDocs asks for a correction before approval
if a candidate puts the module reference on the button group itself.
Generated files remain subject to the existing binding and wiring checks for
endpoint strings and unresolved references. No module is guessed from a URL or
page name.

Before module output is published to dependent workers, code closes missing
`list_{collection_name}` and `get_{collection_name}` actions for owned entities
shown by list/detail pages or explicitly selected canonical read references.
Collection ownership comes from `data_contract`; existing actions keep their
contracts. A module with protected actions (permissions, entitlement gates, or internal exposure) requires an explicit read contract before construction can widen its action inventory. Summary/metric semantics still require an explicitly declared action.
Service generation implements every accepted action, and page generation selects
from that closed inventory. The same compilation runs in standalone save and
detached task execution, including nested sections and admin panels. Module-owned admin panels select from their owning module contract; page bundles may reference any supplied dependency module. Deleted modules and internal-only actions are excluded from HTTP binding inventories.

List actions use `page`, `page_size`, and `search`, returning `items` and `total`.
Repositories use the deterministically rendered collection policy described in
[the data contract](data-contract-and-revision-contract.md#runtime-ownership-and-generated-policy-preflight).
Wiring and runtime-quality validators remain the acceptance backstop.

## Page Output and Action Binding Acceptance

Assembly supplies the canonical `ui/lib/moduleApi.js` client before acceptance
and frontend build validation when the admitted app does not already provide
it. Export retains that validated client instead of adding it afterward.
Custom pages import its named `moduleAction` export; there is no default export.
With no `VITE_API_URL`, or an empty value, requests use the app's own origin and
the shell API proxy. An explicit absolute or origin-relative base is supported;
WebSocket URLs resolve against that same base. The template never defaults to
another local server on port 8000.

AppSchemaAgent receives accepted module actions with their declared input and
output schemas and entitlement gates. A metric's `value_key` selects a declared
output field. A table's `data_key` selects a declared array, and its columns
select fields declared on that array's items. These checks apply to client and
server pagination. Client tables also accept the canonical nullable array type
`["array", "null"]`, including an optional response field. An explicit
`data_key` that returns null or is absent renders no rows; it never selects a
different array from the response. Its columns still require declared row
properties. Server paging continues to require nonnullable, required rows and
totals. Declared `page`/`page_size` inputs and a required nonnullable integer
`total` identify the paged envelope even when its rows are nullable; client mode
cannot bypass the server requirements for that envelope. Optional or nullable
totals retain the existing noncanonical-envelope classification, which does not
establish a valid server paging contract.
Compilation fills canonical `items`/`total` list bindings
when the action contract determines them; it does not guess semantic metric
renames or invent row fields. Invalid selections identify the bound action and
list the valid fields so the page worker can revise them.

### Constructed bindings

The compiler rejects only genuine judgment gaps. Where the accepted contracts
determine the binding, `page_binding_construction` writes it and logs one
`[pages] <path>: constructed ...` line per change, in the task worker, the
standalone save tool and assembly alike (assembly re-materializes typed page
output, so it constructs from the same approved inputs):

- a metric `detail_key`/`trend_key` the bound action does not return is set to
  null; a metric whose own `id` exactly names a returned field reads that field;
- a create/edit `workflow` action that names no generated workflow is replaced
  by a modal form submitting the collection's one create-shaped or
  update-shaped mutation, when the bundle declares no workflows at all;
- the canonical update (`update_<entity>`) of a collection that a list table
  shows gets an Edit row action (with `selection: single`) and a modal form
  that submits the typed action with `{selected_row.<identifier>}` and
  `{form.<field>}` payload entries, gated or not. A single gated
  update-shaped mutation beside it gets its own row action and modal form,
  labelled with the mutation's name when the canonical Edit is also built
  (`open-<action>` and `<action>-modal` keep the two apart); two gated
  update-shaped mutations are the author's choice;
- the canonical create (`create_<entity>`) of that collection gets a
  `New <Entity>` toolbar action and a modal form submitting the create's
  fields, and the canonical delete (`delete_<entity>`) gets a Delete row
  action opening a confirmation dialog whose Delete button posts
  `{selected_row.<identifier>}` (Cancel closes it), gated or not. Only the
  canonical ids qualify, so a custom delete-shaped mutation such as an archive
  action is never presented as Delete. Internal and `admin_internal` actions
  get no entry point.

A write every plan includes is ungated and still needs its entry point, so
these constructions do not depend on `entitlement_gate`; notes name an
ungated write `shared action <module>/<action>` and a gated one
`gated action <module>/<action> (<gate>)`. When the page already holds a Modal
(at any depth, under any id) whose enabled Form submits the write, or whose
actions delete through it, the constructed opener opens that Modal instead of
adding a second one. A Modal that submits the write only from its footer
actions is not reused: footer actions carry no form state, so it collects no
input. Code builds its own modal form and the note names the footer-only
modal that stays unopened.

The collection is the approved data-contract collection whose canonical list
read the table binds; its identifier is the `search_by` field the canonical
get read looks up, else the record id its canonical create assigns
(`<entity>_id`, else `id`), else the field of a unique single-field index. Mutation shape candidates are the surface map's
`owned_mutations` together with the collection's canonical writes
(`create_<entity>`, `update_<entity>`, `delete_<entity>`, which code compiles
for a module-written collection whether or not the design repeats them), and
each action's declared input decides the shape: only a mutation whose inputs
are all declared collection fields is a record write, a create takes no
identifier, an update requires it plus other fields, a delete requires it
alone. A collection with no record identity at all still gets the create
replacement when exactly one record write exists; edit constructions need the
identifier and are refused. Two candidates of one shape, an input the form
primitive cannot render, an authored section already holding the constructed
modal id, an edit button in a table's empty state, or a missing data contract
leave the author's choice alone; every refusal is logged as
`[pages] <path>: not constructed ...` with its reason. Constructed openers
carry their own ids (`open-<action>`), so they never collide with an authored
action id. A constructed form's explicit `{form.<field>}` payload entries are
served by the page renderer with the coerced field value's own type, so a
number field reaches the action as a JSON number.

A reviewed management control for a `verified_teammate` collection places
Share on its app-owned page. It selects a row from that collection's list and
opens a form for the teammate's account ID. When both native operations are
approved and this is the only reviewed management control, the same table also
offers Revoke access. Separate explicit placements stay on their reviewed
routes. Paid actions require explicit placement and keep the subscription's
compiled gate. A page cannot introduce a native sharing action with no approved
placement. Every opener of a sharing dialog must carry a selected row from the
reviewed collection, including nested modal paths. Structured action references
and page roles determine placement. An ambiguous or hidden list requires page
repair. The runtime checks ownership for both actions and verifies the
recipient's tenancy before granting access.

### Rejection and pack-owned outputs

A rejection closes every page in the task before it is raised: unresolved
references, binding errors, plan identity and page-schema errors of every page
travel in one message, so the worker's one bounded correction (and the
standalone save tool's caller) sees them all. A page whose bindings were
rejected keeps its compiled form and still gets the structural corrections and
the page-schema check, so its schema errors join the same rejection. A
page-schema diagnostic names the location (including `.config` for a
section's configuration), the section's registered primitive and plain id, the
offending field, and what the contract allows: the accepted fields for an
unknown key, the allowed values for a literal, the rule text for a contract
rule. It never echoes a rejected value.

Model-authored Python that ships as written is compiled before any code
parses or rewrites it: every `.py` file in the worker's file lanes
(`code_files`, `python_files`, `model_files`, `database_files`,
`service_foundation_bundle.files`) that is not pack-owned, that the task owns
when its batch requires owned paths, and that no renderer replaced. A copy
code renders over keeps its renderer's rule (a model `policy.py` is rejected
as model-authored policy source, a model `schemas.py` or
`account_data_handler.py` is replaced), and a file the task does not own gets
the ownership message. A file that does not compile, which includes `return`
or `await` outside a function and source too deeply nested to compile, rejects
the output with one diagnostic per file, `<path>:<line>: <message>` followed by
the offending line (quoted up to 200 characters), and the candidate is kept,
so the rejection is recoverable like any other and batch recovery gives the
worker its one bounded correction. The code that splices canonical functions
into model files, prunes repositories and normalizes emit literals edits lines
by the numbers `ast` reports, so it splits source only at `\n`, `\r\n` and
`\r`. Spliced methods take the indentation of the class body they join, and a
one-line class body is moved onto its own line first. Those cleanups never turn
a parseable model file into one that does not parse; a canonical rendering
that does not parse is a builder defect (`RenderedPythonError`) naming the
path, line and rendered snippet. A task failure that is not a rejection is `execution_failed`:
it keeps the candidate as `rejected_output` when there is one and is logged at
ERROR with the task, chat and traceback (`TASK_OUTPUT_PROCESSING_FAILED` while
processing an output, `TASK_EXECUTION_FAILED` otherwise). It is not reclassified
as a repairable output error.

For Python content, JSON escapes real source newlines once. A literal \n at a
statement boundary in the decoded source is rejected with a path, line, and
encoding hint. The bounded task recovery returns the correction to the
original file-owning worker. Source content is never globally unescaped, so
valid escapes inside Python strings stay intact.

When revising an existing custom action, the module-contract worker receives
its accepted action declaration from the verified source bundle. The prompt
names required nullable response members and gives their typed property flags.
A nullable value and an omitted response key are different API contracts.

The service worker receives the handler names and bounded implementation
excerpts for custom actions retained from the selected source. When it owns
the handler or base handler, task admission checks the compiled module against
its current action declarations, including methods inherited from a base class.

The approved business-services task keeps the final backend inventory in
`owned_paths`. At AG2 dispatch, Factory moves each canonical module
`backend/policy.py` from the worker's `owned_paths` into its
`factory_rendered_paths`. The same split reaches the system context and
the task message. Factory renders the policy from the data contract and
checks the completed output against the full approved inventory.
Admission rejects a worker-authored policy that differs from the renderer.

`config/subscriptions.yaml` is never model work either. Assembly writes it
from the approved subscription contract (`materialize_app_config_contracts`,
reading `subscription_contract` or its artifact fallback) and omits it when no
contract is required. There is no `subscription_config` task type and no
ConfigMiddleware mode for it; plan review and the plan cache release the path
from any task that lists it (`release_subscriptions_config`) and drop a task left
empty. `AppBuildPlan.monetization_provider` is validated against the approved
contract's `contract_required`, not against a planned task. The
provider selection is `mozaiks_pay` or `entitlement_dispatch` when required,
and JSON `null` otherwise. Both the plan and its nested monetization decision
use this nullable enum; strings such as `"null"`, `"none"`, and `"free"` are
invalid provider selections. Optional page-layout/page-type hints, image
variants, and asset aspects likewise use JSON `null` for absence while keeping
their declared non-null choices. JSON-schema type discriminators retain the
literal `"null"` type name.

The file's `assignment_store` is constructed by code (`subscription_assignment_store`): the
runtime `SubscriptionAssignmentStoreDef` defaults, including `active_statuses`
`[active, pending, trialing]`, with `data_alias: billing.subscriptions` and
`user_id_field: user_id`, which both assignment writers key on. The designer does
not author it.

Pack-owned outputs are never model work. Every path a selected pack declares in
`required_outputs` with `owner: templates`, and every `owner: workspace` path
the pack ships a template for in a genesis build, is written from the pack's
templates (`pack_owned_outputs`, resolved from the pack source or the projected
operator contracts). Plan review releases those paths from every task and drops
a task left with nothing to build, so it never synthesizes a facade task trio
for a template module; `page_bundle` owns only the pages no pack ships, and its
message names the pack-provided pages. A worker's, repairer's or earlier
assembly's copy of a pack-owned path is discarded with a
`PACK_OWNED_OUTPUT_DISCARDED` log line instead of validated. Outside genesis an
`owner: workspace` path is the app's own code, and its copy comes only from
verified source: the bound verified revision source (through the existing
refinement binding, including an explicit `full_rebuild` or
`conceptual_replan` that skips hydration), else the admitted genesis copy in
`generated_files`, else the starter template, used only when no app copy exists
(genesis, a newly selected pack, or a rebuild with no bound source). A repair
overlay copy or a `deleted_files` tombstone never changes it: assembly and
`admitted_app_file_map` exclude one with a `WORKSPACE_PACK_OUTPUT_EXCLUDED`
warning, and `save_generated_code` rejects a candidate that changes or deletes
one (identical bytes are not a change) through `validate_repair_candidate`,
with a `WORKSPACE_PACK_OUTPUT_CHANGE_UNSUPPORTED` diagnostic, whether or not a
repair is active.
Output for the path from a task that is not a current plan task owning it is
raw history: it is ignored with a `WORKSPACE_PACK_OUTPUT_IGNORED` warning. When a
current plan task owns the path and its output differs from the retained copy,
assembly fails with `WORKSPACE_PACK_OUTPUT_CHANGE_UNSUPPORTED`. AppGenerator
cannot admit that change, and reporting success while dropping it would hide
that it never shipped. The diagnostic names the missing capability
(`authorized_backend_refinement`: a Studio selected-file patch refinement of
that path) and carries a `block_reason`, so bounded repair does not try to
admit the change either. Pages bind facade
actions against the template module contract, the one assembly applies.
Assembly takes pack-owned files only from the templates and never re-derives a
template page; it runs `pack_template_page_errors` on each template page (page
schema and action closure, the approved route, metric and table bindings
against the assembled module contracts, workflow references), and a failure
names the pack and the directory its templates came from, because no task can
repair it. CI runs every shipped pack's templates through the same function, and
every `owner: templates` output must ship a template. An acceptance diagnostic
for an unreachable gated action is attributed to the authored page that reads
the action's module, never to `ui/route_manifest.json` or a template page, so
the page owner can repair it; with no authored page at all it is recorded
unowned rather than dropped. An unreachable canonical write
(`wiring_unreachable_canonical_write`) is attributed to the authored page that
lists its collection. When only a template page lists it, the diagnostic is
attributed the way a gated action's is.

Canonical list/get response schemas declare the collection fields their existing
read implementations project. This enriches the response declaration without
changing persistence or the data contract. Managed pack templates replace their
page and module artifacts together before final page compilation, so acceptance
checks the actual emitted contracts. Worker inventories still come from their
accepted prerequisite outputs.

### Shared UI composition

When selected packs contribute UI, `assemble_app_tasks` composes their verified
declarations with admitted app output through `ui_registry_composition`.
`ui/index.js` and `ui/route_manifest.json` are shared composition outputs;
exclusive pack filtering must retain authored declarations for these two paths.
The existing `CustomRouteBundle` materializer and `FrontendStubOutput` remain
the producers. There is no second runtime registry, and component source files
are not rewritten by composition.

If a typed custom bundle also contains an exclusive pack-owned page, the
existing materializer derives its shared registry and routes before the filter
removes that page implementation. Other app page bytes and
`registration_barrel` declarations remain unchanged; verified templates supply
the exclusive file. Retaining declarations does not authorize a competing app
claim over a pack route or registration: the composition checks below still
reject conflicts.

The existing JavaScript parser admits local default/named imports (including
aliases), named re-exports, and literal `registerComponent` calls in the exported
`register` function. Registration `description`, `core`, and `override` options
retain their literal values. Imports must resolve and expose the requested
export. Dynamic calls/options, side effects, missing exports, and unsupported
barrel statements fail instead of being evaluated or concatenated.
Component forwarding must name its default or named export explicitly;
namespace objects and export-star forwarding are not component bindings.

Separate active owners cannot declare the same component key, route id, route
path, or barrel export, even with identical declarations. A unique explicit
component `override: true` may replace a conflicting registration; it does not
override a route collision. Repeated declarations from the same owner and exact
copies in prior admitted assembly snapshots are idempotent. Saved snapshots
are fallback declarations: an admitted app revision supersedes its
saved route metadata and ordering. Exact unchanged entries carried from that
verified prior archive do not claim a second active owner, including retained
pack entries. Current accumulated output cannot grant this carryover. A title
or other metadata update retains prior relative positions; explicit order or
authored sequence changes replace the affected ordering constraints.
Current task/task and task/pack collisions still fail; a pack alone cannot
replace a conflicting saved app route. Repeated local import bindings also fail.
Contribution discovery order does not affect output. Each manifest's authored array sequence
is preserved, explicit root and navigation `order` values remain intact, and
incompatible sequences fail. Route metadata, auth and Ask references survive
unchanged and still pass their existing acceptance gates.
Final planned-page validation admits additional pack routes only when their
complete entries match the verified resolver output; worker admission cannot
grant that authority or invent an extra route.

The accumulated `code_files` repair overlay is the newest admitted app layer,
as it is in the merge without a pack and in `admitted_app_file_map`. For each
component key, barrel export, route id and manifest metadata key it declares,
it replaces the saved-snapshot and task declarations, and its relative route
order replaces theirs for those route ids. A patched task declaration keeps its
owner, so task/task and task/pack collisions still fail. The overlay never
patches a pack declaration: a differing overlay route fails as a conflict, and a
differing registration wins only through the unique explicit `override: true`
contract above. In a revision a current task takes only the overlay values
that differ from the verified revision baseline: component keys, barrel
exports, route ids, manifest metadata, and the relative order when the
overlay's order differs from the baseline's. An overlay value equal to the
baseline, such as a full-root copy an earlier repair or the auth scaffold saved,
still replaces older saved-snapshot values. It cannot revert a task's approved
revision change or make competing task or pack declarations look carried. The
exception is a root an admitted repair of that task saved: a responded repair
records its `saved_paths` in `bundle_repair_result`, and such an overlay copy
is newer than the task's output, so it supersedes that task even where it
restates the baseline (`overlay_supersedes` on the task's contribution).
Genesis has no baseline, so there every overlay value supersedes.

Composition is additive. A carried declaration that a current task omits stays,
so a partial root never removes a page. Removal is explicit: composition resolves
imports against the final file set without admitted `deleted_files` tombstones.
Admitted deletions are newer than task output. Any app registration (saved
snapshot, repair overlay or current task) whose import names only a deleted
file is dropped, and so are the app routes to a component left unregistered.
The drop is logged with the components, routes and owners. The remaining routes
keep their relative positions. A task that writes the deleted file itself and
still registers it is current page work: an admitted `ui/index.js` that no
longer registers that file supersedes it, and otherwise assembly fails with a
`ui/index.js:` diagnostic naming the task. A planned page that loses its route
this way still fails the planned-page route check. Pack declarations never
drop. A pack registration of a deleted file, or an app registration of a file
that is absent without an admitted deletion, fails with the existing explicit
error. Pack-owned template paths are never tombstoned.

Pack provenance identifies contributors to the composed roots
(`data/contract.json`, `ui/index.js`, `ui/route_manifest.json`) under
`composed_outputs`; they are never listed as exact template-owned final files.
The resolver holds them back for every caller, and a pack that contributes only
composed roots still has a provenance entry. The bundle scanner rejects
provenance that lists a shared root in a pack's `materialized_owned_files`
(written before composition) and asks for a reassembly, which rewrites the
provenance. Other pack implementation files retain their existing template
ownership.

### Workflow and action reachability

Page workflow actions must resolve to workflows in the supplied workflow bundle
or its artifact-backed integration metadata. A proposed workflow name alone
cannot authorize a button. CRUD actions use typed module references, including
submit actions in create/edit forms, instead of invented workflow names.

Every gated HTTP action must be reachable from a page
(`wiring_unreachable_gated_action`). So must the canonical create, update and
delete of every collection a page's DataTable or ResourceTable lists through
its canonical list read, gated or not (`wiring_unreachable_canonical_write`,
read against the bundle's `data/contract.json`). Each such failure is one
message naming the action, the page or pages that list the collection, and
the entry point to add. An action the gated check already reports is not
repeated. Internal and `admin_internal` actions remain outside both
requirements, and other ungated unused actions remain advisory.
These checks cover declarative app pages under `ui/pages/` and run through the
existing wiring acceptance gate and page repair
path; they do not introduce a new runtime dispatcher or authorization policy.

### Server Table Query Acceptance

Table queries close against the actual generated module action contract during
producer admission, pack-template validation, and the existing `validate_wiring`
acceptance gate. An action that declares integer `page`/`page_size`, a selected
row array, and a required integer `total` envelope cannot bind a client-paged
table or ResourceTable: those controls can only operate on fully loaded rows.
This check reads typed contracts, not action names or descriptions.
Action names in a plan alone are insufficient. The action declares integer
`page` and `page_size`, string `search`, and accepts the table's initial and
next-page query, including empty search and a representative nonempty query when
search is enabled. Extra required inputs cannot be supplied
by this fixed query contract. Internal-only actions are not browser endpoints.

The module contract task enforces the same query on the actions the approved
plan shows in a table. When an AppBuildPlan page's `sections_hint` binds a
DataTable or ResourceTable to an action that takes integer `page` and
`page_size` and returns a required row array beside a required integer
`total`, that action must also declare string `search`. Otherwise the task
output is refused, naming the input. The rule is `planned_table_bindings` and
`paged_read_query_error` in
`mozaiksai/core/workflow/generator_support/page_data_bindings.py`, applied by
`close_module_actions`. The page task cannot change a module contract, so a
missing `search` found only at page review could not be repaired. Actions no
planned table shows, and envelopes that do not oblige server paging, are not
affected. The rule checks only the plan's explicit `sections_hint` bindings; a
table bound later is still checked at page review.

`data_key` and `total_key` resolve through required inline object properties to
an array of explicitly typed objects and an integer respectively. Schema references are not supported in this
bounded binding contract and are never fetched. Missing or incompatible bindings
fail the existing wiring check; they do not create another routing or retry
system. Client-paged tables bound to fully loaded responses retain their input
contract and also check declared output fields. All query errors are reported
before dependent page artifacts are accepted. At runtime,
the data-fetch owner separately validates actual rows and counts; declaration
closure does not prove that generated backend behavior implements the query.

A `ui.datatable.refresh` action names a bound same-page table in
`payload.component_id`. It reloads the existing query; other payload fields do
not configure filters or sorting and fail generated-page admission. The same
checks run for nested sections and final wiring.

The fixed declarative server query sends `page`, `page_size`, and `search`.
Arbitrary category/status controls and differently named query fields require
an approved `custom_react_page` when shipped declarative controls cannot express
them. The existing `custom_route_bundle` keeps the exact route/component binding;
its React component owns local query state and calls declared actions through
`moduleAction`. It must preserve paging, totals, errors, and backend authority.
An approved declarative surface is revised through the existing design/plan
review path before changing realization. No filter aliases, hidden refresh
query interpretation, or new routing subsystem is introduced.

**Status:** Canonical contract
**Purpose:** Define exactly how AppGenerator turns persistent UI intent into bundle artifacts.

---

## File Creation and Formats

DesignDocs completes the monetization page inventory before subscription design.
For a greenfield build with `monetization_enabled: true` and an approved concept
recording both `monetized: true` and `subscription_contract_likely: true`, its
save boundary materializes the MozaiksPay pack's facade pages from
`factory_app/build_context/mozaikspay/contract.yaml`: Pricing at `/pricing`,
Billing at `/billing`, and Usage at `/usage`. Each has the app-owned
`billing_portal` facade as its primary `surface_map` owner. A design already on
the same route keeps its name and contents without duplication. App-owned
product pages still require design judgment; the model need not reproduce
pack-declared pages before saving.

`ExperienceSpec` requires a layout, intent, and nonempty primitive sections, so
name and route alone are insufficient. Materialized pages use the pack's
full-width layout, intent derived from the facade's declared actions, and one
`PageHeader` section whose title is the declared page name. This is the minimum
valid design scaffold for the page-bundle/AppSchema path. Final assembly applies
the pack's existing page templates, which own the complete facade UI.

Other enabled monetization still requires DesignDocs to author `/pricing` with
one primary surface owner. Disabled monetization adds no facade pages, and
brownfield/revision scope remains authoritative.

Subscription page requirements refine the approved inventory rather than add
routes. AppGenerator's exact name/route equality check remains unchanged.
Pricing reads the local `config/subscriptions.yaml` catalog through the existing
public-readonly `billing_portal.list_plans` facade action. The facade delegates
checkout to the managed provider; `/api/me/usage` and token endpoints supply
runtime usage and balances, not the app's public plan catalog. No additional
billing module or platform catalog endpoint is needed.

Subscription action gates follow a closed feature inventory. Before subscription
design, the factory injects feature IDs for approved app-owned mutations, custom
reads, and canonical writes. Feature IDs are
`module.<module_id>.<action_id>`. Workflow features are excluded until workflow
launch enforces plan grants (#770). The designer chooses each plan's `included_features` from
that inventory and may set `usage_limits[].feature_id` to a selected feature.
It does not author capability IDs or action gates. The compiler derives stable
`feature.<feature_id>` capability IDs (normalizing each ID segment to lowercase
snake case when needed), runtime `plans[].capabilities`, and
`module_contract_updates` only for features absent from at least one plan. An
action shared by every plan has no entitlement gate, including after a plan is
cancelled. It records `selected_features_by_plan` in the
persisted contract. Unknown selections return one revision message with the
valid IDs and the option to remove the feature from the plan.
The designer still declares metering intent in
`metering_declarations` when applicable. Generated add-ons may select an
inventory `required_feature`; code derives the runtime `required_capability`.

Canonical collection list/get reads and managed-pack facade actions are never
selectable gate targets. A limited Free plan that promises core task management
selects approved create/update/delete features and sets a limit on task creation;
a Pro plan may add an approved custom read such as `summarize_tasks`.
Usage limits are display-only until quota enforcement is implemented (#770).

AppGenerator preserves approved module surface IDs as module IDs and stamps `module.id`
from the approved module path when the file writer drifts. After merging generated
files and managed templates, assembly writes the approved `entitlement_gate`
values into `actions[]`, replacing conflicting model-written values and clearing
unmapped gates on approved modules. Missing module/action implementations require
repair; assembly does not invent their behavior. Subscription configuration and
derived gate mappings remain authoritative across real immutable context reads. The
bundle scanner also verifies that every derived `feature.module.*` grant resolves
to the matching module action entitlement gate.

Agents return structured JSON responses. This transport format does not determine
the format of generated files. App schemas, module contracts, and build plans
feed the existing deterministic materializers; bounded implementation tasks
provide Python/React source through `CodeFile` entries. Assembly combines those
outputs with explicitly declared capability-pack templates.

The existing task-batch attempt budget includes deterministic materialization and
file-ownership validation. Invalid worker output is not merged. AppGenerator
retains the first output rejection for one Factory-authorized correction through
the same AG2 batch, within the original four-call ceiling. Dependencies continue
to drain when a prerequisite fails. Successful outputs and original failure
history remain authoritative; assembly writes a separate summary. Eligible
prerequisites and blocked descendants resume without replaying successful tasks.
Missing evidence, stale inputs, and uncertain interrupted attempts block automatic dispatch.
See [ADR 0011](../../adr/0011-factory-bounded-task-recovery.md).

AppPlanAgent clears stale plan/task state before validating a replacement.
For a feature revision that preserves a verified login policy, its first model
request includes the accepted sign-in strategy, mode and empty role list.
When the selected app already uses brokered OIDC and the proposed mode is
null, Factory keeps its verified strategy and provider for either role-free
sign-in label. Explicit provider, signup and role changes still require the
corresponding reviewed scope.
The file-contract prompt names the reviewed result module's schema and migration
owners and identifies the business-services owner of per-user account handlers.
Completed or partial batches advance to assembly; successfully assembled partial
batches go directly to validation for completeness diagnostics. A materializer
or assembly contract failure stops the pipeline and records its exception type
and message in the tool outcome and `app_assembly_error`. The previous
`generated_files` snapshot remains intact. Failed assembly cannot validate or
export that stale snapshot. Attributable failures use the owning task's existing
bounded repair policy, and partial batches retain their bounded task recovery.
After a repair changes the inputs, assembly must succeed before validation.
Unattributable failures and exhausted repairs terminate with `workflow_failed`
and preserve the real cause; user replies cannot retry unchanged assembly inputs.
A bounded repair changes only its allowed paths and cannot break what accepted
pages outside them bind. When a candidate changes a `module.yaml`,
`validate_repair_candidate` checks every accepted page outside the repair's
paths against the module contracts before and after the candidate. The checks
cover table and metric fields, server-query inputs, and the actions the page
reads or posts to, using the wiring gate's own checks. Each data-bound section
is checked on its own. A data or query check that the section passed before and
fails after, or a bound action the candidate removes, rejects the candidate
whole. A section that already failed a check stays with its page owner, whose
repair sees every failure. Those checks can stop at a section's first problem,
so a repair that fixes one of them is not blamed for the next one shown. The
task's one retry names each broken binding and its valid fields, so a contract
repair cannot spend a page task's repair.
Auth scaffolding uses an assembled
`app.json` when present. A rejected or empty plan cannot fall through to standalone
page generation.

Task-local `context_variables` belong to individual `AppBuildPlan.build_tasks[]`
entries, not to `AppBuildPlan` itself. The structured-output boundary rejects
unknown plan-level fields before plan review.

DesignDocs supplies the typed surface map and experience specification.
The save tool renders the UI YAML and a single Surface Realization Map in
the backend document. Keep bespoke design prose and code samples outside
the map section. An incomplete code fence goes back for correction.

AppPlanAgent keeps the full approved page inventory. The file contract hook
lists the routes supplied by selected pack templates separately from the exact
paths an app worker owns. A route such as `/pricing` stays open to app authoring
when no selected pack supplies its path. The manifest still covers all pages.

For a first plan with only module or UI surfaces and no workflow evidence,
the hook omits the workflow examples. Workflow surfaces, source references,
retained plans and uncertain surface maps keep the catalog. This choice only
affects prompt guidance. DesignDocs owns the approved scope.

Before the other planner hooks run, `scope_plan_instructions` checks the
server's build binding, build mode and workflow sequence on every call.
It selects named sections from AppPlanAgent's registered YAML prompt.

| Planning context | Guidance retained |
| --- | --- |
| First build of a new app | General planning rules |
| First overlay or migration of an existing app | General rules and adoption boundaries, including read-only files |
| Confirmed revision of a generated app | General rules and revision instructions, including carry-forward decisions |
| Revision of an adopted app, uncertain mode or conflicting evidence | All three sections |

Discovery can supply a current app version on the first import. The planner
still requires the matching adoption path and sequence and checks for prior
work before omitting revision guidance. A brownfield discovery summary
takes precedence over the default new-app classification when deciding
whether to keep adoption guidance. An unrecognized base prompt passes
through unchanged. The hook never searches the brief for section headings.
Approved inputs, custom React pages, app-owned code, pack ownership and
the output schema remain available under the same contracts.

AppPlanAgent sees each task contract's owner, purpose and complete output
paths, including optional React, integration and backend files. In
`factory_app/build_context/AppGenerator/file_contracts.yaml`, a task can
select the rules needed for planning with `planning_constraints`. Use YAML
aliases to reference its own `hard_constraints` in order. Include rules that
change scope, ownership, permissions, dependencies or acceptance. For example,
the planner needs to know when a custom route is required. The page worker
also needs the implementation details for handling a failed action.

Workers receive the complete rules. A contract without a usable selection
keeps all its rules in the planner prompt too. The approved design and
interview corrections guide presentation choices. Subscription terms come
from the approved contract. Category examples cannot authorize new features
or prices.

AppPlanAgent chooses each task's type, scope, dependencies and instructions.
The strict planner output omits `initial_agent`. Plan review derives the worker
from the canonical task-type mapping in `app_build_plan.py` before dispatch.
Saved plans and batch rows still carry the worker. Re-review rejects a
conflicting worker and retains the reviewed page context and dependency edges.

The workflow-owned `review_app_build_plan` tool validates the strict AppBuildPlan
model, registered pack origins, approved app-owned module identities, page
inventory, and complete genesis task ownership. Capability sources use the
build-context registry vocabulary plus `host_universal` for built-in host
surfaces. A product category is not a registered managed service.
Before repairs or capability-ID checks, every capability and task must reference
an approved surface. The inventory comes from `design_surface_map` and trusted
selected `capability_packs` provider/facade descriptors, never the proposed plan
or a descriptive catalog. Selected managed providers retain the surface IDs used
by existing materializers: the pack ID, its declared `surface_id`, and
`{pack_id}_managed`. Facades use their declared module IDs. An aggregate
page task may use the structural scope `page_bundle` with type `page_bundle`,
kind `ui_only`, and a null capability ID when approved ExperienceSpec pages
exist. This scope never authorizes a capability or module task.
A `persistence_contract` task that serializes only the approved `data/contract.json`
uses `DatabaseAgent`, structural surface `data_contract`, kind `module`, and a
null capability ID. Before surface validation, review assigns that identity from
the exact artifact ownership when its proposed surface is unapproved and its
capability label resolves to no declared, selected, or available capability.
It preserves the task ID, dependency edges, approved data, and all actual
capabilities. Extra paths, missing approved data, another worker, or a real
capability association cannot use this correction to gain approval. Additive
migrations remain separate capability-owned `data_migrations` tasks.

On an initial build, the task batch can serialize that one approved file
locally. Eligibility requires a matching reviewed task and owner-bound
DesignDocs version, approved data and verified pack choices. The normal
admission, evidence, checkpoint and recovery rules still apply. Revisions,
migrations and custom assignments keep their worker path. Local completion
does not imply a model-free build. Never resume an in-flight batch against
changed workflow definitions.

An approved `ui_only` surface also retains its realization kind when its ID is
reused by a proposed capability or task. Naming that surface does not authorize
backend module work. A task on that surface may own only approved page artifacts
and the exact page-bundle theme, shell, or asset config files. A capability on
that surface, or a task's capability ID there, must name a pack selected by the
trusted build context whose registered source is not `generated_module`. A
selected pack descriptor carries its identity and registered source, not a
surface binding, so selection is the registration: review compares the pack ID
only and then sets the registered `capability_source` on the plan's entry.
Category hints alone grant nothing. Review checks the raw typed plan before path
or identity repair, so a backend path or glob cannot be dropped and then
admitted. A page task that owns only approved page artifacts under the UI-only
surface's ID with another kind is a label slip: review sets the kind to
`ui_only` instead of rejecting the plan. Rejection returns guidance to retain
the approved browser behavior in `page_bundle` work and names the rejected
capability's source. It does not silently remove requirements or create a
provider for them.
An app with only UI behavior and no selected provider can keep
`capability_packs: []`; its page task uses a null capability ID. DesignDocs
`source_capability_packs` values are descriptive category hints, not provider
bindings. The existing data-contract serializer remains required when the
approved data contract calls for it; UI-only scope does not authorize new
persistent entities. Unsupported page behavior needs an upstream contract
repair rather than an invented module or provider.

What a page task owns determines that scope. Before the surface check, a
`page_bundle` task with a null capability ID that owns at least one path, every
one an approved page artifact (an approved page file or `app.json`), is labelled
`page_bundle` with kind `ui_only` when its surface_id is not an approved surface,
or when it is `page_bundle` with another kind. A live planner named one task per
page after the page and resubmitted the rejected plan unchanged until its
attempts ran out. A task under an approved surface keeps its label; a task that
owns nothing, owns anything else, or carries a capability ID keeps the check.
Any other unapproved surface rejects the plan without dropping or relabeling work. The
normal `app_plan_feedback` revision loop names each surface and instructs the
planner to remove its capability and tasks. Authentication feedback also states
that auth is platform-provided and needs no generated module.
The planner receives exact case-sensitive page paths projected from the approved
ExperienceSpec through the materializer's existing page-stem helper. Display
names do not become filenames: `Books` at `/books` owns `ui/pages/books.yaml`.
Review constructs omitted genesis page and module tasks even when the proposed
task list is empty. Construction and validation share required page/module path
computations, including route-derived casing. Existing correct ownership is
preserved; missing required paths are filled and conflicting non-page owners
still fail. Tasks of the same type for the same capability and surface that
share an owned file are one unit of work split by the planner (for example one
business_services task per action, each owning the module's service.py): review
merges them into the first one in plan order, unions their owned paths,
criteria and instructions (the first task wins any conflicting field), and
renames absorbed ids in depends_on, generation_order,
carry_forward_decisions and integration_needs. Ownership another step settles
is not a reason to merge: app.json, config/subscriptions.yaml, a selected pack's
outputs and facade module, and page_bundle work. Tasks of different types
sharing a file still fail, and a split that repeats or reuses a task_id, has a
blank id, or would close a dependency cycle is left to those checks.
Selected pack inventory is resolved before coverage construction.
Canonical worker mapping and selected subscription, refinement, and split-admin
task file requirements are also shared with validation. Explicit approved action
names reach module workers. Module materialization constructs canonical reads and, for module-written collections, canonical create/update/delete actions with their implementations and schemas from declared collection ownership and typed list/detail intent. The generated record id is the declared `<entity>_id` field (else `id`, else `_id`); `search_by` is only the get lookup: a unique field such as `email` is never replaced by a generated id, and DesignDocs save clears a `search_by` no unique index keys (see the data contract revision contract). Canonical get falls back to the record id canonical create assigns, the same key update and delete address; a collection without canonical create falls back to Mongo `_id`, the only key every record carries. Read schemas and responses retain a string `_id` when either generated identity or get lookup needs it. Runtime acceptance checks get using the stored lookup value and mutation using the generated identity; these values may differ.
Subscription providers must be explicit or already selected, and facade/client
dependencies follow registered bindings rather than task prose.
Section hints bind only to actions that exist. A `sections_hint[].data_source`
outside the approved action inventory (`all_module_actions`: approved
mutations, custom reads, code-built canonical reads and writes, selected facade
actions) is removed by code rather than rejected; the section keeps its
primitive, intent and title, and the page_bundle task owning the page is told
which binding was removed and which actions its module declares. No action is
constructed to satisfy a hint. A provider pair is checked at the facade its
registered route rebinds it to, and a page a selected pack writes keeps the
bindings its template fixes. Without an approved `design_surface_map` the
inventory is open and nothing is removed. Page compilation enforces the same
inventory; its unknown module/action error lists the valid action ids, or the
valid module ids when the module itself is unknown.
See the [construction requirement inventory](app-build-plan-construction.md) for
the construction/judgment boundary and downstream requirements.
The existing plan cache preserves all typed plan fields. Frozen context values
are detached before catalog lookup and validation.

Plan review follows the Factory quality-gate pattern: deterministic tool state
routes an invalid plan back to AppPlanAgent, with at most three total attempts.
Exhaustion leaves the plan unready and the worker queue empty, then terminates
as a workflow failure. Graph outcome operations remain separate from task-batch
triggers; this gate does not change that runtime contract. Scoped revision and
brownfield plans do not have to regenerate the entire genesis inventory.

UI review follows the same authorized tool boundary. After validated
`AppUIQualityReviewRequest` output, the `review_ui_quality` auto tool audits
the artifacts persisted by `save_app_schema` and commits `app_ui_quality_status`
before the AG2 packet selects the next speaker. One invocation spends at most
one revision attempt. `passed` routes to AdminRegistryAgent, `needs_revision`
to AppSchemaAgent, and `blocked` to the user. An unset status still fails with
`no_transition_matched`; prompt middleware does not write this closed-writer
quality state or recover schema artifacts from chat history.

Partial revisions preload the text files from the selected target-owned app-bundle
archive into `generated_files`. The Factory reader verifies the committed archive
digest and canonical root. It rejects Windows-unsafe names and case-insensitive
path collisions before materialization; foreign ownership, retired records,
missing content, and incomplete loading fail rather than producing a partial
baseline. Binary assets and SVGs remain in the immutable source archive,
outside AG2 context.
Coding-worker refinement archives use the same canonical top-level bundle folder
recorded by `bundle_name`; the verifier does not reinterpret older rootless ZIPs.
Pre-fix local drafts need a new canonical build before preview or revision.
Security readiness may explicitly read SVG text for its secret scan. Assembly
rechecks the baseline, then applies schema/task outputs, accumulated repairs,
and explicit deletions in that order. Task outputs are read only from the task
batch's result map: each key other than `_meta` and `_failed` must be a task id
of the approved plan (`build_tasks`, or the batch's `app_task_batch_items`
projection of them). Any other key, including the obsolete wrappers that
nested the map under `task_results`, `results` or `tasks`, fails assembly
with a diagnostic that asks for the batch to be rerun. Finalization rechecks the selected record,
owner, and archive digest before carrying forward unchanged binary bytes into
the ZIP and file manifest. Acceptance records the source BuildRecord ID and
every retained opaque path, byte count, and SHA-256 digest. It also binds the
current `deleted_files` tombstones to the snapshot digest. A text output at an
opaque path or a deletion of one blocks acceptance: the current task inventory
does not grant binary asset deletion. The source ID stays fixed when the newly
registered result replaces `artifact_version_id` in the workflow context.
Finalization and GitHub export reread that source and compare the opaque
manifest to accepted evidence before writing or contacting a provider. A stale
selected version is allowed as revision input because invalidation marks the old
version stale; it is not thereby accepted or promoted. Explicit conceptual
replans and full rebuilds retain their separate carry-forward policy and do not
copy the old implementation wholesale. The reader bounds archive size, file
count, and individual file size; a source exceeding these limits blocks the
revision rather than silently dropping files.
Auth scaffolding remains deterministic Factory materialization outside build tasks.
Prompt guidance that tells an author the app has no sign-in
(`app_has_no_sign_in_for_context`) is given only when the approved plan's strategy,
roles and `auth_mode`, the owned collections and the reviewed roles all agree, and
never when a reusable pack is selected; the write compiler still refuses an
anonymous `api_surface` on a canonical write in every app.
`validate_app_bundle_from_request` invokes `save_auth_scaffold` before every
acceptance check, including user-reply and repair re-entry. It uses the admitted
`app.json` and route manifest, including accepted repairs, and idempotently adds
`config/auth.yaml`, the shared OIDC facade, and public auth routes when
`authRequired` is true. The standalone bundle acceptance gate still rejects a
missing or invalid required auth contract. Only a passed complete-bundle
validation advances to DownloadAgent.
The validation request retains the materialized snapshot through asynchronous
checks and commits it before routing, so the next turn receives the same files
that passed acceptance.

Integration readiness blocks only on required `build_time` or `validation_time`
needs. Runtime-only needs remain in integration declarations and names-only
secret contracts as deployment requirements; missing runtime credentials do not
block app generation. The checkpoint automatically runs `check_integration_readiness`
followed by `save_integration_manifest`, so declarations persist without a model
tool call. Manifest persistence remains best-effort.

Persistent entities are planned through the canonical data contract and
`ctx.persistence`, not a generated replacement database service.

Prompt-time catalog injection preserves the complete authored instructions and
live repair feedback. Catalog names mentioned inline are not section boundaries;
the shared section updater replaces only standalone bracketed headings. Planning
describes the approved scope and task contracts without copying implementation
source or entire catalogs into task messages. Category defaults do not expand
explicitly approved surfaces or override interview exclusions.

Revision planning preserves explicit behavioral qualifiers in each relevant
owned task's `initial_message` and `acceptance_criteria`, including cross-layer
requirements. Generic criteria such as "works as required" do not replace
literal-versus-regex intent, later-page reachability, defaults/edit behavior,
or mutation outcome requirements. The existing `refinement_request` is also
projected to AppSchemaAgent, ServiceAgent, ConfigMiddlewareAgent, and ModelAgent
so those workers can compare their scoped task with the original request.
It conveys requested behavior, not permission to expand file ownership,
override runtime/operator contracts, or change authorization boundaries.
Workers report conflicting contracts or missing prerequisite ownership instead
of silently weakening the request. This adds no context field, decision ledger,
runtime routing policy, or alternate validator.

For an initial business-services task, ServiceAgent uses the module type from
the same admitted `module.yaml` as its read and write ownership checks. A single
direct dependency must match the reviewed module-contract owner. The prompt
keeps that archetype and its matching optional behavior patterns, including
storage and notification guidance for standard modules. Explicit task hints
retain precedence. Missing or ambiguous evidence, repairs and revisions keep
the existing guidance. This selection changes no file ownership, record keys,
action signatures or workspace code.

The existing module-contract persistence guidance supplies ServiceAgent with
the supported offset-pagination path: an ownership-filtered aggregate with
stable ordering and a unique tie-breaker, offset, bounded limit, and a matching
count query. Literal search escapes user text only when literal semantics are
requested. Mutation-success events require an actual owned mutation; missing,
denied, and idempotent no-op outcomes follow the declared action contract, not
a universal HTTP response policy. These are implementation instructions, not
new persistence or page schema APIs.

`tests/test_appgenerator_refinement_behavior_guidance.py` exercises the actual
prompt middleware and contract renderer, including request refresh, explicit
regex intent, and unexposed-field isolation. It does not prove that generated
code implements the instructions. Generated-app acceptance must still probe
later-page records, literal matching, and foreign/no-op mutations with event
observation.

For a feature revision, Factory compares the approved app-owned module actions
with the declarations in the accepted source archive. If an action is missing,
the reviewed plan assigns `modules/{module}/module.yaml` to a `module_contract`
task. For a persistent module, the plan also assigns its schemas and repository
to their usual owners. The backend task and affected page tasks depend on the
manifest. The contract worker receives the full approved action inventory,
including the actions the revision retains. DesignDocs and the data contract
supply action IDs. The interview describes the work to the user.

When a feature revises the accepted app's design, Factory compares the
ordered sections of each declarative page with the exact DesignDocs input
recorded on the accepted app. Factory loads both design records by ID, verifies
their summary manifests, and checks that the reviewed summary used at launch
matches the stored child record. New or changed sections require a page worker
for that route, including when a layout or modal has no executable action
reference. The worker binds controls to the reviewed module manifests. A
saved plan that omits the page writer must return to plan review before dispatch.

For an approved addition of single-teammate read access to a private collection,
ServiceAgent can review a compilation of its accepted backend. Factory loads the
selected archive, checks the admitted manifest and schemas, and runs the same
read and write compilers used for worker admission. The offer binds the original
request, source build and archive digest, dependency graph, changed functions
and resulting file hashes. The worker may select those exact files or author
the task. Changed custom action contracts, permission gates, and work beyond the
native compilers require ordinary authoring.

When the service task also owns the module's account-data handler, Factory
checks the accepted file against the prior collection contract and includes
the handler rendered from the reviewed contract in the proposed file hashes.

Each normalized `module_contract` task reserves its module's optional
`contracts/events.yaml` alongside `module.yaml`. This reserves write authority,
not a required output: a module with no events still emits no manifest, as with
the other typed optional companions.

Canonical writes own their events. One naming rule
(`canonical_write_event_type`) names them: the canonical create, update and
delete of entity `Task` emit `domain.task.created`, `domain.task.updated` and
`domain.task.deleted`. When the approved design's `events_emitted`, an action's
`emits` or an events.yaml declaration names one of them under any spelling
(`task.created`, `domain.tasks.task_created`, `task_management.created`, ...),
`close_module_events` puts it on the canonical action's `emits`, renders its
events.yaml entry (version 1, producer the module, payload schema the stored
record's declared fields) and the rendered service emits it after the
`after_*` hook with `serialize_<entity>(record)`. A spelling two collections
share maps to neither. Nothing is emitted when nothing names the event.

A custom event keeps its own name. An emit and a declaration that differ only
by the required `domain.` prefix are reconciled to the prefixed type, on both
sides and in reactions/notifications. Otherwise action `emits` names alone do
not determine event versions or payload schemas, so code does not invent the
declaration: closure rejects the output with one message naming the action, the
emitted type, the declared types and the declaration to add. In model service
code, a `ctx.emit` literal naming a declared event under another spelling is
rewritten to the declared type; a write hook re-emitting the event its
canonical write already emits is removed; emitting a canonical write event the
module does not declare is rejected with the site. Every normalization is
logged as `CANONICAL_EVENTS_NORMALIZED` or `EMIT_LITERAL_NORMALIZED`. A
normalization whose result would not parse leaves the model's file unchanged
and is logged as `EMIT_LITERAL_NORMALIZATION_SKIPPED` with the path and the
syntax error.
Runtime undeclared-event diagnostics identify `contracts/events.yaml`, allowing
the contract worker to author the missing typed custom declarations. For an already
accepted plan without that explicit path, repair uses the task's existing
optional companion authority and adds only the diagnosed companion to its
allowed paths. An explicit foreign owner always takes precedence; the approved
inventory and its execution evidence are not rewritten.

Module action/capability schemas, event payload schemas, and policy-hook schemas
are compiled from `JsonSchemaContract` lists into runtime JSON Schema maps. Null annotations are
omitted; enums and array item types are rendered under their JSON Schema keys.
Each `JsonSchemaProperty.required` boolean is the sole authored source of
requiredness. `JsonSchemaContract` has no top-level `required` field: the renderer
derives the runtime required-name list from the flags, in property order, and
omits it when no properties are required. The retired typed required-name list
is rejected, including when it agrees with the flags; there is no precedence
rule or compatibility normalization. Runtime JSON Schema maps retain their
standard `required` lists, including schemas shipped in pack templates.
An object property declares a nonempty `properties` list; an object-array
property declares a nonempty `items_properties` list. Each list contains
`JsonSchemaLeafProperty` members: scalars or arrays of scalars, with no further
object nesting. The root contract's array form uses the same terminal member
list, while collection actions keep an object envelope. Member names are exact
response keys, including fields produced by custom joins. Descriptions cannot
substitute for declarations. Empty object rows, duplicate names, wrong-kind
member lists and unsupported nesting fail module contract admission before
pages or services consume the contract. Action schema diagnostics name all
invalid actions in that module's candidate; the input candidate remains unchanged.

`nullable: true` on an output property or terminal member admits JSON null;
`required` independently controls whether the key must be present. String
enums retain their declared values and admit null only when explicitly nullable.
Action/capability requests retain the existing exact-type closed-contract
profile: nullable unions are rejected, every object level has
`additionalProperties: false`, and unknown keys fail validation. Event and
policy-hook schemas use the same finite renderer with their existing validation
boundaries. Native runtime JSON Schema and page binding validation are unchanged.

Custom/joined service responses must return those declared fields and wire
types. Their source remains `ServiceOutput.python_files`; optional local typing
does not become another response authority. The code-owned `schemas.py` remains
derived from storage records and write inputs, so custom responses must not
invent imports from it. Page columns and fixture response paths resolve against
the admitted native schema, never service source or descriptive text.

The canonical read compiler also projects ServiceAgent's read implementation
ownership from the admitted module contract and approved data contract. Service
prompts list exact code-owned and authored read actions; canonical list/get names
and empty permissions do not imply a generated implementation. Shared app-wide
collections with protected actions retain their explicitly declared read
implementation, while ordinary scoped reads remain rendered. The static file
contract defers read/write implementation ownership to these projections; final
module implementation validation still rejects missing authored handlers.

Workflow/module/page contracts use `.yaml`. Browser manifests, app identity,
data contracts, migrations, and tooling manifests retain their canonical `.json`
paths. Jinja templates are build inputs: `name.yaml.j2` renders to `name.yaml`,
and the `.j2` suffix is removed. Required missing template values or invalid
rendered YAML/JSON stop materialization with the pack and template path in the
error. Optional values must declare their defaults in the template. String
substitutions in YAML must be serialized, for example with Jinja's `tojson`
filter, so punctuation does not change the YAML structure or scalar type.
The bundle scanner's output and provenance checks never render a template:
they compare the output of each static (non-`.j2`) pack template with the
verified template text, line endings normalized, and check a `.j2` output
through the pack's declared outputs and pinned identity (see Pack identity
authority in `build-context-packs.md`). The validation facade and Studio
candidate validation therefore render nothing; AppGenerator's own acceptance
gate still renders the selected packs' templates, with the full build
context, for its planned-data check.

`generate_and_download` runs `run_app_bundle_acceptance_gate` on the assembled
files before packaging. That gate is the deterministic check of generated
contracts and their connections; it does not substitute for exercising an app's
business behavior and configured integrations.

## Owned Artifacts

AppGenerator emits deterministic app-bundle artifacts for persistent app UI:

- `app.json`
- `admin/admin_registry.yaml`
- `ui/pages/*.yaml`
- `brand/theme_config.json`
- `config/shell.json`
- `config/asset_manifest.json`

The artifact split is strict:

- `app.json` defines app identity, targets, auth intent, and startup behavior such as `startup.landing_spot`.
- `admin/admin_registry.yaml` declares all AdminPortal pages for the generated app's admin surface. Module panels reference these page ids via the `page` field in `modules/{module}/contracts/admin.yaml`. Standard generated-app admin paths use `/admin`; `/apps/:appId/...` belongs to first-party Studio or explicit hosted-operator surfaces.
- `ui/pages/*.yaml` define persistent page structure and route ownership.
- `brand/theme_config.json` defines visual tokens, shared primitives, and semantic `ui.chat` / `ui.shell` / `ui.page` styling.
- `config/shell.json` defines compact app-wide shell behavior: header logo/actions, canonical shortcuts, navigation policy, non-page-owned navigation items, and chrome mode defaults.
- `config/asset_manifest.json` defines reusable media inventory metadata for non-token assets (icons/images/video), including source/provenance and usage hints.

AppGenerator does not own the full build lifecycle, agent workflows, agent UI
tools, or workflow transition surfaces. AgentGenerator produces workflow/agent
artifacts, and the Refinement Engine governs AppContextVersion selection,
validation, review, and ArtifactVersion acceptance/promotion. Generated bundle
files become source of truth only through artifact acceptance and promotion.

When AppGenerator assembles module artifacts into the app workspace, companion
manifests stay under `modules/{module}/contracts/`. Canonical event files are
`contracts/events.yaml`, `contracts/reactions.yaml`, and
`contracts/notifications.yaml`; do not flatten them to the module root or emit
`contracts/subscriptions.yaml`. Persistent module backends use
`backend/schemas.py`, not `backend/models.py`.

---

## Upstream Inputs

AppGenerator should compile these inputs in priority order:

1. `captured_theme_config`
   - optional canonical ThemeCapture artifact
   - strongest visual source when present
   - During an app-bundle revision, the before-chat hook seeds this agent input from the verified source archive. Assembly reads the base theme directly from that archive, including when the source has no theme. Theme revisions and explicit rebuilds continue to use their captured theme.

2. `app_build_plan`
   - carries `theme_preferences`, `brand_intent`, optional `shell_preset_hint`, pages, entities, capability packs, auth, and integrations

3. `experience_spec_document` / `ui_design_document`
   - persistent page intent and layout guidance

4. `concept_blueprint` and related design docs
   - fallback context when no stronger artifact exists

---

## Compilation Flow

### 1. ThemeCapture

`ThemeCapture` produces canonical visual evidence only.

Its launch context retains the approved `value_manifest`. The interview,
analysis and assembly stages all receive `value_manifest.brand_intent`, which
preserves explicit palette, appearance, typography and density choices. Defaults
fill unspecified slots; later explicit user corrections supersede earlier
preferences. The interview returns `needs_input` whenever it asks for a decision
or confirmation, and `ready` only when no unanswered question remains. Readiness
continues through the typed output and deterministic tool, not message parsing.

It emits:

- `theme`
- `identity`
- `assets`
- `primitives`
- `fonts`
- `colors`
- `shadows`
- `ui.chat`
- `ui.shell`
- `ui.page`

It does **not** emit shell content such as header actions, profile menu items, notification copy, or footer links.

### 2. AppSchemaAgent

`app_build_plan.pages` owns the approved page name/route inventory, while
`AppSchemaOutput` supplies complete runtime page contracts. Task acceptance and
assembly validate those schemas without replacing their sections, forms, or
bindings with planner hints. Invalid schemas receive bounded task feedback.
Missing worker pages fail instead of being synthesized from incomplete hints.

When an initial task owns just one declarative page and matches its reviewed
plan, the worker schema requires explicit nulls for `manifest`, `journeys` and
`custom_route_bundle`. The page primitives, action bindings, theme, shell and
asset contracts stay available.

When the task also matches the registered dispatch and approved inventory,
the Factory restricts unavailable fields to explicit nulls. This applies to
declarative-only bundles of one or more pages and to complete custom React
bundles. Manifest and journey output require their respective paths. Theme,
shell and asset patches are optional companions. They retain their full
schemas unless a different task owns the file. The worker's file list reflects
the same restrictions. This changes neither the approved plan nor the final
file admission checks.

For an initial, reviewed task that owns all custom React pages, both registry
files and no declarative pages, the worker omits the top-level `pages` field.
It still authors the full `custom_route_bundle`, including JSX, interactions
and route metadata. When it owns `app.json`, `manifest.pages` still covers
the whole app's declarative inventory. The task can also own journeys,
branding, shell settings and assets.

For a verified initial assignment, AppSchemaAgent gets implementation
instructions for its approved page format. A React-only task skips the
declarative configuration reference. A declarative-only task skips the
React implementation guide. Both retain the design brief, approved actions,
record and permission rules, workflows, billing boundaries and workspace
instructions. The filter requires both named sections exactly once. Missing
or duplicate sections and inconclusive dispatch evidence keep all supplied
implementation guidance.

The worker and its correction turn use the same schema. An unexpected
top-level `pages` field fails the custom task's first validation, even if
empty. The runner then restores `pages: []` for a valid response and checks
the canonical `AppSchemaOutput` before recording task completion. A retry
omits only that restored empty list from its example and preserves the saved
evidence. Mixed page ownership, ambiguous assignments, revisions, bundle
repairs and standalone generation keep the full schema.

During a feature revision, a reviewed collection page can retain its accepted
layout and Create action while adding a result column and a selected-record
editor. Factory checks the accepted artifact, the new public action schemas,
the approved workflow result and the page task before offering this compilation
to AppSchemaAgent. The worker receives the owner's request, build identities,
related tasks and source-matched graph edges. The review prompt includes the
unchanged manifest once when present. In `page_chunks`, shared leading and
trailing lines appear once as `both`. Reading those chunks in order with
`accepted` or `proposed` reconstructs either page exactly. The size and
redaction checks still inspect both complete inputs. The offer digest binds
the review to that evidence and the compiled file hashes.

The worker can select the compiled files, correct existing display text that
the new behavior makes inaccurate, or author the page using its ordinary task.
The final files still pass the page schema, row-binding and ownership checks.
Changes to copy require the offered section ID, field and exact original text.
When a failed prerequisite prevents the page worker's first turn, partial
assembly carries the verified source page unchanged. The worker can then
compare that same source after the prerequisite recovers. A required write
that reads form values must run from the form's submit action. The renderer
gives modal footer buttons access to the selected record, while the form owns
its input values.

Generated-module capability plans declare `user_data_scope`, matching the
runtime module field. True requires a planned `backend/account_data_handler.py`
and its module stub; bundle validation rejects scope drift or a missing handler.
The data contract decides it for a module owning `per_user` collections: plan
review sets the pack's `user_data_scope` and assigns the handler path to the
module's `business_services` task, module closure sets `module.user_data_scope:
true`, and code renders the handler (`module_account_data`): it exports the
owner's rows of each such collection (declared fields, datetimes as ISO 8601,
paged past the persistence page size) and deletes them through the account's
runtime-scoped persistence. A model-authored copy is replaced with an
`ACCOUNT_DATA_HANDLER_OVERWRITTEN` warning. `per_workspace` rows belong to a
workspace, not one member, so account deletion never removes them. The account
lifecycle protocol remains owned by the runtime.
The plan's page name is a display label; the runtime page `name` must match its
owned filename, with the display label in `title`. The approved route remains
unchanged. Page URL validation supplies input-free corrective diagnostics, and
task materialization forwards the build timestamp used for provenance replay.

`AppSchemaAgent` compiles persistent UI into one `AppSchemaOutput` with six payloads:

- `manifest`
- `pages`
- `custom_route_bundle`
- `theme_config_patch`
- `shell_config`
- `asset_manifest`

`manifest` is typed `AppManifest | null`. A detached `page_bundle` worker emits
only its owned pages and supplies a manifest only when it owns `app.json`.
Null materializes neither `app.json` nor `provenance.yaml`; it does not remove
existing root metadata. Other unowned optional output fields remain null.
The existing file-ownership gate still rejects an emitted manifest outside
`owned_paths` and a missing manifest when the task owns `app.json`.

New-app plan coverage requires a manifest owner and ownership of every planned
page. Scoped revision assembly hydrates the verified archive and overlays task
outputs, preserving the baseline manifest and unchanged pages. Nullable worker
output does not make the final app manifest optional: full bundle validation,
runtime loading, and export acceptance still require a complete valid app.
Standalone `save_app_schema` continues to reject a null manifest before writes.
Provider response schemas require an explicit object or null; local acceptance
models retain the existing optional-field default semantics.

### Theme vs Shell Ownership

Two artifacts handle visual and behavioral customization:

- `theme_config_patch` → visual token deltas only, limited to what `AppThemeConfigPatch` accepts: compact `theme` selectors (`primary`, `variant`, `radius`, `font`, `font_heading`, `appearance`, `density`, `branding`), `identity`, `fonts`, and `ui.page.title`. Primitives, colors, shadows, and semantic `ui.chat` / `ui.shell` / `ui.page` spacing and sizing come from `captured_theme_config` or the platform defaults and cannot be patched.
- `shell_config` → shell behavior only: header logo/actions, canonical `shortcuts`, `navigation.policy`, non-page-owned `navigation.items`, and `chrome` mode overrides

`shell_preset_hint` is not an artifact. It is prompt-time AppGenerator guidance
from `factory_app/build_context/AppGenerator/shell_presets.yaml`. AppSchemaAgent
uses it to choose page `navigation`, page `shell_mode`, and whether a compact
`shell_config` override is necessary. The preset id is never written into the
generated app bundle.

Do not mix them. Raw spacing, width, and sizing tokens belong to the captured theme, never to `shell_config`.
Header action labels and app-wide shell placement rules belong in `shell_config`.

Rules:

- `manifest.default_route` is persisted to `app.json -> startup.landing_spot`
- `custom_route_bundle` is a rare bounded escape hatch for persistent routes that cannot be expressed cleanly through shipped primitives
- `theme_config_patch` is a partial patch for `brand/theme_config.json`
- `shell_config` is a partial patch for `config/shell.json`
- `asset_manifest` is a partial patch for `config/asset_manifest.json`
- raw spacing, width, and sizing tokens come from `captured_theme_config`; neither `theme_config_patch` nor `shell_config` carries them
- generated `shell_config.shortcuts` may only contain `header`, `profile`, `mobile`, `footer`, and `footerHideOnMobile`
- do not emit custom shortcut catalogs or shell fields outside `AppShellConfigPatch`
- shell actions may use semantic `variants[].when` for context-aware label/target changes; do not emit path-prefix, wildcard, or query-param override rules
- page-owned shell navigation belongs on `ui/pages/*.yaml -> navigation`; `shell_config.navigation.policy` owns app-wide placement rules
- page-owned header/footer/bottom-bar intent belongs on `ui/pages/*.yaml -> shell_mode`; `shell_config.chrome` owns only app-wide mode-policy overrides
- reusable media inventory belongs in `asset_manifest`, not in `theme_config_patch` or `shell_config`
- custom routes must be owned exclusively by `custom_route_bundle` (`ui/route_manifest.json` + `ui/pages/custom/*.jsx`) and must not duplicate any `ui/pages/*.yaml` route
- every custom route manifest entry must have exactly one `page_files` entry whose `registry_key` matches the route `component`; `save_app_schema` synthesizes `ui/index.js` from that matched pair
- `app/ui/index.js` must register every component referenced by `ui/route_manifest.json`; missing registrations are export/download blockers, not runtime surprises
- scoped private routes should declare route `meta.routeAuth` when route path or query params identify a resource whose visibility depends on membership, ownership, tenant/workspace access, or an invitation/access state. Declarative pages use `ui/pages/*.yaml -> meta.routeAuth`; custom routes use `ui/route_manifest.json -> pages[].meta.routeAuth`.
- `admin/admin_registry.yaml` declares admin page and panel metadata; it is not a route registry and must not own full-page custom route components
- managed-capability pages must bind through an app-owned facade module endpoint such as `/api/modules/analytics_dashboard/get_metrics`, never directly to managed-capability internals
- declarative pages may launch workflow sessions through typed page actions (`action_type: workflow`), but workflow-local React still belongs to AgentGenerator and `chat.tool_call`

### Managed-capability facade binding

When a build has a selected managed capability pack, AppGenerator must keep the generated app
boundary explicit:

```text
managed_capability
  -> app/services/integrations/{pack_id}_client.py
  -> app-owned facade module
  -> ui/pages bind to the facade module
```

Provider-neutral example:

```text
managed_analytics
  -> app/services/integrations/managed_analytics_client.py
  -> modules/analytics_dashboard/
  -> ui/pages/analytics.yaml
  -> /api/modules/analytics_dashboard/get_metrics
```

The pack descriptor may provide `surfaces`, `supported_domains`, `branding`,
`generation_rules`, `adapter_template`, and `capability_source`.
Those fields are planning metadata. They do not authorize generated pages to
call managed provider internals directly.

For SaaS apps that select the `mozaikspay` managed capability, the generated
app bundle must include the portable SaaS contract, not managed provider
internals:

- `config/subscriptions.yaml` with plans, gates, and only the token wallets,
  token allowances, top-up products, and usage limits required by the app's AI
  usage, credit, or quota model
- `services/integrations/mozaikspay_client.py` as the app-side connector client
- `modules/billing_portal/` as the app-owned facade module
- billing and usage pages bound only to `/api/modules/billing_portal/*`
- no `modules/mozaikspay/`, managed billing module, wallet module, or direct
  provider SDK ownership in the generated app

Managed packs that own subscription assignment writes must declare that through
`provides_capabilities: [subscription_write_path]` in the pack `contract.yaml`.
Only the verified contract of a resolved pack counts: an inline
`provides_capabilities` on a selected `capability_packs` row grants nothing
(see the pack identity authority in `build-context-packs.md`).
The scanner uses that provider-neutral capability flag to skip
`entitlement_dispatch`; otherwise any generated app with
`config/subscriptions.yaml -> assignment_store` must include the
`entitlement_dispatch` generated module so self-hosted and custom-provider apps
still have a deterministic assignment writer. This rule is pack-driven and must
not special-case MozaiksPay in scanner logic.

The deterministic app-bundle acceptance gate enforces this boundary on the
assembled bundle, not on isolated task output. A selected managed capability
must pass the generated bundle scanner and the `app_runtime_load` check, which
materializes the same file map that `generate_and_download` would package and
loads it through `AppLoader.load()`. This catches semantic drift such as pages
binding to provider internals, facade handlers accepting synthetic payload
wrappers, missing app-level service packages, invalid companion manifests, or
template files that cannot be imported by the runtime loader.

The same scanner rejects every payment provider other than MozaiksPay, in
every generated bundle and for managed and bring-your-own-key connectors
alike. The primary rule is declared: each `config/integrations.yaml`
requirement carries a valid `category` (otherwise `INTEGRATION_CATEGORY_REQUIRED`,
which `record_integration_need` and assembly also refuse), a `payments`
requirement must name provider `mozaikspay`, and nothing may live under
`services/adapters/payments/`. A requirement declared for another purpose is
never rejected on its name. The backstop catalog
`factory_app/build_context/AppGenerator/payment_provider_backstop.yaml`
(declared in that context's `assets[]`) lists precise identifiers of other
processors. Strong evidence is rejected everywhere: SDK packages in
`requirements*.txt` or `package.json`, Python or JS imports, env handles,
webhook signature headers, SDK calls and API hosts. A processor-named
`services/integrations` client, `services/adapters` file or webhook route
counts only with that evidence or a payments-declared integration naming the
processor; module directories are never matched by name. Hand-written code that calls an unlisted payment host without declaring it
cannot be fully detected statically; enforcement is the declared contract, the
generator prompts and this backstop together.
Provider callbacks and processor mechanics stay with the hosted MozaiksPay
product, while the generated app uses the MozaiksPay client and app-owned facade.

### Route/component registration drift

For custom full-page React routes, the route contract is complete only when all
of these are true:

- `ui/route_manifest.json -> pages[].component` names the runtime component key
- `ui/pages/custom/*.jsx` contains exactly one default-exported page for that key
- `ui/index.js` registers the same key through `registerComponent`
- no declarative `ui/pages/*.yaml` route owns the same path
- no implicit file discovery or admin-registry fallback may substitute for the three files above

Generation should catch missing or mismatched component registrations before
download/export.

### Scoped route authorization

`routeAuth` is the first-class route metadata contract for declarative pages
and custom full-page routes that need a pre-render authorization check. It is
not app-specific and it does not encode policy in the shell. Route metadata
names an app-owned module action, and the module action makes the authorization
decision using the normal service/policy layer.

In AppSchemaAgent structured output, `routeAuth.params` is emitted as strict
`{key, value}` entries so provider response-format validation remains enabled.
`save_app_schema` normalizes those entries into the runtime object shape written
to generated YAML/JSON.

Example:

```json
{
  "name": "ProjectSettings",
  "route": "/projects/:projectId/settings",
  "title": "Project Settings",
  "page_type": "settings",
  "layout": "grid",
  "meta": {
    "routeAuth": {
      "module": "project_access",
      "action": "authorize_project_route",
      "params": [{ "key": "project_id", "value": "$route.projectId" }]
    }
  },
  "sections": [
    {
      "id": "project-settings-header",
      "primitive": "PageHeader",
      "config": { "title": "Project Settings" }
    }
  ]
}
```

The target module action must return `{ "allowed": true }` to render the
route. Returning `{ "allowed": false, "reason": "..." }` denies the route and
lets the shell show the denial reason. This gate protects deep links and avoids
rendering pages before scope is known, but backend module actions must
still perform their own authorization checks.

The referenced action's `output_schema` must be an object whose `required` list
includes `allowed` and whose `properties.allowed.type` is `boolean`. A missing,
optional, nullable or differently typed field fails the shared route-contract
audit; an `authorized` field cannot substitute for `allowed`. Other declared
response metadata remains optional. This checks the response shape, not the
correctness of the app's authorization decision.

AppGenerator wiring and refinement validation resolve both declarative and custom
route references against the exact module/action companion schema. Final snapshots
cannot defer a missing module contract. Page saving uses the same check before
publishing whenever companion contracts are available; a partial page-only output
defers that check until assembly instead of inventing an action schema.

### 2b. AdminRegistryAgent

`AdminRegistryAgent` runs before assembly. For a new app its normal
`AdminRegistryOutput` contains only the registry version and an empty page list.

```json
{"admin_registry":{"schema_version":"mozaiks.admin.registry.v1","pages":[]},"agent_message":null}
```

The save tool validates explicit page choices. Assembly resolves defaults
after the selected templates and admitted app modules are available.

- The standard catalog supplies labels, icons, paths and order. Every new
  app gets overview, usage, operations and settings. Sign-in adds access.
- Module and pack panels contribute their `page` values. An admitted split
  backend contributes its typed panel sections. The Factory never imports
  generated Python to discover them.
- A verified pack may contribute a new page such as `/admin/commerce`.
  For a new app-owned page, declare its id, label, path and display settings.
  An explicit definition replaces a default by id. A panel needs an enabled
  app page under `/admin` visible on the platform. Duplicate ids, conflicting
  routes and unresolved destinations fail assembly.
- Keep `show_in_navigation` and `surfaces` when customizing an existing page.
  Workspace and operator pages require an explicit operator design. Selecting
  a payment provider or exporting deployment files does not grant access.
  Module permissions and runtime access checks still govern individual panels.

On a scoped revision, an empty list preserves the existing file byte for byte.
For an intentional registry edit or repair supply the complete corrected list.
Only the registry owner may repair `admin/admin_registry.yaml`. Full-page
React routes remain in the UI route manifest and component registry.

### 3. save_app_schema

`save_app_schema` is the persistence tool for schema-driven app bundles.

It must:

- write generated artifacts under
  `$MOZAIKS_GENERATED_ARTIFACTS_PATH/apps/{app_id}/{build_id}/app/`
- write `app.json`
- write `ui/pages/{name}.yaml`
- write `ui/route_manifest.json` when `custom_route_bundle` exists
- write `ui/pages/custom/*.jsx` when `custom_route_bundle` exists
- synthesize `ui/index.js` from `custom_route_bundle.page_files` when custom routes exist
- reject or warn on custom route registry drift before assembly: missing page files, duplicate registry keys, `.js` route files, non-default-exported React, or route components that no page file registers
- preserve `captured_theme_config` as the theme base and deep-merge non-null
  `theme_config_patch` deltas into `brand/theme_config.json`
- deep-merge `shell_config` into `config/shell.json`
- deep-merge `asset_manifest` into `config/asset_manifest.json`
- write `data/contract.json`, when DesignDocs approved a data contract, as
  assembly compiles it: with the verified pack data contributions and the
  subscription assignment stores, because the admitted projection overlays this
  copy on the assembled bundle (a bounded repair keeps the bundle's copy). When
  the selected packs cannot be verified, or their contributions do not compose
  with the approved contract, the save writes no `data/contract.json` and does
  not fail: the app schema author cannot repair either. It logs
  `APP_SCHEMA_PACK_DATA_CONTRACT_NOT_WRITTEN` and reports the pack failure in
  its result, the bundle keeps its assembled contract, and assembly then fails
  with its own `PackIntegrityError` or conflicting pack contribution error. A
  contract compiled without the pack contributions is never written
- store `app_manifest`, `app_pages`, `app_custom_route_bundle`, `app_theme_config_patch`, `app_shell_config`, `app_asset_manifest`, and `app_schema_ready` in workflow context
- add the rendered files to the admitted `code_files` overlay, and leave
  `generated_files` as the last assembled bundle: the rendered `ui/index.js`
  and `ui/route_manifest.json` hold only the app's own routes, so they reach
  the bundle only through assembly or the admitted projection, which compose
  them with the selected packs' declarations

It must not write directly into an active runtime-loaded app root such as a
workspace's `app/` bundle or `factory_app/app`. Activation requires an
explicit promotion step.

### 4. AssemblyAgent

`AssemblyAgent` emits a short `CodeFilesOutput` acknowledgement with empty
`code_files` and `deleted_files` arrays. Those arrays belong to the reply; they
do not clear the accumulated task outputs, repair overlays, or deletions in
workflow context. After the reply passes structured-output validation,
`assemble_app_tasks` runs automatically and builds the canonical `generated_files`
map. It reads admitted schema and task output along with existing context
overlays and deletions; the agent does not repeat file contents in its reply.

When `app_schema_ready == true`, the tool reads the persisted schema artifacts
from `generated_app_dir` and requires the UI quality gate to have passed.

Required schema-driven outputs:

- `app.json`
- `admin/admin_registry.yaml`
- `ui/pages/{name}.yaml`
- `ui/route_manifest.json` when `app_custom_route_bundle` exists
- `ui/pages/custom/*.jsx` when `app_custom_route_bundle` exists
- `ui/index.js` when `app_custom_route_bundle` exists
- `brand/theme_config.json` when a captured theme or `app_theme_config_patch` exists
- `config/shell.json` when `app_shell_config` exists
- `config/asset_manifest.json` when `app_asset_manifest` exists

When `app_schema_ready == false`, the tool assembles task batch outputs and
must still preserve the page contract.
Both assembly paths retain the captured theme's identity, assets, and visual
tokens. A partial patch is not a replacement theme document. Explicit deltas
override the corresponding base fields; null patch fields mean no change.

Task worker prompt views come directly from the workflow's declared
`context_variables.yaml` agent views, just like network agents. Detached task
snapshots must not silently lose these declarations or expose undeclared values.

### 4b. Raw Frontend Path Removed

AppGenerator no longer carries a secondary raw frontend page/component generation lane.

Rules:

- ordinary persistent pages still compile through `AppSchemaAgent`
- raw React page/component tasks do not belong in AppGenerator build plans outside the explicit `custom_route_bundle` contract
- shell content compiles through `shell_config`, not through a separate frontend shell agent
- if the primitive system is insufficient, the platform should add a primitive, pattern, or page capability rather than reviving a second frontend codegen path

### 5. IntegrationReadinessAgent

`IntegrationReadinessAgent` runs after `AssemblyAgent` and before validation or
download. It is not a manual preflight step. It is the agentic aggregation point for
third-party connector needs discovered while planning or executing decomposed
build tasks.

Inputs:

- `app_build_plan.external_integrations`
- `capability_packs[].required_integrations`
- `build_tasks[].integration_needs`
- `app_task_batch_results` from task batch execution
- `integration_needs` recorded by task agents with `record_integration_need`

Rules:

- Reuse ready app-scoped connectors from the platform connector store.
- Prompt inline only for unresolved required credentials or required non-secret
  connector configuration.
- Emit structured `integration.required` requests with `integration_id`,
  provider/service id, `purpose`, `required_fields`, `secret_fields`,
  `non_secret_fields`, `permissions_required`, and resume context.
- Persist newly supplied credentials through the platform connector service so
  `/apps/{appId}/integrations` reflects the result.
- Treat the workspace integration catalog as inventory only. The app's
  integration page is driven by `integration_needs` and managed capability
  requirements, not by every available catalog entry.
- For monetized apps, `save_integration_manifest` records `mozaikspay` as a
  removable default app integration when the build did not explicitly declare a
  monetization connector. This default is optional and operator-removable; an
  explicit `capability_packs[].required_integrations` entry remains the source
  of truth for blocking credential requirements.
- Persist only frontend-safe non-secret config in connector metadata. Secret
  fields are write-only and must not be returned to chat, generated code, or
  frontend read APIs.
- Do not generate app-owned API-key tables, credential collections, or custom
  credential forms.
- If required credentials are declined or unavailable, block validation/download
  and return to the user with the unresolved service list.

### 6. generate_and_download

`generate_and_download` is the bundling tool.

It does not reason about artifact ownership. It packages the materialized file set
into the downloadable app bundle after the deterministic app-bundle acceptance
gate passes.

Validation and download use `admitted_app_file_map`: the current `generated_files`
map, admitted `code_files` repairs, and admitted `deleted_files` tombstones.
When `.mozaiks/pack_provenance.json` records `ui/index.js` or
`ui/route_manifest.json` under `composed_outputs`, a repair copy of that root
in the admitted overlay is composed onto it with assembly's own contributions
and rules: the bundle's roots as the carried snapshot, every current task
output, the admitted overlay, the verified pack templates, the admitted
deletions and, in a revision, the same bound revision baseline. `generated_files`
holds only assembled roots: `save_app_schema` and `save_generated_code` write
repair copies to the overlay only. As in assembly, the sign-in and callback
routes of `config/auth.yaml`, which carry no route id, are set aside while the
roots compose and added to the composed manifest afterwards when
`app.json.authRequired` is true. A partial repair copy therefore cannot drop
the verified pack declarations it omits, a stale baseline copy cannot revert a
task's change, and a pack declaration is never patched. No reassembly is needed
for the repair to reach validation.

The revision baseline does not depend on the process that assembled the
bundle. Validation and export pass `revision_baseline` from
`load_revision_baseline`, which reads the bound revision source again from its
verified, immutable build record (text entries only, as assembly reads them).
A memo inside `load_revision_baseline`, keyed by the immutable source identity
and primed by assembly's own read, only saves that read; nothing else reads it.
When the source cannot be read, `load_revision_baseline` logs
`REVISION_BASELINE_UNAVAILABLE` and the projection, given no baseline, keeps the
bundle's roots; acceptance then fails on the same unreadable source. When
composing the overlay onto those roots alone would change them, an
`ADMITTED_UI_ROOT_NOT_COMPOSED` warning reports the dropped repair; when
validation has already written its composition back, `ADMITTED_UI_ROOT_KEPT`
is logged at info level. Synchronous callers that read only module, config and
data files (`save_generated_code`'s module action closure and implementations,
assembly's auth-scope read) use `admitted_module_file_map`, the same projection
without the shared UI roots, so their result never depends on process memory.
`save_generated_code`'s pack-only data contract guard checks the bundle's
`data/contract.json`, which in a revision is the bound source's copy that
revision hydration loads before any agent reasons, or an assembled composition
already checked against it; assembly checks the source's copy again. `save_auth_scaffold` never
overwrites an overlay copy of a pack-composed root, so a projection that could
not compose it cannot replace the repair with the pre-repair root.

When the rules reject the copy, or the selected packs cannot be resolved, the
bundle's roots are kept and an `ADMITTED_UI_ROOT_NOT_COMPOSED` warning names
them; only without resolvable packs does the copy replace the root for the
acceptance gates to judge. A malformed route declaration, such as a
`navigation` or `meta` that is not an object, is such a rejection, never a
crash of a synchronous caller. A copy that composes but breaks an auth route
binding (for example a sign-in route that requires sign-in) is not held back:
the auth routes are added without checking their bindings and
`ADMITTED_AUTH_ROUTE_BINDING_INVALID` is logged, so the acceptance gate fails on
that binding error and export's own auth route composition rejects it. The gate,
and assembly's own auth route composition (so a reassembly after a repair as
well), attribute a login or callback route's binding error to
`ui/route_manifest.json` (for example `ui/route_manifest.json: Auth
routes.login must declare meta.requiresAuth=false`), so the repair loop routes
it to the task that owns that file. Without that provenance the last writer wins.
Historical raw worker responses and prior generated directories cannot overwrite,
refill, or delete that snapshot. An older foreign readback filtered by a save tool
cannot reappear during packaging. Empty current artifacts remain empty.
Authorized deterministic scaffold additions run before acceptance; migration
history registration records metadata without rewriting accepted file bytes.
The archive and export gate consume that same final accepted text snapshot plus
only the opaque assets whose source hashes matched acceptance evidence.

Download archives may include a single top-level folder named for the bundle
such as `GeneratedApp/`. Studio artifact promotion treats that folder as a zip
transport wrapper only when stripping it reveals an app-root bundle containing
`app.json`. The promoted active app root must contain `app.json`, `config/`,
`modules/`, `ui/`, and other app-bundle families directly; it must not require
the platform host to look under `GeneratedApp/`.

When AgentGenerator workflow metadata is present, the acceptance gate is
export-blocking. AppGenerator must wire each generated workflow through:

- `modules/{module}/module.yaml` `capabilities[]` with `kind: workflow`,
  the AgentGenerator `capability_id`, and the AgentGenerator workflow name as
  `target`
- `modules/{module}/contracts/events.yaml` declaring every workflow trigger event
- `modules/{module}/module.yaml` action `emits[]` for the trigger event that
  starts the workflow
- `modules/{module}/contracts/reactions.yaml` routing each trigger event to the
  AgentGenerator workflow capability id

Generated module reactions match the declared event type. A conditional
workflow needs a reviewed event emitted when the condition holds. Factory
accepts older empty reaction filter lists as unconditional and rejects
populated filters because the event router does not evaluate them.

The gate also blocks semantic drift: trigger-event `capability_id` values must
match the workflow capability id from AgentGenerator metadata, generated app
modules must not invent workflow capabilities absent from that metadata, and a
workflow trigger event must not also route to a different generated workflow
capability unless that route is declared by the same metadata.

Workflow integration, generated-bundle, module, runtime, functional, and planned
completeness diagnostics share one artifact-repair policy. The approved task
inventory determines each exact path's owner. The gate persists:

- `bundle_repair_status`, `bundle_repair_target`, and `bundle_repair_request`
- `bundle_repair_attempt_count` and `bundle_repair_max_attempts`
- `bundle_repair_errors`, failure fingerprint, and no-progress projection
- `bundle_repair_result`, including the active task, allowed paths, request ID,
  settled response state, history, and every deferred diagnostic

A failed or unstarted prerequisite uses `app_task_recovery_request` on the
existing batch rather than artifact repair. `app_task_recovery_result` retains
the outcome; `app_task_recovery_status` projects completed/partial progress back
to assembly. Unknown root diagnostics are never reconstructed.

Accepted tasks may receive a scoped artifact correction, one task per cycle.
Every task that owns an eligible diagnostic is repaired at least once, even
after other tasks have spent the shared two-proposal budget. The budget bounds
repeat proposals for tasks already tried, so the total stays bounded by the
approved task inventory. Live run 39 (mozaiks#1198) spent both proposals on
its page and contract tasks, and its service task's one-line defect ended the
build unrepaired. A rejected proposal saves nothing, so its one retry, which
names the rejection, is the same repair rather than another, and it also runs
after the budget is spent. Choosing the retry spends it (`retried_task_ids`
survives the calls that drop the active proposal), so the task returns to the
budget afterwards, and a second rejection blocks the task. Live run 53
spent its last proposal on a contract task whose fixture was rejected for its
record binding, and the retry naming that rule never ran. A diagnostic must
name an exact owned path to be repaired. A
missing workflow-trigger reaction names `contracts/reactions.yaml` beside the
module that declares the workflow capability, the module assigned the binding.
One rule (`workflow_binding_module`) assigns a workflow binding to a module.
A module whose `module.yaml` already declares the workflow capability owns it.
With none, the approved plan's single `event_flows` producer of its trigger
events does. Factory-wired result workflows are excluded. The module contract
prompt tells the assigned module to keep or add the workflow capability and its
reactions, and tells every other module not to declare them. The module file
manifest guard lists that module's `contracts/reactions.yaml` as an allowed
companion; live run 47 lost a repair round when the guard forbade it. The
missing-capability and missing-reaction diagnostics name the same module's
`module.yaml` and `contracts/reactions.yaml`, so repair is asked for what the
prompt allows. Live run 45 (mozaiks#1198) had both diagnostics as globs, with
no single owner, and its build ended unrepaired. Several declarers or several
producers leave the owner undetermined and keep the glob.
A saved proposal that leaves the same
diagnostics (no progress), an interrupted proposal, or a second rejected one
blocks its lane. A proposal rejected at save wrote nothing, so its lane gets one
retry whose request names the rejection, after every untried eligible owner has
used the budget first. Each save validates the entire candidate before applying any change;
foreign writes/deletions are rejected, and unrelated accepted output is preserved.
Canonical optional-path rules cannot override another explicit task owner.

A run ends rather than waiting for the user when acceptance can make no more
progress. Blocked repair (no eligible owner or no proposal budget left) routes
AppValidationAgent to `terminate` as `workflow_failed`; a user reply cannot
change the bundle. The gate also fingerprints each validation, the bundle it
inspected and its outcome (`app_validation_fingerprint`). A failed validation
identical to the one before it sets `app_validation_no_progress`, which ends the
run the same way, after the recovery and repair-target routes. Host temp paths
are removed before outcomes are compared, so a rerun that differs only in its
temp workspace is still no progress. When the outcome ends the run (no selected
repair, no pending recovery, and blocked or no progress) the gate writes
`app_build_failure_message`; otherwise it clears it. The message lists the
blocking errors from the repair diagnostics, else the validation errors, each on
one line of at most 300 characters with host temp paths removed. A validation
environment outage (`infrastructure_failure` on the validation result) is
reported as an environment problem, not an app defect, that a retry can clear.
`orchestrator.yaml` names the key as the failure message the runtime reports to
the user.

The graph routes schema, module-contract, and service repairs through their
quality gates and back to complete-bundle acceptance. It also supports ModelAgent,
DatabaseAgent, ControllerAgent, RefinementHarnessAgent, and FrontendStubAgent as
explicit owners. It never selects ServiceAgent merely because a diagnostic
contains `backend/`; `schemas.py` belongs to its approved ModelAgent task.

Acceptance requires all planned required files and accepted task evidence in the
final snapshot, including revision baseline preservation. A class rename cannot
complete an absent action method. A successful import cannot waive the workspace
subclass contract. Missing files, changed plan/evidence, and unresolved quality
findings block export. Passing evidence binds the plan, inventory/results, build
binding, exact text contents, revision source ID, opaque asset hashes, and
tombstones; GitHub export checks the actual archive against that digest. Final
snapshot validation cannot refill omissions from historical
worker output.

Offline regressions live in `tests/test_appgenerator_bounded_recovery.py`,
`tests/test_appgenerator_task_integrity.py`,
`tests/test_appgenerator_recovery_routing.py`, and
`tests/test_run_termination.py`. They prove original rejection retention,
bounded AG2 correction, released descendants, complete acceptance,
unauthorized-write rejection, blocked exhausted/interrupted recovery, and that
a blocked or non-progressing validation ends the run with its blocking errors.

Browser interaction evidence remains a separate validation-environment contract.
E2B workspace failures do not authorize worker changes or an app-owned npm project.
Live installed-package acceptance is coordinated separately after the OSS change.

When a build/export context requests deployment output, or the generated files
already contain `deployment.manifest.json`, `Dockerfile`, `docker-compose.yml`,
`.github/workflows/readiness.yml`, or `.github/workflows/deploy.yml`, the acceptance gate runs the provider-neutral
deployment artifact validator. Deployment-ready bundles must include valid
deployment artifacts such as `Dockerfile`, `.env.example`,
`.env.staging.example`, `.env.production.example`, and `deployment.manifest.json`;
missing deployment artifacts block export/promotion
instead of being discovered by a later hosting adapter.

The acceptance gate also runs `app_runtime_load`, a no-live-call runtime loader
check. It writes the assembled file map to a temporary `app/` root and calls
`AppLoader.load()`. Export and promotion are blocked when the app manifest,
module contracts, companion manifests, handler entrypoints, runtime extension
contracts, data/subscription config, or app-level `services.*` imports cannot
load. The check persists `app_runtime_load_passed` and
`app_runtime_load_result` into workflow context and includes `app_runtime_load`
in `app_bundle_acceptance_result.validation_evidence`.

After it, the gate runs `app_runtime_smoke`: in a child process with a scrubbed
environment and a hard time limit, the bundle is booted on a disposable
database and its module actions are called as two signed-in users (see
[Runtime Smoke Gate](../app/generated-app-functional-acceptance.md#runtime-smoke-gate)).
The child receives only operating-system startup paths and the current code's
import roots; on Windows, this includes `APPDATA` so Python can locate the same
user-site packages as the factory process. Host credentials are not forwarded.
Generated code does not run in the factory process. The result is persisted as
`app_runtime_smoke_result` and inside `app_bundle_acceptance_result`, which the
downloaded bundle's metadata carries. Failures join the bundle repair
diagnostics with the file each one names. A check with no database reports
`skipped`: `validation_evidence.skipped` and `skipped_checks` list it with the
reason, and it is neither completed nor failed.

Modules declaring `user_data_scope` must provide a loadable account-data class
whose constructor takes `db` or `persistence` (the account routes inject what it
declares) and asynchronous, keyword-callable `delete_user_data` and
`export_user_data` methods accepting `app_id` and `user_id`. The loader
imports it in the same module namespace as the action handler and fails the
module when the contract cannot be registered. Account-data load failures and
repository API quality failures join the existing bounded `ServiceAgent`
repair path; they do not become successful loads with warnings.

Service workers receive the reviewed role-to-operation policy through the existing
`[APP ROLE ACCESS]` prompt projection and permission IDs through admitted module
actions. `ModuleContext.permissions` carries resolved permission IDs. The context
does not expose `role`, `roles`, or `principal`; persistence principal metadata
provides ownership identity, not role grants. The runtime quality gate rejects
direct and literal `getattr`/`hasattr` probes of those nonexistent attributes on
`ctx` or `context`, routing them through the existing bounded service repair.
This check does not infer business policy or prove every authorization branch;
authenticated role and ownership acceptance remains required.

The same policy hook projects the compiler's exact role-to-permission mapping
for contract and service workers. Protected reads can reference existing
approved permissions without generating new grants or changing `auth.yaml`.
An action requires every listed permission. Its declared permissions must
express the approved audience; an unexpressible policy requires contract repair.
Fixture actors must hold the action's exact declared permissions, rather than
relying on a hidden service-only role check or a previous setup caller.

File-contract prompt hooks preserve all hard constraints. Service workers see
the callable signatures from the runtime's `PersistenceCollection` protocol,
not a Motor collection API. The repository quality gate rejects unsupported
cursor and find-and-modify calls. A persistent module's repository is
module-level functions, and code renders the canonical ones. At task time and
assembly, a model-authored undecorated top-level function or class in
`repo.py` that neither business logic nor any import-time statement reaches (a
leftover repository class, a duplicate CRUD helper) is removed with a
`REPO_CODE_DISCARDED` warning; a removal whose result would not parse leaves
the file unchanged with a `REPO_PRUNE_SKIPPED` warning. Every name a non-definition top-level statement
uses (an assignment, a `HANDLERS["x"] = f` registration, a module-level `if`)
and every decorated definition is live. A repository class the handler or
service uses, or a referenced repo function calling a Motor-only method, is
rejected with the use site and the replacement. An opaque use of the
repository module (a star import, the module passed or reflected on,
`importlib`, `__import__` or `sys.modules` anywhere in the module's code)
proves nothing dead, so nothing is removed. Bundle acceptance also checks that generated
data contracts preserve the approved plan's field types and required flags.
These checks do not prove arbitrary business logic correct; live authenticated
CRUD and ownership tests remain necessary for end-to-end acceptance.

### 7. AppValidation Strategy

`AppValidationAgent` copies a supplied `app_validation_strategy` into its typed
request, or emits null when none is supplied. The existing runtime resolver owns
defaults; the agent must not infer a strategy from the conversation.

Canonical strategy values:

- `e2b`
- `docker`
- `local`
- `skip`

Canonical status values:

- `passed`
- `failed`
- `skipped`

Rules:

- Operator policy takes precedence over tool and context inputs. E2B requires an
  explicit selection; credentials alone never select paid infrastructure.
- Without a selected strategy, the runtime chooses a reachable Docker daemon,
  then local npm, then `skip` if neither is available. Build results record the
  resolved strategy and its reason.
- Interactive previews are separate Studio sessions, not build-validation URLs
  (see [app-validation-sandboxes.md](app-validation-sandboxes.md)).
- `skip` leaves execution unverified. It blocks export and promotion even when
  deterministic integration checks pass. Required pending checks also block.
- The deterministic tool owns `app_validation_ends_run` and the corresponding
  failure message. When required validation cannot complete and no recovery or
  repair is selected, the AG2 graph terminates the run as failed once. It does
  not wait for a human reply or claim the app has no defects.

Materialization rule:

- `ModuleContractBundle` keeps `module_yaml` required. Companion manifests are
  nullable: null means no file. Tasks must explicitly own any companion they
  generate; ordinary CRUD does not automatically create admin/settings/events
  manifests. Do not serialize null manifests as empty YAML or raw file mirrors.
- In `code_files`, a companion contract comes only from its typed
  `module_contract.<name>_yaml` field. Extraction overwrites a raw `code_files`
  copy of a populated field with the typed serialization. When the typed field
  is null and the raw companion declares nothing (an empty contract such as
  `reactions: []`), the module declares none and code removes the duplicate,
  logging `MODULE_CONTRACT_RAW_COMPANION_DROPPED` with the path. A raw
  companion that carries content, or cannot be parsed, with a null typed field
  is still rejected with the fix: put that contract in the typed field, or omit
  the file. A raw `module.yaml` with a null `module_yaml` is rejected, because
  module.yaml is required. Raw copies in other output lanes (`python_files`,
  `service_foundation_bundle.files`, and similar) are applied after typed
  materialization and are not covered by this rule.

- typed agent outputs such as `app_backend_admin_config`, `python_files`, and
  `js_files` are the source of truth for their owned lanes
- the same applies to `database_files`, `model_files`, and `service_foundation_bundle.files`
- extraction materializes canonical file content from those typed fields before
  task/save admission; packaging consumes the admitted serialization
- workers with typed file fields omit duplicate source copies. Internal
  `code_files` entries are the result of materialization.

---

## Bundle Rules

Partial AppSchema repairs overlay the existing page inventory by canonical page
name, preserve unchanged routes, and publish the rendered file overlay back to
the same validation bundle. A corrected page on disk is not sufficient if the
export gate still sees stale context.

Every task writer that edits an existing artifact receives `generated_files`
through its declared agent context view, including ModelAgent. Schema patches
preserve exports consumed by unchanged files. Runtime module-import failures
enter the existing bounded ServiceAgent repair lane; that lane returns directly
to AppValidationAgent instead of regenerating unrelated UI or adapter files.

Page HTTP bindings, including nested form and modal actions, must resolve to
HTTP-visible module actions. Omitted/null `api_surface` means authenticated API
access; `internal` and `admin_internal` are not browser endpoints. Keep declared
permissions and user ownership when correcting exposure; do not make the action
public to bypass authentication.

Optional event manifests remain explicit. When a task owns `contracts/events.yaml`,
ConfigMiddlewareAgent receives the exact event/action bindings from the approved
plan's `event_flows`, even if the task's prose does not repeat them.

Service implementations emit declared events with `await ctx.emit(event_type,
payload)` after persistence, not `ctx.events.publish(...)`. The module quality
gate rejects access to that nonexistent event bus. Input constraints belong in
the closed action request contract where supported. Additional business checks
such as nonblank names run in service code before mutations and raise
`mozaiksai.core.runtime.ModuleInputValidationError` for `INVALID_PARAMS`/HTTP 400.
Raised with one plain string, that string is the reason the caller of the
module's HTTP route receives as `detail.error` (`ModuleResult.caller_reason`),
with control characters removed and the length bounded to 300 characters, so
it is written for the person who sent the input and never carries another
record's data. Any other exception shape gives the caller only the generic
message. `ModuleResult.error`, the server log and the dispatch audit keep the
generic `INVALID_PARAMS` text. The executor does not classify arbitrary
`ValueError` bugs as client mistakes. Expected ownership denials use `PermissionError` so
the module API returns a permission response instead of an internal error.

`api_surface` is a finite runtime contract. Omitted/null is distinct from the
invalid string `"null"`. Explicit form submit payloads must bind every declared
field that the form submits. `SummaryStrip` and `MetricCard` may declare
`api_endpoint` for live module-backed values through the same authenticated
data loader as tables.

Scoped coding repair validates the full staged baseline plus changed files,
not just a patch or an unrelated indexed workspace. When using fallback checks,
Mozaiks page validation also resolves module action references and rejects
unsupported primitive configuration. A source validation failure blocks artifact
creation. Explicit validation skips remain skips, not proof of functionality.
The result message distinguishes a staged patch from a failed, ineligible, or
planned repair; staging never implies promotion or successful live acceptance.

Do:

- keep ordinary persistent pages declarative; preserve stateful interaction through
  the existing `custom_react_page` contract when primitives cannot express it
- stack primary record tables below page headers with `layout: full-width`;
  `grid` means peer top-level columns, not full-width rows
- keep shell content separate from shell styling
- reuse ThemeCapture output when available
- deep-merge generated theme/shell patches into canonical runtime files

Do not:

- generate raw React files for persistent pages by default
- emit custom page React outside `AppSchemaOutput.custom_route_bundle`
- place header/footer action content in `theme_config.json`
- place spacing/padding/density tokens in `shell.json`
- place reusable media inventory in `theme_config.json` or `shell.json`
- route visual shell concerns through AgentGenerator

---

## Why This Exists

Without this split, AppGenerator either under-specifies visual/media control or mixes styling, shell behavior, and asset inventory.
The contract above keeps bundle generation deterministic, keeps ThemeCapture reusable, and gives the runtime a stable set of artifacts to consume.

### Service dependencies and mutation order

DesignDocs chooses module boundaries around business invariants. One module may
own multiple collections whose lifecycle requires synchronous conditional claims,
linked writes and recovery. Separate record types do not require separate
modules, and one module does not imply a multi-document transaction. AppGenerator
preserves the approved ownership; changing an already approved decomposition
requires design review without dropping business rules, roles or pages.

An approved cross-module service dependency uses the existing
`modules.<module_id>.backend.service` import path and its admitted function
signature. The runtime loader binds `modules` to the active workspace and any
explicitly composed defaults. Dispatched handlers have separate synthetic
package roots, so deriving a sibling path from `__package__` is not a supported
import convention. Calling an internal service function preserves the original
context; it does not grant permissions, create another action dispatch, or change
the action's declared event authority.

Each event's producer must match its declaring module. Importing another
module's service cannot publish that module's events under the caller's context;
copying foreign event declarations or retagging their producer is not a repair.
Declared events/reactions are the existing loose-coupling contract when they fit
the approved lifecycle. A design requiring synchronous foreign action authority
without an exposed dispatcher must be reported for review, not implemented with
an invented context method or a silent lifecycle reorder.

Generation preserves the approved order of conditional claims and dependent
writes, including the authoritative record values, stable operation identity and
permitted recovery states. A result's unique index does not by itself prevent a
concurrent edit or cancellation of the source record. Exception cleanup also
does not establish recovery after process interruption. Missing dependency or
persistence contracts must be reported to their owner. These are generation
instructions: source review and runtime concurrency/recovery checks still need
to establish that the emitted implementation follows them.

### Interactive page materialization

`AppBuildPage.ui_surface` determines the required page artifact: a declarative
page uses `ui/pages/<route-derived-stem>.yaml`; a custom page uses
`ui/pages/custom/<route-derived-stem>.jsx`. New-app plan review keeps all custom
pages, `ui/route_manifest.json`, and `ui/index.js` under one page-bundle worker so
the shared registry cannot be split across concurrent writers. This does not
give that worker ownership of shell components or other frontend source.

Task admission and assembly both bind each owned custom page to its exact
approved route and canonical page file through the generated registry. New
custom registries reject additional routes absent from the plan. The shared
sign-in and callback entries composed from a validated `config/auth.yaml` and
`app.json.authRequired=true` remain owned by the auth contract: each must match
that owner's exact route/component/metadata projection and occur once. A matching
URL or component name alone does not authorize another custom page. Rejection
feedback names the approved custom routes and the auth owner without removing
required app behavior. Scoped
revisions may retain unchanged route entries from the hydrated baseline; pack
templates outside the task remain under their existing pack ownership. Failed
tasks still reach the partial-bundle acceptance gate for actionable repair.

When an original task's bounded correction fails during assembly recovery, the
existing validation policy runs again before the assembly terminal guard. It
may select a separate accepted task's owned repair; accepted batch outputs are
retained rather than regenerated. Exhausted or unchanged repairs terminate with
the original assembly cause and repair diagnostics in `app_build_failure_message`.
The existing attempt cap and no-progress guard remain authoritative.

Both the standalone save tool and task-batch materializer validate custom page
file ownership through `generator_support.code_files.validate_custom_page_files`
and use the same route manifest, component registry, and page file renderer.
For a custom page whose only use of the identifier `PageFrame` is as a JSX tag,
the renderer supplies its named import from `@mozaiks/chat-ui`. Existing bindings,
ambiguous scopes and invalid syntax stay unchanged.
The registry is derived from typed `page_files` and their registration keys;
agents do not supply an extra `ui_index` field or put `ui/index.js` or
`ui/route_manifest.json` inside `page_files`. Non-page and traversal paths are
rejected before rendering, with feedback to omit the invalid entry while
preserving the approved page source and route. No authored source is silently
discarded. Bundle scanning and UI auditing resolve each registry key through
the same registered binding and import resolver. A key such as `Main` may import
the approved `ui/pages/custom/main.jsx`; it does not imply `Main.jsx`. Missing
registrations, unresolved bindings, and missing or wrongly cased import paths
remain validation errors. Timers with start/pause/resume/reset, canvas interactions, and
playable controls require real React behavior when no shipped primitive provides
it. A static Metric cannot substitute for that behavior. Contract checks do not
prove those interactions work: browser acceptance must exercise them.

Custom React guidance uses the shipped component API: DataTable actions dispatch
through `actions`, selection, and `onAction(actionId, selectedRows)`, not column
render callbacks. State updaters stay pure; asynchronous mutations and timers
belong in event handlers or effects with cleanup. An exactly-once persistence
requirement needs a declared stable operation identity and backend idempotency;
component state alone cannot establish it across retries or reloads. Missing
action contracts require repair by their owner, and failed saves remain visible
with a retry action. These are generation instructions, not proof that emitted
code complies: browser/runtime acceptance must verify the actual controls,
failure recovery, and persistence behavior without weakening the approved scope.

## Interrupted final service task

If the process stops after dispatch but before receiving a usable result, the
provider may already have charged for that attempt. Studio pauses the parent
turn with `TASK_BATCH_RECOVERY_REQUIRED`. Reopening the chat cannot authorize
another attempt. Keep the original usage reservation until separately reconciled.

For a local genesis build, an operator with access to the Studio database can
provide a replacement when the only remaining task is a first-attempt
`business_services` task. Stop the Studio worker and use the original checkout,
Factory workflow root and Mongo configuration. Preserve a database snapshot.
Review the source in the local `ServiceOutput` JSON file before admitting it.
Only the interrupted task's declared Python files are eligible. Never use
an untrusted submission or expose this command as a web endpoint.

```shell
python -m scripts.recover_app_task --app-id <chat-app-id> --chat-id <chat-id> --build-id <build-id> --task-id <task-id> --submission <service-output.json>
```

The default operation validates the replacement and prints an approval digest
without advancing the channel. Inspect the preserved tasks, file list, next
agent and build identity. To commit, repeat the same command with
`--approve <digest>`. Both operations acquire the distributed chat lease,
hydrate the active AG2 channel, and check the owner, active build, plan,
inventory, dependency graph, contract fingerprint and accepted file hashes.
An approval binds one checkpoint and one normalized result.

One AG2 packet records the operator-supplied output and advances the original
turn to the declared successor. The original attempt count and unknown outcome
are retained. A second submission is rejected. No provider client is started.
Subsequent Studio continuation may call downstream agents. The completed
batch still requires normal assembly, validation and app acceptance.

### Recover an exhausted partial batch without provider calls

When the planner has already emitted its reply, a failed Studio chat can
have a saved `partial` batch and a build marked `needs_revision`. Stop the
worker, preserve a database snapshot and review the local replacement
sources before running this command against the selected local build.

```shell
python -m scripts.recover_app_task --app-id <chat-app-id> --chat-id <chat-id> --build-id <build-id> --failed-batch --submission <outputs.json>
```

Supply a JSON object keyed by the exact failed task IDs. Each value must
match its assigned worker's structured output. This path admits only
exhausted `execution_failed` service and custom page tasks with accepted
prerequisites, no rejected output and no pending or in-flight batch tasks.
The provider may still have an unsettled request. Keep its reservation.
The tool checks both the saved session and the AG2 log. It validates the
complete set through normal file admission. For unseeded page provenance
it uses the saved planner packet time so repeated reviews agree.

Inspect the report and repeat the same command with `--approve <digest>`
to append one context update. This preserves the planner reply, cursor,
accepted outputs, failure history and attempt counts. Replacement outputs
are marked `operator_supplied`. The failed session remains an audit record.
Continue from the recovered AG2 context through assembly and validation
before accepting the app. Recovery never updates the provider ledger,
authorizes another request or proves that a timed-out request was unbilled.






