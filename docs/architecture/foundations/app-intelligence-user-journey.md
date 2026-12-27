# App Intelligence User Journey

This is the product-facing lifecycle for source-backed app building in Mozaiks.
It applies to generated apps, imported repositories, and ongoing refinement.

## Canonical Flow

```text
create/import app
  -> index source
  -> build graph
  -> generate/refine
  -> validate
  -> review diff
  -> promote
```

Mozaiks should make this lifecycle visible in Studio. The user should never
wonder whether the system is reading source, waiting for a repo clone, blocked
on context, editing files, or validating a staged change.

## Create Or Import

Greenfield apps start from the build workflow. Imported apps start from a repo
or local workspace.

The import surface collects:

- repo URL
- branch
- private repo auth connector, when supported by the hosted product
- monorepo path
- ignored paths
- source size limits
- re-index intent

ExistingAppDiscovery may read a private GitHub repository with the token resolved
for that discovery session. It does not use a server-wide `GITHUB_TOKEN` or
`GH_TOKEN` as fallback authority for a user's repository request.

Studio creates or updates the app registry record first. Then it starts a
source import and App Intelligence index job. The app overview becomes the
visible transition surface while the job runs.

Local Studio must materialize that registry state from the workflow lifecycle
event even when hosted build-event delivery is not configured. Imported apps
therefore show up in `/apps` as soon as discovery starts, with the active chat
and workflow recorded for resume.

## Index Source

Indexing is a background job with explicit phases:

| Phase | Meaning |
| --- | --- |
| `repo_clone` | Clone or prepare the requested source |
| `workspace_scan` | Select supported files through the shared scan policy |
| `source_index` | Build the redacted source bundle |
| `symbol_parse` | Extract symbols, imports, routes, components, and source chunks |
| `context_graph` | Build and persist deterministic relationship facts |
| `app_intelligence` | Synthesize the compact app overview for agents and Studio |
| `ready` | Register the current `AppContextVersion` |

The job state is durable enough for Studio refreshes and API consumers. Public
payloads must not expose absolute workspace paths, raw credentials, or secrets.

## What Agents Receive

Agents do not receive full repositories as prompt text. At each checkpoint, the
context selector chooses:

- app summary
- relevant graph nodes and edges
- likely files
- exact source reads through source-context tools
- stale-context warnings
- validation commands and risk hints

The agent prompt receives compact context first. Exact files are retrieved only
when the workflow or refinement checkpoint has selected them.

## What Studio Shows

Studio shows a source-context panel before edit-heavy workflows proceed:

- readiness: missing, queued, indexing, ready, stale, degraded, failed
- current phase and progress
- detected primary framework
- indexed file count
- graph node and edge counts
- detected frameworks
- validation commands Mozaiks can run
- warnings such as skipped files, stale context, missing tests, or parser issues

This panel is not documentation text inside the build workflow. It is the
operational status of the app context that agents can use.

During Existing App Discovery startup, Studio must show a persistent chat-feed
progress card while App Intelligence is indexing. The card updates in place and
keeps completed stages visible:

- connect to codebase
- read app signals
- choose safe files
- load source files
- parse code structure
- build the relationship graph
- prepare the agent brief

The user should see a current stage, percent complete, and any blocked or
warning state without waiting on a blank chat. After the ready state, the
chat-feed progress surface collapses into a compact completed marker while
ExistingAppDiscovery emits its workflow-owned App Intelligence artifact-panel
surface. The first discovery-agent message should translate that context into a
feature-first product readout, with indexing coverage as supporting detail.

## Generate Or Refine

Once the current context is ready, AppGenerator, AgentGenerator, existing-app
adoption, and refinement checkpoints all use the same App Intelligence Plane.

Greenfield generation indexes the generated app bundle before future edits.
Repository imports index the selected source root before adoption or refinement.
Refinement reuses the current context and reads exact files only after the
scope is selected.

For existing apps, the post-discovery build path choice must be plain-language:

