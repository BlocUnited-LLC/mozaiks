---
title: App Dashboard Contract
status: Authoritative - Pre-Production
created: 2026-07-28
updated: 2026-07-30
depends_on: surface-model.md, platform-navigation-contract.md, ../workflows/workflow-routing-transitions.md
---

# App Dashboard Contract

The App Dashboard is the canonical owner/operator surface every Mozaiks app can
expose. It is not App Zero-specific. App Zero is the richest first consumer, but
the contract belongs in OSS so generated apps, customer workspaces, hosted apps,
and self-hosted apps share the same management model.

## Dashboard Scopes

Mozaiks has two dashboard levels:

| Scope | Canonical route | Purpose |
| --- | --- | --- |
| Workspace Dashboard | `/apps` | Portfolio-level management for all apps owned by a user, team, or workspace. |
| App Dashboard | `/apps/:appId/...` | Focused management for one app. |

The Workspace Dashboard answers cross-app questions: what apps exist, what needs
attention, where cost is coming from, and which shared integrations are ready.
The App Dashboard answers app-specific questions: what is being built, what is
branded, what is launched, who can use it, and what workflows or support threads
need attention.

### Directory Composition

`AppsDirectory`, exported through `@mozaiks/factory-app-ui`, accepts an already
authorized app list and optional `navigationForApp` callbacks. Hosts with a
paged data source can supply:

- `pagination`: `{ page, hasNext, hasPrevious, onNext, onPrevious, onRetry }`;
- controlled `searchValue` / `onSearchChange` and `activeFilter` /
  `onFilterChange` pairs;
- `loading` and `error` for the current request.

With pagination, the host owns querying, cursor state, search and filtering.
The directory renders the supplied page without filtering its rows again,
labels counts as belonging to that page, and provides Previous/Next and retry
controls. Loading preserves the search controls and disables page navigation.
Without pagination, the existing local portfolio search, filters and summary
remain available. The shared component does not define hosted app ownership,
provider calls, or the host's paging API.

My Apps uses the enabled default app portal’s label for its management button
on desktop and mobile. Missing, blank or non-text labels fall back to
“Dashboard”. Hosts can still supply the destination through `navigationForApp`.

## Canonical File

Apps declare dashboard structure in:

```text
app/dashboard/dashboard.yaml
```

At runtime the active app root is already `app/`, so framework loaders resolve:

```text
dashboard/dashboard.yaml
```

The schema version is:

```yaml
schema_version: mozaiks.dashboard.v1
```

When the file is missing, Studio uses the OSS default manifest. App-owned files
can overlay the default with `extends: default` and override portals by id.
The `dashboard/` directory is a canonical app-root plane, and
`app/provenance.yaml` can reference `dashboard/dashboard.yaml` as the app's
dashboard overlay.

## Ownership Boundaries

| File | Owns | Does not own |
| --- | --- | --- |
| `dashboard/dashboard.yaml` | Workspace/App Dashboard portals, panel composition, dashboard actions, workflow launch affordances. | Workflow sequencing, arbitrary route registration, raw React pages, admin module panel contracts. |
| `workflows/extended_orchestration/extension_registry.json` | Workflow registry, workflow sequences, transition routing. | Product navigation, dashboard portals, persistent page IA. |
| `ui/route_manifest.json` | Concrete React route registration. | Canonical dashboard semantics. |
| `admin/admin_registry.yaml` | AdminPortal extension page ids used by module `contracts/admin.yaml`. | First-party Studio/App Dashboard pages. |
| `modules/*/contracts/admin.yaml` | Module-owned admin panels bound to declared module actions. | Cross-app dashboard IA or workflow orchestration. |

The dashboard manifest may reference workflow sequences, but it does not define
them. The sequence must already exist in `extension_registry.json`.

## Manifest Shape

```yaml
schema_version: mozaiks.dashboard.v1
extends: default

workspace:
  portals:
    - id: portfolio
      label: Apps
      route: /apps
      icon: apps
      order: 0
      panels:
        - id: portfolio
          type: app_portfolio_table
          title: Apps

app:
  portals:
    - id: building
      label: Project
      route: /apps/:appId/building
      icon: hammer
      order: 10
      panels:
        - id: project
          type: build_project
          title: Project
```

## Canonical App Portals

The default App Dashboard lanes are:

