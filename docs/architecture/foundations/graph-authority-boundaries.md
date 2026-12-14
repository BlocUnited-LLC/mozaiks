# Graph Authority Boundaries

Mozaiks treats the Context Graph as the relationship artifact inside the App
Intelligence Plane. This is the context graph intelligence layer, not a graph
database as the runtime source of truth.

The in-repo canonical graph snapshot is `AppContextGraph`. It is built from
source refs, accepted or staged `ArtifactVersion` records, generated bundle
files, workflow bundle files, discovery evidence, ownership boundaries,
validation evidence, and refinement history. Refinement Engine tools use it to
select context, explain impact, rank candidate files, and prepare compact LLM
context packs.

When source files are available, graph retrieval is backed by a
`SourceContextBundle`: a bounded, redacted source corpus with file contents,
chunks, symbols, imports, scan health, and parser status. The bundle carries the
actual code evidence; the graph carries relationships over that evidence.
`AppIntelligenceSnapshot` is the primary intelligence layer over that graph. It
summarizes architecture, capabilities, ownership, integrations, data surfaces,
risks, and agent context policy without copying raw source into prompts.

Code indexing uses Tree-sitter as baseline parser infrastructure, with
deterministic language-native fallbacks only for runtime resilience when a
parser package is unavailable. Parser choice changes extraction depth; it does
not change graph authority.

FalkorDB or another graph database may be used as a backend mirror for
large-scale graph querying and Studio visualization. FalkorDB is recommended for
production-scale code-context deployments, but the mirror must carry the same
version, checksum, provenance, and stale-state metadata as the canonical
snapshot.

## Authority Matrix

| Graph | Source of truth | Runtime critical? | FalkorDB role |
| --- | --- | --- | --- |
| `artifact_dependency_graph` | `factory_app/workflows/extended_orchestration/extension_registry.json` | Yes, for artifact invalidation and refinement impact | Optional backend mirror |
| `workflow_sequence` / handoffs | Registry `workflow_sequences[]` and `transitions[]` | Yes, for phase routing and context handoff | Optional backend mirror |
| Workflow-local agent transitions | Workflow `transition_graph.yaml` and loaded AG2 handoffs | Yes, for agent transitions within a workflow | Optional backend mirror |
| Task-batch execution DAG | Workflow `extended_orchestration/task_batches.yaml`, approved task inputs and dependencies, and durable task checkpoints | Yes, for task readiness, execution, and recovery | Inspection only |
| Refinement Engine refinement impact graph | `factory_app/refinement_harness/config/harness.yaml`, artifact metadata, app context policy, and artifact dependency config | Yes, for refinement routing and stale artifact decisions | Optional backend mirror |
| `AppContextGraph` / App Intelligence relationship layer | Source refs, accepted or staged `ArtifactVersion` records, discovery snapshots, generated bundle files, ownership boundaries, validation evidence, and Refinement Engine app context records | No for runtime execution; yes for LLM context quality, scope selection, impact explanation, and Studio inspection | Preferred optional backend mirror |
| Module event/reaction/notification graph | Module contracts plus the runtime module event dispatcher | Yes, for module action side effects, event reactions, and notification dispatch | Optional backend mirror |
| UI route/component graph | `ui/route_manifest.json`, `ui/index.js`, admin registry files, and frontend component registry | Yes, for route rendering and app shell composition | Optional backend mirror |
| Integration readiness graph | `AppBuildPlan`, app-scoped connector store, and connector vault backend | Yes, for build readiness and secret ownership | Redacted optional backend mirror |
| App registry / build lifecycle graph | App registry records, artifact store, and build lifecycle records | Yes, for Studio management state | Optional backend mirror |

## Workflow Topology Projection

The shared Context Graph builder projects the snapshot's canonical
`workflows/extended_orchestration/extension_registry.json` through the runtime
registry parser. A Factory source snapshot may contain the same registry under
`factory_app/workflows/`. The registry is a configuration source, never a
workflow named `extended_orchestration`.

Declared workflows use `workflow` nodes and prerequisite `depends_on` edges,
preserving the registry's required/optional gating and app/user scope. Declared
input names and source selectors enrich that same edge as `input_bindings`;
the graph stores neither the output values nor a second handoff policy. Sequence
and transition definitions use `config` nodes with explicit contract roles;
sequence membership edges carry zero-based `step_indices`. Siblings with the
same index share a phase. Membership does not create prerequisite edges or
claim that results have been merged. Registry artifact dependencies use
`artifact` nodes with `contract_role: artifact_family`, distinct from nodes
representing observed build versions. Version lineage and actual consumed
inputs come from pinned `BuildRecord` records and `canonical_inputs_version`,
not from these family declarations.