| Choice | Use when | Code ownership |
| --- | --- | --- |
| Add AI Workflows | The user wants Mozaiks AI help without changing the current product. This should be the recommended default for most existing apps. | Existing app remains source of truth; Mozaiks adds app-aware AI workflows, chat surfaces, and only the safe adapters those workflows require. |
| Build App Features | The user intentionally wants deeper product capability beyond AI workflows. | Only explicitly approved surfaces become Mozaiks modules, workflows, pages, data contracts, or extended functionality. This is not a whole-repo rewrite by default. |

## Validate

Validation is framework-aware and evidence-backed:

- run detected lint, test, typecheck, build, or framework-specific commands
  when available
- choose executable commands from App Intelligence framework detection, not
  from model-suggested shell text
- run install commands only when explicitly requested
- fall back to syntax checks, schema validation, manifest validation, source
  read checks, and artifact integrity checks when commands are unavailable
- persist validation status with the staged artifact and show validated,
  skipped, or failed results to the user

Tree-sitter provides code facts. Framework detection and manifests provide
validation commands. Runtime artifacts and data contracts provide product and
behavior context.

Studio exposes the first source-backed validation action from the App
Intelligence panel. It uses the latest indexed source root, runs inside an
isolated copy, and returns a compact result with command status, fallback
checks, warnings, and bounded output tails. Refinement paths should use the same
runner after staged files are ready. The proposed files are overlaid into the
isolated validation workspace so review is based on the edited source, not only
the pre-edit index.

### Bind generated journeys to the graph

AppGenerator assembles `config/journeys.json` after page compilation. For each
new journey without graph IDs it looks up the exact `start_route` in a bounded
index of the final schema pages and route manifest. It records a page node only
when one validated page with one source file resolves. An app with one schema
page and no manifest can also use its declared `app.json` startup landing route
when the journey omits a route. Factory preserves explicit IDs and leaves
carried journeys alone. An unresolved journey without IDs stays in every run.
A declared route must still exist in the manifest or on a valid schema page.

A validated schema page has the same app-relative graph ID in a Factory export
and a standalone workspace. Its file node retains the exact source path, such
as `ui/pages/checklist.yaml` or `app/ui/pages/checklist.yaml`. Compare snapshots
with the same root. Duplicate sources for one schema keep the full catalog.
All journeys on this page depend on the same page node. A heading change can
therefore select creation, editing and search together. A second page with no
dependency on the changed file can stay outside the recommendation.

The source corpus uses a bounded Tree-sitter pass to locate sensitive JavaScript
and TypeScript literals before graph extraction. This preserves syntax such as
arrow functions and comparisons. If sensitive code cannot be parsed reliably,
the corpus withholds the file contents and the index reports incomplete
coverage. Use the full catalog in that case.

### Compare journey impact with full validation

Use two complete `AppContextIndex` snapshots from the same app and its
`AppJourneyCatalog` to see which journeys a change may affect. For example,
given the original and edited file maps and their artifact version IDs:

```python
from mozaiksai.core.app_context import index_file_map, report_journey_impact

before = index_file_map(app_id=catalog.app_id, artifact_version_id=old_id, file_map=old_files)
after = index_file_map(app_id=catalog.app_id, artifact_version_id=new_id, file_map=new_files)
report = report_journey_impact(catalog, baseline=before, candidate=after)
print(report.model_dump_json(indent=2))
```

The report compares the original scans in memory. It returns version IDs,
graph digests, changed paths, warnings and one representative match per
changed file for each affected journey. It omits source text and task
instructions. A form at `/tasks` can call an action declared in a changed
module. The report lists the inbound edges in traversal order, starting at
the changed file and ending at the journey’s matching node.

When a validated page calls an action declared exactly once in its module’s
manifest, the graph links the page to the module as well as the page file
to the manifest. For example, a change to `modules/tasks/backend/repo.py`
can reach the checklist through the module that contains the file and the
page that calls it. The report shows `contains → calls` in traversal order.
All journeys bound to that page can be affected, even if only search fails.
An endpoint in prose or a payload supplies no such evidence. The graph
omits the inferred link if the manifest is ambiguous or different page
files or module directories share a node ID. Uncovered changes retain
the full catalog.