| Portal | Purpose |
| --- | --- |
| `overview` | App identity, lifecycle, KPIs, next step, and top-level alerts. |
| `building` | The app's Project: where the build stands, its saved build documents, and every version. |
| `branding` | Brand kit, logos, themes, generated media, and promoted brand assets. |
| `launch` | Landing page status, hosting, domains, deployment readiness, and launch workflows. |
| `growth` | Landing-page improvement, marketing campaigns, campaign assets, and growth workflow launch actions. |
| `users` | App users, roles, access blockers, invitations, and policy summaries. |
| `usage` | App-specific chats, workflows, token usage, cost, and usage limits. |
| `support` | App-specific support threads and user follow-up. |
| `settings` | App-level settings and configuration forms. |

An app does not have to show every portal. Capability packs and app-specific
overlays can disable a portal or add panels.

## Determinism Rules

- Portal ids, panel ids, capabilities, and action ids are stable lowercase
  identifiers.
- Portal routes are app-local paths. App-scoped portal routes include `:appId`.
- Panels use known panel types. Arbitrary JSX is only allowed through the
  explicit `custom_component` panel type.
- Workflow launch actions reference existing workflow ids or workflow sequence
  ids; they do not inline routing graphs.
- Module actions use `<module_id>.<action_id>` targets and must bind to actions
  declared in `module.yaml`.
- The manifest is declarative. It contains no secrets, provider credentials,
  payment-provider ids, or hosted-product internals.

## Runtime Primitives

The OSS runtime provides:

- `mozaiksai.core.dashboard.DashboardManifest`
- `load_dashboard_manifest(app_root)`
- `build_default_dashboard_manifest()`
- `validate_dashboard_manifest_routes(manifest, route_pages)`
- `GET /api/studio/dashboard`
- `DashboardPortalPage`, the generic factory UI renderer for
  manifest-declared portal panels

Existing `ui/route_manifest.json` pages remain valid while the Dashboard Portal
renderer is adopted.

`DashboardPortalPage` reads the active `mozaiks.dashboard.v1` manifest through
`/api/studio/dashboard`, matches the current route to an enabled portal, then
renders known panel types against Studio data. The generic renderer currently
covers summary, next step, portal links, the `build_project` Project panel, and
`custom_component` panels. Apps should mount it by
declaring a normal route-manifest entry with `component: DashboardPortalPage`;
they should not copy the factory page into their workspace to activate a
default portal.

### The Project Panel

`build_project` renders an app's Project from records the server already keeps:

- the saved build documents, read from `GET /api/studio/build/history` in one
  unfiltered request of 100 rows. History sorts by version number across
  families, so when that page is full a document can sit behind internal
  records; only then is each document family missing from it read with its own
  `build_family` filter (25 rows). A full page means older versions may exist,
  and the version list says it shows only the latest ones. A failed read shows
  an error with a retry inside the Project panel; the rest of the page stays.
  Each document shows its latest `current` version, or its newest
  version when none is current. Internal families (`app_context_version`,
  `app_intelligence_snapshot`, `app_context_graph`, `source_context_bundle`,
  `brownfield_registration`) are not shown;
- a document's text, which is its saved `commit_metadata.metadata.summary_payload`
  (the content of its single JSON file), rendered as headings, paragraphs, and
  lists. The App document links to the build review page instead;
- the build steps in the `build` workflow sequence order (Idea, Look & feel,
  Design, Plans & pricing, AI workflows, App). A step is done when a current
  version of its document exists;
- one status sentence and one button. The button opens the app's recorded build
  conversation (`/chat?workflow=…&chat_id=…&app_id=<chat_app_id>`), the build
  review page, or asks `POST /api/workflows/trigger` to start `ValueEngine` (a
  draft with no conversation) or `AppReview` (a built app) bound to the app's
  `build_registry_id`. When the server records no entry the page can open, it
  says so.

My Apps lists up to five in-build apps under "Builds in progress" with the same
sentence and button, using one history request per listed app, plus one for the
app version only when a full first page left it out. A next step whose document
family a full page left out is not guessed ("First build in progress.").

### Saved Document Work

For a first build with completed generation and an untouched DesignDocs step,
the Project panel checks whether the owner can **Validate saved build**.
The owner can validate the generated files against their original approved
inputs. After successful registration, **Open saved app in chat** reopens the
original AppGenerator conversation with its saved workbench.

The Project version list can open a specific saved document using the
`document` query selector. The version shown remains selected when a newer
version is saved. Studio resolves the exact record through
`GET /api/studio/apps/{appId}/documents/{artifactVersionId}` and returns its
recorded input versions, available revision routes, and eligible saved session.
The descriptor is owner-scoped and does not grant collaborators access to
private build records.