Every projected relationship retains its source path, registry checksum,
snapshot source reference and build version. Unknown references or malformed
registries produce no topology and mark the registry file's parse coverage
failed. An overlay uses the existing merge rules only when the default registry
bytes are also present in the snapshot; an unavailable base marks coverage
partial. Indexing never substitutes the running host's registry for missing
snapshot evidence. Verified workflow archives mount their declared workflow
folders and registry under `workflows/` before this shared indexing step.

After an app export, Factory composes the verified app archive with only the
workflow version in that saved app's `canonical_inputs_version`. The existing
indexer merges those projections and the greenfield registrar persists the
current graph, source corpus and intelligence with both artifact/source refs.
Workflow file nodes and dependency edges retain the workflow artifact's own
version and provenance, including explicit historical carry-forward pins;
indexing never queries a newer workflow as a substitute. Unknown, foreign or
corrupt pins do not publish a partial current app graph. A workflow-only export
may publish a named, non-current hybrid context through the same index owner;
it does not claim that a complete app exists. Approved empty workflow
partitions retain their exact artifact pin without creating workflow nodes.

This projection supports inspection and context retrieval. Runtime loading,
prerequisite enforcement, sequence advancement, permissions and artifact
invalidation continue to read their canonical owners directly.

## Context Graph Boundary

`AppContextGraph` is the canonical graph contract for factory and Studio
context. It may describe:

- app, artifact, source-ref, file, config, page, component, module, workflow,
  agent, tool, symbol, integration, data entity, risk, and staged patch nodes
- contains, declares, defines, imports, renders, calls, reads, writes,
  references, produces, consumes, triggers, replaces, wraps, and dependency
  edges
- source file paths, artifact version ids, checksums, indexed timestamps,
  ownership class, and stale status for audit

This graph is the relationship layer for:

- code-context retrieval
- prompt injection
- graph-aware coding scope selection
- symbol-level refactor impact analysis
- related file and symbol discovery
- brownfield adoption mapping
- refinement impact explanation
- Studio inspection and build-sequence UX

## App Intelligence Pipeline

The app-aware coding system is built in five layers:

1. Shared AppContext indexing:
   - `mozaiksai.core.app_context.indexer` selects the canonical source scan or
     artifact workspace file map.
   - It builds the redacted `SourceContextBundle`, deterministic
     `AppContextGraph`, parser status, scan health, and persisted context
     artifacts.
   - Workflows and refinement tools consume this indexed context instead of
     assembling separate code-context payloads.
2. Deterministic syntax extraction:
   - Tree-sitter as the baseline parser path for supported languages.
   - Python AST and conservative JavaScript/TypeScript parsing as resilience
     fallbacks when a parser package is unavailable.
   - Outputs file nodes, symbol nodes, imports, references, and call edges.
3. Mozaiks contract mapping:
   - maps files and symbols to module handlers, services, repos, policies,
     schemas, page components, workflow tools, agents, and declared module
     actions
   - links declared module actions to their implementing handler symbols with
     `implements_capability`
4. App Intelligence synthesis:
   - builds `AppIntelligenceSnapshot` from the source corpus and graph
   - summarizes architecture, capabilities, ownership, integration surfaces,
     data surfaces, risk hints, and agent context policy
   - never stores full source text
5. LLM semantic annotation:
   - receives a bounded request built from deterministic graph facts
   - may tag symbols with purpose, domain concepts, side effects, invariants,
     risk, and likely tests
   - is advisory metadata only and never becomes the authority for execution,
     routing, permissions, persistence, secrets, or promotion

It is not the authority for:

- request routing
- workflow execution
- AG2 handoffs
- module action execution
- event dispatch
- permission or entitlement enforcement
- payment or billing enforcement
- connector secret storage
- generated app database access
- UI route rendering
- artifact current/draft/promotion state

Those decisions continue to read canonical contracts and stores directly.

## Factory and Refinement Inputs

The [deterministic engineering context ADR](../../adr/0008-deterministic-engineering-context.md)
describes the separation between indexed evidence and model judgment.
Factory starts with pinned upstream artifacts and declared build-context assets.
The approved AppBuildPlan describes the intended outputs, file ownership, and
task prerequisites. The [task-batch runner](../../../mozaiksai/core/workflow/task_batches.py)
uses those prerequisites to admit tasks and to verify accepted outputs before
recovery. A stale artifact is a lineage or input problem handled by the
refinement policy and artifact-family graph. Recovering a task in the same
batch instead verifies the approved inputs and accepted prerequisite output
digests. A failed task can be retried while retaining accepted outputs whose
evidence still matches.