The graph reads the route manifest’s `pages` list. For a `SchemaPage` entry,
the schema file name identifies the validated page even at an alternate URL.
A missing or ambiguous schema keeps every journey in the recommendation.
An exact `start_route` can add evidence alongside declared `graph_node_ids`.
Journeys without declared nodes always stay in the recommendation. Missing
baselines, incomplete or unverifiable scans, stale graphs, removed links,
route manifest edits and changes without coverage keep the full catalog.
The comparison traces up to 16 files independently so two edits reaching the
same page can both be explained. Larger edits keep the full catalog. Supply
complete inputs since the index cannot detect files omitted by the caller.

This comparison is advisory. Run the full suite and compare its results with
`report.selection.journey_ids` for the same candidate. A match does not prove a
journey passed. Record failed and unreached journeys separately. The report
cannot schedule retries, skip checks or authorize promotion.

### Distinguish forms on one page

When a trusted test runner has exercised every baseline journey independently,
it can supply `JourneyActionCoverage` to `report_journey_impact`. Each journey
needs fresh state. Keep fixture writes and observer requests separate from the
user flow. Record successful UI module paths and the IDs of **all** forms
inspected or used, including read-only assertions and canceled interactions.
An empty set of observed submissions cannot establish that no form was used.
Omit coverage if the runner cannot attest to complete observations.

Capture the app, artifact version, graph digest and `catalog.catalog_sha256`
at baseline execution. Reuse those recorded identities at comparison time.
Do not reconstruct stale receipts using a new graph or catalog. Keep the
observations outside the generated bundle and exclude payloads and headers.

```python
from mozaiksai.core.app_context import JourneyActionCoverage, report_journey_impact

coverage = JourneyActionCoverage.model_validate(trusted_baseline_receipt)
report = report_journey_impact(
    catalog, baseline=before, candidate=after, baseline_coverage=coverage,
)
```

The receipt includes `app_id`, `artifact_version_id`, `graph_digest`,
`catalog_sha256`, `independent`, `passing_journey_ids`,
`action_paths_by_journey` and `form_section_ids_by_journey`. Key both maps
by journey ID. Use exact paths such as `/api/modules/tasks/add` without
query strings. Include an empty list for a journey with no form interactions.

The graph records where a validated page calls each declared module action.
If the only edit changes one identified form's copy or literal string defaults
in its submit payload, the report checks the same unique submit location in
both snapshots. For example, a change to the add form can select only Create,
while a change to a shared update form can select Edit and Complete. Matches
for a submit follow the changed file back to its page via `generated_from`
and then forward via `calls` to the action. A journey inspecting the form
without submitting retains its page match.

Changes to bindings, form structure, shared headings or multiple files use
the usual graph comparison. Missing, stale or ambiguous evidence cannot
narrow the page recommendation. Always-run journeys remain included. The
runner and promotion gates continue to require their normal validation.

### Trace a backend edit to an action

With the same complete baseline, a change confined to one async method or
function body in a module's handler, base handler, service or repository can
resolve to an action. The comparison follows resolved symbol calls back to
the handler in **both** indexes. It checks the concrete handler or its direct
base, the manifest's method binding and the unique action declaration. The
match names the action node and reports the file's containing module and that
module's declaration (`contains → declares`). Shared helpers, ambiguous calls,
unrecognized dispatch and changes spanning functions keep the broader
recommendation.

For generated public record checks, Factory knows which operation each check
performs. It verifies the observed UI paths against the page's bindings and
accounts for setup separately. An update can select just the edit checks.
Changing create can affect every check because the other journeys create
their own fixtures. A custom or private journey can gain an action match
without losing its broader coverage. Generated operation details stay in
the host and cannot be supplied in an authored journey catalog.

For example, a searchable table uses the same list action for initial load,
refresh and search. Only the generated search check verifies a nonempty
filter and then clears it. An edit to the value of a single filter assignment
inside an unchanged positive `if search` guard can select just that check
when the handler and service pass the argument through unchanged. Editing
the guard, pagination or shared list result keeps the other readers. The
comparison uses no journey name matching and stores no query values.
Factory still runs every check and reports any failure outside the selection.