View is an observation. Continue uses the document resume endpoint to recheck
the unfinished owned chat and attach the server-derived return origin; it does
not allocate a new run. Revise submits a change against the selected record
through the existing refinement trigger. Completed conversations are never
reopened as unfinished work. Unsupported document revision types have an
explicit unavailable reason rather than silently starting a different workflow.
Selecting a historical conversation does not move the active journey cursor.
An explicit initial workflow entry or initial choice starts a new instance after
completion; an old completion event cannot advance that new instance.

Selected DesignDocs revisions capture their document and exact canonical input
records before invalidation. The persisted, exclusively router-owned
`document_revision_baseline` uses the existing context `source.snapshot`
contract to supply concept and theme inputs before model prompts are assembled.
Missing selected snapshots fail rather than reading current input records. The
saved revision records the selected document as its parent and retains those
input references. When Studio passes a concept ID into a revision, it must
match the concept in that verified snapshot. The new draft belongs to the
refinement run even when its concept came from an earlier build. Initial builds
and full rebuilds still require a concept approved for their own build.
Historical branching also checks the registered current build
at proposal, confirmation, and allocation; it stages a draft for normal review.

The admitted snapshot establishes the selected summary's owned-session binding.
Continuation rechecks its immutable record against that snapshot, allowing only
later lifecycle invalidation. It does not require app-archive binding metadata
on summary records or relax the separate accepted app-archive checks.

`scripts/smoke_project_documents.py --change-class design --prove-continuation`
checks the browser entry, canonical revision save and next-step allocation with
an isolated Mongo instance supplied through `--mongo-uri`. Its classifier,
document output and completion are controlled fixtures; it does not run models
or demonstrate completion of every downstream generator.

The UI renders registry-derived sequence effects and saved version lineage.
`workflow_sequences` owns the work run now, `artifact_dependency_graph` owns
potential downstream invalidation, and saved records own actual input versions
and progress. The graph projection and UI actions do not redefine those owners.

Dashboard return URLs are derived on the server from the saved document origin
and authorized app binding. Caller-supplied return URLs are not accepted.

The status follows the app's lifecycle state where it says more than the
documents: Needs Revision, Review, Deploying ("Being deployed."), Archived
("Archived."), and a rebuild in progress (a building state with a recorded
build conversation, even when an earlier app version passed). An active app
without a passing app version, such as an imported one, reads "This app is
live." with a link to its overview.

### Value Engine

Studio declares the `value_engine` portal at `/apps/:appId/value-engine`.
Its `AppValueEnginePanel` uses the Project document history for the selected
build and opens the exact concept through the dashboard's owner-authorized
document endpoint. The panel shows the recorded value proposition, intended
user, jobs and agreed scope. A current document may still be awaiting review.
Only the saved concept's review status can identify an approval.

The workflow begins with an interview, before a concept exists. Its research
step compares the task with existing solutions, records what their features
are for and gathers possible objections from simulated peers. A new product
needs a reason to switch. An existing app uses discovery to identify an unmet
need. An incremental feature needs a measurable improvement over today's
journey. The original comparison travels into gap analysis and the concept
review. Hypotheses remain distinct from app context and owner reports.

Owners can include prior anonymized peer notes when starting a saved brief.
After reviewing simulated perspectives they can edit one question and issue a
private link at `/peer-review`. The token is in the URL fragment. The server
stores its digest, accepts a single response from another signed-in user and
expires the invitation after seven days. No message goes out automatically.
Only the reviewed question goes to the respondent. Responses are recorded on
the original concept and excluded from the owner's experiment assessment.

The owner can select another saved version, inspect its proposed test, and
reopen their observations. Each observation is recorded separately for the
verified proposal. Reviewing the same proposal carries its observations into
the decision snapshot. Requesting a different draft starts a fresh test
history. Superseded versions remain readable. Existing concepts without a
plan still display their saved contents.

An optional assessment records whether a result supports the proposed
advantage, favors the existing approach or leaves the question open.
The suggested next step reflects those explicit assessments. Conflicting
results call for checking who benefits. Approval remains a separate action.

The panel and the workflow artifact share the same validation controls. An
optional host component registered as `ValueEngineExtension` renders inside
those controls after Studio verifies the exact source chat and document.
The panel supplies `openChat()` to recheck the source and open that chat.
An extension can display additional evidence without submitting a workflow
response. It receives the server-verified `scope`, plan, observations, draft
text and current review state. Hosts must independently authorize their own
actions and obtain consent before sharing any text with a public service.
Draft feedback and unsaved observations stay in the current browser tab for
up to an hour after editing, scoped to the verified owner, app, build, chat
and review. If browser storage is disabled, drafts stay in memory.