For example, when a service task owns a module's `backend/handler.py` and
depends on the task that owns its `module.yaml`, [module action closure](../../../mozaiksai/core/workflow/generator_support/module_write_actions.py)
checks the handler class and final action method names before accepting the
manifest. An impossible Python name rejects the manifest task. The service
and other dependent tasks wait for the correction. Independent accepted
work retains its digests. A valid method missing from the implementation
belongs to the handler owner.

For a planned declarative table, [query validation](../../../mozaiksai/core/workflow/generator_support/page_data_bindings.py)
checks the read contract before the page task starts. Server paging supplies
`page`, `page_size` and `search`. An extra required filter blocks the contract.
If that filter is essential, revise the plan to supply it. Keep access
restrictions intact. Custom React pages can supply their own inputs.

For a page write, an explicit payload replaces the renderer's default form
or row values. [Page action validation](../../../mozaiksai/core/workflow/generator_support/page_action_bindings.py)
checks its keys against the action's required inputs. For example, if a
create action requires a title and status, a title-only payload goes back
to the page owner. The page can send an approved initial status without
asking the user for another field. Factory never guesses an enum default.
A module repair cannot add a required input that breaks a previously
valid explicit payload on a page outside that repair.

After assembly, the [module loader](../../../mozaiksai/core/runtime/app/module_loader.py)
reports the source of a rejected manifest separately from the error text.
The load probe and smoke check use that same path. For example, invalid
`contracts/reactions.yaml` goes to its explicit owner or the module task
allowed to emit that companion. [Repair policy](../../../factory_app/workflows/AppGenerator/tools/repair_policy.py)
requires a unique eligible owner and accepted evidence. An unknown source
stays blocked. A repair overlays the bundle and reruns validation without
reopening accepted tasks.

The refinement harness loads the selected build and uses its source corpus and
graph to rank candidates. The existing
[DependencyGraphAgent](../../../mozaiksai/control_plane/implementations/dependency_graph_agent.py)
assesses that evidence at the graph checkpoint. The serialized request and
graph evidence fit within 16 KiB and include up to 24 files and 40 edges. The
evidence builder flags incomplete coverage. The model recommends candidate
files and tests. The scope decision and worker enforce authorized paths
against the verified build. Factory task owners receive their declared inputs
and write paths, and deterministic validation checks their outputs before
promotion. Prefer extending an existing build-context asset or approved task
when customizing Factory. Project only evidence needed by the receiving
checkpoint or task.

For example, renaming a metric backed by an existing action can be a scoped
page patch. Changing who can read the records changes the app contract and
requires design review. Verify that the patch changes only its approved page
and renders the existing metric in preview. For the contract change, verify
the declaration, owning task, and allowed and denied behavior with distinct
signed-in users.

For prompt bloat, capture actual provider input usage by agent, attempt, and
phase, including scope confirmation and retries. Compare the same request and
pinned build before and after changing a projection. Inspect repeated source
excerpts, routing state, catalogs, and prior turns in the actual request.
For a failed build, record the first blocking validator, owning task, and
output path before examining downstream errors. Keep the build ID, archive
digest, selected paths, graph coverage, and accepted-output evidence with the
receipt so results can be reproduced. The
[AppGenerator context-debt audit](../workflows/appgenerator-context-debt.md)
is historical. Reconfirm its findings against current source and a measured
run before treating them as current costs.

## Backend Rules

The default OSS implementation can build and query `AppContextGraph` snapshots
without a graph database. FalkorDB should be recommended production
infrastructure for larger graphs and interactive inspection, but it remains a
mirror because canonical context must be rebuildable from source refs,
artifacts, and AppContext records.

Any graph backend must:

- mirror canonical `AppContextGraph` snapshots instead of inventing a separate
  schema
- preserve artifact version ids, source refs, checksums, indexed timestamps, and
  stale status
- never store connector secrets, raw API keys, tokens, passwords, credentials,
  or private payloads in graph storage
- fail as an unavailable context index without changing runtime behavior
- avoid proprietary provider or hosted-product examples in OSS docs, prompts,
  tests, and schemas

## Build-Sequence UX

The build sequence should surface the Context Graph as managed context rather
than asking users to choose an implementation detail.

Recommended UX:

1. During greenfield generation, show "App Intelligence indexing" as an
   automatic post-artifact step after `workflow_bundle` and `app_bundle`
   creation.
2. During existing-app adoption, show discovery evidence flowing into the
   current `AppContextVersion`, graph snapshot, and intelligence snapshot.
3. In review and refinement, show affected pages, modules, workflows, files,
   symbols, and risks before a patch is staged.
4. In settings, show the active graph backend:
   `embedded`/artifact-backed for local and small installs, `FalkorDB` for
   production-scale deployments when configured.

Users should not need to understand FalkorDB to build apps. They should see App
Intelligence and Context Graph indexing. Operators can configure FalkorDB as
the backing graph engine when they want larger-scale graph querying or
visualization.