### Collect evidence during Factory validation

With `MOZAIKS_APP_BROWSER_CHECKS=1`, AppGenerator checks the accepted
materialization in a sealed local Docker preview. The existing payload check
aborts submissions. It cannot establish that an action saved a record.
After that check passes or has no applicable forms, Studio runs an installed
suite for the exact public app catalog when one is available. Otherwise it
can derive Playwright checks directly from the validated bundle. The same
path runs when export changes the validated snapshot.

#### Automatic record checks

A new app needs no journey file or per-app test package for these checks.
The Studio host still needs its browser validation dependencies, including
Docker and Playwright. Factory builds a temporary catalog in memory from
the indexed page route, page schema, module actions and data contract.
It leaves the sealed app files untouched. It neither loads app-supplied
test code nor asks a model to interpret user goals.

The supported page is a public `record_list` with one text create form
and one server-paged table showing that field. The table must read the
same app-wide collection through its public list action. The form must
submit to the canonical create action. Other create values can be fixed
string enum members. Factory checks create and list, then adds these
checks when their bindings resolve:

- A single-selection table opening a prefilled edit form with a canonical
  update action gets one check per editable text or enum field.
- A searchable table whose collection searches the text field gets a
  partial-match and clear check.

For example, a `books` page can yield `books-create`, `books-list`,
`books-edit-name`, `books-edit-stage` and `books-search`. Tests compare two
synthetic records, selected and untouched IDs, saved values and rows after
reload. The list, search and edit checks seed records separately from the
create form. A broken submit can therefore fail its own check without
hiding the results of the other checks. Ambiguous bindings are excluded.

Look for `check_source: generated` in the journey result. If an app declares
custom journeys without a matching installed suite, those goals remain
unavailable. The automatic report lives separately under `journeys.generated`,
even when a custom goal and an automatic check share an ID.

#### Value Engine action benchmarks

An owner can approve a maximum action count with the concept before the
first build. AppGenerator reads the approved concept pinned by the selected
DesignDocs record. A refinement can use the accepted source's pinned design.
The benchmark compares a single public record check under the
`mozaiks.record-pair.v1` protocol. Enter an exact journey ID such as
`books-create`, or select a unique operation before a page ID exists.

| Selector | Task in a fresh preview |
| --- | --- |
| `@unique-create` | Fill and submit each of two records. |
| `@unique-search` | Isolate one of two records with a partial query and clear it. |
| `@unique-edit` | Edit one field on one of two records and save the change. |

Each completed fill or click by the driver counts once. Setup, network
requests, assertions and reloads are excluded. The driver verifies saved
state after reload. A unique selector needs exactly one matching compiled
check across **all** candidates, including failed checks. Two editable fields
are already ambiguous. Private, custom, missing and incomplete checks cannot
produce a verified count. This measures the scripted route only. It cannot
establish fastest use, adoption or competitor behavior.

App Review displays the saved result from
`app_validation_result.generated_ui_browser.journeys.benchmark`. A previous
measurement must match the selected accepted source archive, preview image,
fixture, protocol and resolved journey. Otherwise the comparison remains
inconclusive. Missing design provenance or disabled browser checks leave the
build without an automated result. A missed target can guide a requested
refinement. It never starts a change or alters the required acceptance checks.

#### Automatic private record checks

For an authenticated app, Factory derives one permission check per supported
`record_list` or `activity_feed` page. It follows the indexed route to a
server-paged table, a text-only create modal and the module's list and get
actions. The app data contract must declare a `per_user` collection owned
by `user_id`. An update requires a matching prefilled edit modal. Role gates,
custom permissions, entitlement gates and ambiguous actions are unsupported.

The [sealed preview](../builder/app-validation-sandboxes.md) uses three
disposable browser contexts in the same test workspace. The owner creates
two records through the UI. A second member must see neither record by
default. If the collection declares `read_grant: verified_teammate`, the
page also needs bound edit, grant and revoke controls. The owner shares one
record, edits it and revokes the grant. The selected member must see only
that row, read the saved edit and lose access after revocation. The third
member must remain excluded.