Opening this tab only reads saved records. An unfinished session can be
resumed through the same server-checked action as Project. Before the first
concept, a linked, eligible draft offers **Start Value Engine** even when
the owner has not written a brief. The panel reads
`/api/studio/apps/{dashboard_app_id}/value-engine/idea`. An authorized draft
with an empty description opens with “What would you like to build?” A null
response means the draft is ineligible. A failed lookup offers a retry.
The standard manual workflow trigger sends the selected dashboard, build
registry and draft revision. Studio rechecks ownership and applies the normal
model policy. Only a saved brief can carry optional peer notes into the first
turn. **Resume Value Engine** returns to the same conversation. An import,
another active workflow, a changed description, or an unverified saved
concept cannot start a replacement interview. Project remains available
for empty drafts.

Expand **SWOT analysis** in the tab for four questions about the idea.
Once a comparison is saved, the selected concept supplies a proposed
strength, an assumption that could fail, a possible unmet need and the
existing alternative people might prefer. Missing details remain questions.
This view makes no research call and records no observation or approval.

### Host Sections

A `custom_component` panel renders the component registered under its
`component` name in the shell component registry, with props `panel`, `appId`,
`app` (the app's Factory registry entry), and `buildRegistryId`. A host adds a
section to the Project page by overlaying the `building` portal by id; panels
merge by id, so the Project panel stays and the host panel is appended:

```yaml
app:
  portals:
    - id: building
      panels:
        - id: host_section
          type: custom_component
          source: custom
          component: HostProjectSection
          order: 10
```

The OSS Project page has no voting, discussion, or governance; a host product
that offers those renders them in its own registered component.

### App-owned Management Composition

`@mozaiks/factory-app-ui` exports `AppsDirectory`, `DashboardPortalPage`, and
`HarnessDecisionCard` for
app-owned composition around the shared Studio presentation. `AppsDirectory`
accepts `apps`, `loading`, `error`, an optional `deleteApp` callback, and an
optional `navigationForApp(app)` callback returning `primaryAction` and
`dashboardHref`. Without that callback, the standard Studio directory retains
its existing navigation. Without a delete callback, it offers no delete action.

An app whose management record differs from the Factory record must resolve
that relationship through its own authorized data source. Its wrapper can pass
`targetAppId` and `buildRegistryId` to `DashboardPortalPage`: Studio finds that
exact target and verifies its Factory registry association before loading build
data. The route's `appId` remains the management selector for portal navigation;
workflow launches use the resolved Factory record's execution host and build
registry. No identity is rewritten or inferred from another identifier.

Ordinary Studio routes need no wrapper or extra props. Workspace-scoped portal
routes have no `appId` and require no selected-app lookup. Product wrappers must
preserve that workspace behavior and show an unavailable or unlinked state when
their own authorized record cannot resolve a Factory target.

The OSS dashboard contract intentionally stops at build/review management.
Collaborative development product behavior such as proposal discussion, voting,
community moderation, and proprietary approval policy belongs in app-owned
modules and app-specific routes. Apps can surface a compact admin summary
through `module_panel_ref` or `custom_component` panels, but those product
semantics are not generic Factory/Studio defaults.

`validate_dashboard_manifest_routes()` is the CI contract for apps that mount
concrete Studio pages. It validates that every enabled dashboard portal points
to a registered route, every portal intended for navigation is visible in the
matching `workspace-studio` or `app-studio` route group, and every visible
Studio navigation route has a matching enabled dashboard portal. Planned portals
should stay `enabled: false` until their route and product surface exist.

## Multimodal Integration

Generated media is a dashboard capability, not a dashboard architecture.
Branding, Launch, and Growth portals can use the OSS media primitives to show
generated images, promoted assets, campaign media, and landing page visuals. The
user-facing operation is still deterministic: review an asset, promote it to a
target, or launch a workflow sequence.

## Cleanup Direction

The long-term target is:

1. Keep `extension_registry.json` limited to workflow routing and sequences.
2. Keep `admin_registry.yaml` limited to AdminPortal extension pages.
3. Keep `route_manifest.json` as concrete route mounting, not the semantic App
   Dashboard source.
4. Move App Studio portal definitions into `dashboard/dashboard.yaml`.
5. Let generated apps customize dashboards through manifest overlays and
   capability-contributed panels instead of bespoke hardcoded dashboard pages.