Playwright checks rendered rows and totals. Separate observer pages verify
persisted values, list and detail access, and rejection of the reader's
update, grant and revoke requests. Only matching action denials count.
A timeout, a missing action or an unauthenticated request cannot prove
isolation. Only successful owner UI requests contribute graph evidence.
Delete and other custom actions remain outside this check.

Look for `check_source: generated_private` and a journey such as
`notes-sharing` or `books-private`. Factory never invokes installed suites
for private bundles. The report is advisory and cannot certify custom goals
or authorize promotion.

#### Custom journeys

For domain-specific goals, the host operator installs a suite in the Studio Python environment.
Register one package entry point in the `mozaiks.factory.journey_checks`
group. Set its name to the full lowercase `catalog.catalog_sha256` and
its value to a Python mapping such as `project_qa.checks:CHECKS`.
For example, in the **host test package** replace the placeholder below
with the digest from `AppJourneyCatalog.from_document(...).catalog_sha256`.

```toml
[project.entry-points."mozaiks.factory.journey_checks"]
"<catalog_sha256>" = "project_qa.checks:CHECKS"
```

The mapping must contain one async function per journey ID. A function
receives a `JourneyProbe`. Use `probe.page` for the user flow and
`probe.observer` for fixture setup and persistence checks. Navigate each
within `probe.origin`. Use `await probe.field(section_id, field_name)`
for **every** form inspected, even a read-only assertion. It resolves a
visible field in the rendered form. Check the declared postcondition and
return `True` only after it holds. A prose goal or a route cannot establish
that postcondition. Keep tests independent of other journeys and keep
executable test code outside generated artifacts.

Each check gets a new sealed preview with fresh state. Factory records
completed successful UI module requests without query strings. It excludes
observer traffic. Every candidate runs the entire applicable suite. See
`app_validation_result.generated_ui_browser.journeys` for the advisory
`selection`, actual `passed`, `failed` and `unverified` IDs and, for a
complete pass, `coverage`. The nested status cannot grant promotion,
skip a check or select a repair task.

On refinement, Factory reads the pinned accepted record again with its
owner and registry checks. A worker can reuse its own evidence for that
record, build, sealed archive, image, graph, check source and catalog. The artifact
version in the comparison identifies the deterministic preview archive.
The accepted record ID identifies the original stored build. Unchanged
export scaffolding such as `requirements.txt` and `.env.example` is compared
separately from indexed app source. Changes to these files or to a binary
asset keep the full selection. Source scan warnings still apply. After a
worker restart or cache eviction, Factory exercises the verified baseline
again before comparing it to the candidate. It never loads observations
from a bundle or a caller-provided validation result.

#### Running affected checks first during a repair

When validation consumes a saved repair, the repair policy records its saved
paths for that pass. With a complete accepted baseline and an impact
selection, Factory first runs journeys the graph links to those paths.
Journeys affected only by earlier edits run with the remaining checks.
Both groups keep their catalog order. For example, a change confined
to a search filter can move the search journey ahead of create and edit.
The baseline itself always runs in catalog order. Missing evidence, a
rejected repair, an unrelated change or a later validation with only repair
history uses the normal order.

The first failed assertion in a prioritized run produces an
`APP_GENERATOR_REPAIR_JOURNEY` log entry after preview cleanup. Its archive
digest and zero-based catalog index identify the check without logging
fixture data. Validation stays pending until the remaining checks finish
or the existing timeout applies. Ordering cannot grant acceptance, schedule
another task or turn an incomplete run into passing coverage.

#### Getting feedback while checks are running

After the first failed candidate assertion and preview cleanup, Factory
checks that the build snapshot and chat scope still match. It uses the
failed journey's graph matches to identify related paths and looks up
task IDs in the completed batch evidence. For example, a failed search
check can point to the module's query implementation while the create and
edit checks are still running. A scoped edit can have related paths and
no verified task. A missed prediction or a full-suite fallback has no
attribution. These associations are leads for diagnosis.

The matching AppGenerator chat can show the declared `journey_failed`
status once per candidate. The event carries no task IDs, file names,
browser output or assertion text. Delivery is best effort with a half-second
timeout. A failed baseline, preview setup or cleanup error, or incomplete
check does not trigger this status. The final advisory report retains
`impact.first_failure` with `journey_id`, `related_paths` and `task_ids`
when space permits. The existing validation and acceptance gates still
decide the build outcome.

#### Comparing predictions with actual results

For each observed candidate, read `impact` beside `selection` in the
journey result. If automatic checks supplement an unavailable custom suite,
use the report inside `journeys.generated`. The graph selects journeys
before Playwright runs the full catalog. A selection means a change could
affect that journey. A selected journey can pass.

- `comparison: measured` means an accepted baseline supported an impact
  prediction and every candidate check produced an outcome.
  `missed_failures` lists failed checks outside the selection. Even one
  such failure means a narrower run would have hidden a defect.
- `comparison: baseline` identifies a first run or unchanged source.
  `inconclusive` identifies incomplete evidence or a conservative fallback.
  Check `baseline.source`, `selection.reason`, `warnings` and `unverified`
  before interpreting failures. For example, `uncovered_change` keeps
  every check when the graph cannot connect a changed file to a journey.
- `changed_files` contains indexed paths. Factory includes a task ID and
  agent only for a unique owner verified against the completed build plan.
  Ownership alone cannot identify the cause of a failed check.
  `imports` shows direct file imports touching those paths in the candidate,
  from importing source to imported target. Each journey records its reason,
  matched nodes and relationships, outcome and elapsed time.
- `execution_order` lists the candidate check IDs as run. Outcome lists
  and the catalog digest remain in declaration order. When a check fails,
  `first_failure_ms` sums preview time through the first failed check.
  This measures time to feedback. The full run still includes every check.
- `candidate_ms` sums the candidate previews, including startup and teardown.
  `outside_selection_ms` measures time spent on checks outside a complete
  prediction. All three durations exclude baseline collection. Earlier
  feedback does not reduce the number of previews or establish a saving
  in total runtime. The browser run cannot attribute generation tokens or model
  charges to an individual check.

A report keeps at most 16 changed files and 16 direct imports. It drops
detail on dense graphs to stay within 16 KiB and sets `details_truncated`.
The complete selection and outcomes remain available. Reports never change
promotion, task recovery or which tests run.

The observer supports these bundles without separately mounted workflow
artifacts. Limits are 16 journeys, 90 seconds inside each preview, 15
minutes overall and 16 KiB per coverage record. A missing or ambiguous
suite, an unsupported bundle, an incomplete baseline or a timeout leaves
the full check set in place. If the advisory status is unavailable or
unverified, treat the evidence as missing.

## Review And Promote

Mozaiks stages edits as reviewable artifacts. The review surface should show:

- changed files
- graph-related impacted files
- validation results
- stale-context warnings
- ownership boundary warnings
- whether the change can be promoted, needs another workflow, or needs user
  approval

Promotion is explicit. Promotion registers the new artifact state and refreshes
or invalidates App Intelligence so later agents do not work from stale context.
Normal accept and promote actions require `passed` validation. `skipped` or
`pending` validation requires an explicit operator override, and `failed`
validation requires revision or rejection.

## FalkorDB And Tree-Sitter Roles

Tree-sitter is the local parser layer. It extracts deterministic code facts such
as symbols, imports, functions, classes, routes, and components.

FalkorDB is the production relationship-query mirror. It should mirror files,
symbols, modules, pages, actions, imports, routes, data contracts, validations,
and artifact/source refs from canonical records. It is not the source of truth.
Artifact versions, source index records, and `AppContextVersion` remain
authoritative.

## Private Repo Boundary

OSS source import supports local workspaces and public HTTP(S) Git repositories.
Private repo import requires a connector-backed credential resolver owned by
the hosted product or operator deployment. Repository URLs must never contain
embedded credentials.
