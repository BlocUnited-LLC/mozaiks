# Data Contract And Revision Contract

## Purpose

This document defines the canonical app data contract across:

- `ValueEngine`
- `DesignDocs`
- `AppGenerator`
- refinement Refinement Engine flows
- generated app artifacts
- runtime migration application

The current system persists useful build artifacts, but the database layer is
still only partially explicit. This document makes the intended contract clear.

## Core Decision

Mozaiks should treat app data development the same way it treats UI and module
generation:

- design intent is generated first
- intent is persisted as a typed artifact
- staged app output includes the current canonical database artifact
- refinement compares old intent to new intent
- migration application is explicit and safety-gated

The source of truth is not a sampled live collection and not a prompt-only
description.

The source of truth is a persisted **data contract artifact**.

In the canonical orchestration model, data contract revision is routed by the
builder session loop and executed by scoped refinement workers or targeted
workflow re-entry. It is not owned by ordinary workflow-local AG2 handoffs.

## Current Implementation Boundary

For an app-owned `per_user` collection with `read_grant: verified_teammate`,
Factory compiles each exact `grant_<entity>_read` or `revoke_<entity>_read`
mutation listed on the reviewed module surface. Grant accepts the record key
and `reader_user_id`. Revoke accepts the record key. The signed owner receives
`{"granted": true}` or `{"revoked": true}` after the native persistence setter
matches the record. Each associated event carries the record key. The runtime
owns recipient state and checks workspace membership.

This contract is implemented today as generator guidance, staged app artifacts,
runtime `ctx.persistence` injection, data contract loading, index application,
and additive migration application.

Current truth:

- `data_contract` is the canonical generated database planning object.
- DesignDocs approves that object once. Task generation, repair, policy rendering,
  and assembly consume the same approved context artifact; AppBuildPlan does not
  carry another editable data contract.
- `AppGenerator` writes that object to `data/contract.json` when it is
  present.
- additive refinement plans may be staged under
  `data/migrations/{migration_id}.json`.
- generated modules use `backend/schemas.py` for typed document/request shapes;
  `backend/models.py` and `backend/models/*.py` are not canonical outputs.
- `backend/repo.py` owns persistence operations and should be derived from
  data contract where possible.
- the OSS runtime injects `ctx.persistence` into module actions when an `app_id`
  is available; generated repo code uses
  `ctx.persistence.collection(module_id, collection_name)`.
- the OSS runtime loads promoted `data/contract.json` as app metadata.
  Ownership fields are required for factory generation, but runtime loading
  validates them only when present. Existing collections without these fields
  load unchanged; they acquire no inferred reads, policies, or subscription gates.
  Present malformed fields still fail validation. Partial metadata does not opt
  a collection into deterministic generation.
  It applies declared collection indexes idempotently at platform startup.
  It loads `data/migrations/*.json` and applies only supported
  additive operations with migration history. Destructive migrations are not
  supported.
- the OSS runtime does not inject `ctx.db` into module actions.
- generated repo code must not require or emit `ctx.db`, import
  `get_mongo_client()`, or hardcode database names.
- historical project database managers are reference material only; do not port
  or copy them into generated apps.

## What This Contract Covers

This contract covers:

- initial app-build database design
- workflow-stage handoff of data contract
- staged app-bundle persistence of data contract
- refinement-time schema diffing
- migration-plan persistence
- runtime-safe application of additive changes

This contract does not assume:

- SQL databases
- ORM-managed schema
- destructive auto-migrations
- preservation of pre-production drift

## Canonical Ownership

Use these ownership rules.

| Concern | Owner |
| --- | --- |
| Runtime/session collections | `mozaiksai` runtime |
| Builder artifact collections | `factory_app` workflows persisted through `mozaiksai` |
| App business collections | generated module/Refinement Engine surfaces |
| Migration planning | `AppGenerator` + Refinement Engine |
| Migration application | platform/backend runtime |

## Canonical Persistence Namespaces

Collapse framework-owned metadata into one canonical Mongo namespace:

- `mozaiksai`

That namespace should own:

- runtime collections
- builder artifact collections
- refinement/migration metadata

Hardcoded framework database names outside `mozaiksai` should be treated as
drift and removed when encountered.

## Build Sequence Contract

### Phase 1: ValueEngine

`ValueEngine` owns concept intent and coarse planning hints.

It should persist:

- `ValueManifest`
- `BuildPlan`

It should not finalize database structure.

It may emit:

- domain/entity hints
- capability-pack hints
- surface candidate hints

But final collection ownership belongs downstream.

### Phase 2: DesignDocs

`DesignDocs` is the first workflow that should produce a canonical database
artifact.

It should emit two database outputs:

1. `database_markdown`
   - human-readable rationale and explanation
2. `data_contract`
   - typed machine-readable contract

`data_contract` is the real handoff object.

### Phase 3: AppGenerator

`AppGenerator` consumes `data_contract` and compiles it into staged app
artifacts.

The canonical staged artifact path should be:

```text
generated/apps/{app_id}/{build_id}/app/data/contract.json
```

If the run is a refinement and a migration is needed, `AppGenerator` should
also stage:

```text
generated/apps/{app_id}/{build_id}/app/data/migrations/{migration_id}.json
```

This replaces the older idea of writing migrations under
`backend/database/migrations/`, which assumes a backend topology that is not the
canonical app-bundle contract.

### Phase 4: Promotion

Promotion copies the approved database artifacts along with the rest of the app
bundle.

The promoted app root should contain:

- `data/contract.json`
- optional `data/migrations/*.json`

## Canonical Data Contract Artifact

The canonical artifact is `data_contract`.

It should be stored in persistence and also written to the staged app bundle as
`data/contract.json`.

Hosted product/platform workspaces must keep product-owned collection metadata
outside `app/data/contract.json`. That path is reserved for generated
app persistence intent consumed by the OSS runtime. Do not place hosted
collection aliases, proprietary hosted collection names, or host-system
authority records in generated-app data contract.

Minimum shape:

```json
{
  "version": "1",
  "app_id": "app_123",
  "artifact_version_id": "art_456",
  "surfaces": [
    {
      "surface_id": "projects",
      "surface_kind": "module",
      "collections": [
        {
          "name": "projects",
          "scope": "app",
          "tenancy": "per_workspace",
          "owner_field": "workspace_id",
          "entity": "Project",
          "ownership": {
            "surface_id": "projects",
            "surface_kind": "module"
          },
          "fields": [
            {"name": "project_id", "type": "string", "required": true},
            {"name": "app_id", "type": "string", "required": true},
            {"name": "workspace_id", "type": "string", "required": true},
            {"name": "status", "type": "string", "required": true}
          ],
          "indexes": [
            {"keys": [["app_id", 1], ["project_id", 1]], "unique": true}
          ],
          "search_by": "project_id",
          "lifecycle": {
            "write_mode": "module_action",
            "migration_policy": "additive_only"
          }
        }
      ]
    }
  ],
  "shared_collections": []
}
```

## Required Fields In `data_contract`

At minimum, each collection intent must declare:

- `name`
- `scope` (`app`, `platform`, or `hosted`: the namespace owner)
- `tenancy` (`per_user`, `per_workspace`, or `app_wide`: row ownership)
- `owner_field` (a declared field receiving trusted `user_id` or `workspace_id`,
  respectively; null for `app_wide`)
- `entity` (an exact entry in the owning surface's `primary_entities`; the
  DesignDocs save adds a module-owned collection's missing entity unless another
  surface declares it or another module's collections hold it too, the module
  lists it under another spelling, or it is a platform identity or
  selected-provider entity)
- `ownership.surface_id`
- `ownership.surface_kind`
- `fields`
- `indexes`
- `search_by` when updates are supported
- `lifecycle.write_mode`
- `lifecycle.migration_policy`

Field entries should include:

- `name`
- `type`
- `required`
- optional `default`
- optional `enum`
- optional `nullable`

## Module-Level Collection Ownership

Module ownership does not need a separate top-level canonical `database.yaml`
file yet.

Instead, module-level collections should be declared inside
`data_contract.surfaces[*].collections[*]` with:

- `surface_kind=module`
- `surface_id=<module_id>`

That keeps one canonical database source of truth while still expressing module
ownership clearly.

The same factory collection contract applies to `shared_collections`. Each generated
shared entry declares `ownership.surface_id` and `ownership.surface_kind`; its placement
does not erase module ownership or row tenancy. Runtime loading preserves entries
without declared ownership as metadata only: they receive no entity or database indexes,
generated reads, or policies. Malformed present ownership still fails. Runtime metadata,
read inventories, and policy compilation use the same owner resolver for both locations.
An owner/entity pair and an owner/collection-name pair must each be unique across
the entire contract. An entry inside a surface cannot override that surface's
owner or kind.

Generated module files such as:

- `backend/repo.py`
- `backend/policy.py`
- `backend/schemas.py`

should be derived from this artifact, not act as the schema source of truth.

Only modules owning collections receive a generated `policy.py`. Entity mapping
uses the declared `entity`; it never guesses singular/plural names or assumes the
only collection is the right one. Runtime metadata indexes the declared entity;
repository code resolves that entry's collection `name` before calling
`ctx.persistence.collection(module_id, collection_name)`.

DesignDocs can restrict a module-owned collection with `lifecycle.module_writes`.
Each entry enables one canonical operation and names the business fields that
clients can supply. The list is part of the reviewed data contract. Factory
projects the same declaration into the action inventory, request schemas and
generated handlers. During refinement, the accepted app's action schemas are
the baseline for deciding whether the proposed design widens a write.
The record key selects a row for an update and is added to the generated action
schema. A workflow that saves a computed field uses its reviewed internal
result action. The public update entry lists only the fields a person can edit.
When a required server field is excluded from create, declare its typed
default in the collection. An automatic repair must preserve that exclusion.
DesignDocs keeps the omitted field names across retries and resume until
owner review, so replacing an explicit list with implicit writes or adding
server fields to a client request cannot resolve a missing default. A reviewed
request for changes starts a new proposal.

An on-demand answer about a selected record can stay on its page. In that
case the app workflow surface carries a `page_input` binding.

```json
{
  "route": "/reports",
  "module_id": "reports",
  "collection": "entries",
  "fields": ["original", "proposal"]
}
```

The route identifies a custom React page. The workflow uses its design
surface ID to bind the visible user-initiated conversation. The input names
come from a single app collection and must be caller-writable scalar fields.
Dates travel as strings. For a selected child, reference its own collection
instead of sending a parent document. Keep the record selector, scope,
ownership, credentials and unrelated data out of the prompt. These inputs
are untrusted content and grant no access.

This binding adds no business event, result mutation or history collection.
Other surfaces omit it or set it to null. Keep committed events, reviewed
result writes and role checks when a workflow performs automatic work or
the product must store its results. An internal result action restricts
open canonical writes on every app-wide collection in the same module.
Design that boundary around approved protected writes, the existing
ownership policy or a separate owner for the result records.

Each declared operation therefore has exactly one admissible request
(`approved_write_request`), and the module loader refuses any other. The
module contract task's prompt lists these requests for its module. Because
the request is fully determined, the module contract closure writes the
approved request into any declaration of these writes that differs, keeps the
worker's handler, permissions, API surface and gate, and logs the difference
(`CANONICAL_WRITE_REQUEST_NORMALIZED`). A rejected task gets a single
correction, and runs 36, 56 and 62 of mozaiks#1198 spent it retyping a request
the refusal had already spelled out.
When a journey supplies a design ID, SubscriptionContractDesigner resolves that record
and checks its owner, build, manifest and reviewed fields before offering
pricing features or saving the contract. Its prompt receives the eligible
action identifiers. The saved design stays in the artifact store.
See the [collection lifecycle example](../app/data-contracts.md#surfaces).

Design surfaces declare `custom_reads` beside `owned_mutations` for actions such
as dashboard summaries. When a public app-owned custom mutation requires the
named string ID of exactly one collection with a required non-null managed
`updated_at`, AppGenerator adds the required string `expected_updated_at` to
the action request. This happens before page generation. Fixture setup and
target actions use the timestamp from the same response item as the ID.
If a service also requires `updated_at`, the smoke fixture must bind both
inputs to that same row and version. The runtime consumes `expected_updated_at`
before dispatch. The service receives its declared `updated_at`. A literal
timestamp or a timestamp from another setup step fails validation.
The page and assembly checks reject direct calls missing the precondition.
ServiceAgent receives the admitted action's remaining backend parameters.
Service admission rejects direct reads of the consumed key and identifies
the method and owned source file for repair. Final validation also checks
module-level functions and class methods, including delegated actions from
an inherited handler. The [runtime smoke gate](../app/generated-app-functional-acceptance.md#runtime-smoke-gate)
executes the decisions and edits against stored records. The executor also
checks dynamic payloads at runtime. See the
[record precondition](../app/data-contracts.md#reviewed-changes-to-one-record).

This rule does not infer mutations from verbs or extend pack manifests,
internal workflow receivers, grants, canonical CRUD requests or custom reads.
An unrelated refinement preserves inherited action contracts. To upgrade a
saved unversioned app, revise the module manifest, fixtures and its callers
together. The ordinary generated update of a versioned collection also checks
and advances the stored timestamp so that an open approval becomes stale.

Code supplies canonical entity list/get reads and, for
every collection whose `lifecycle.write_mode` is `module_action` and whose
`lifecycle.module_writes` is absent or null, the canonical
`create_<entity>`, `update_<entity>` and `delete_<entity>` writes. Their ids
derive from the declared `entity`, so DesignDocs may list them in
`owned_mutations` or omit them; custom mutations and custom reads remain declared
design work implemented by ServiceAgent. Canonical create assigns the generated
record id, which is the declared `<entity>_id` field, else `id`, else Mongo
`_id`; clients never supply it. `search_by` is the canonical get lookup and
must identify one record. It may name the generated record id, which is the
same as null, or a user-entered key such as `email`, which is never overwritten
with a generated id. A user-entered key qualifies only when a unique index keys it
alone apart from the scope every read already carries: `app_id`, and the owner
field of an owned collection without a read grant. The owner field itself
counts only when an index keeps it to one record per owner, as the account
split's per-user collections declare. DesignDocs save clears any other
`search_by` to null and records the change in `field_normalizations`; a
recorded design is compiled as saved and is not re-checked.
For a Mongo-backed record with no declared entity ID or `id`, an abbreviated
entity ID can carry the exact same identity as `_id`. It must be uniquely
indexed in scope, a required non-null string without an enum, and a suffix
of the full entity ID at a word boundary. An empty default requires that
field as `search_by`. The exact default `"server-assigned"` also permits
an unset `search_by` when only one field declares that marker. In that case
get requests keep using `_id`. Assignment replaces only a missing field or
its own declared placeholder on insert. The explicit module
writes must include create and exclude that field from every client input.
Scope and owner fields never qualify. For example, a `ProjectTask` may declare
`task_id` this way. Mongo assigns both values at insert. Existing records
are unchanged. Prefer `project_task_id` with a null default for new designs.

DesignDocs records a correction to `server-assigned` when a new design
gives one eligible, immutable, scope-unique abbreviated ID a fixed default
that would collide on the second insert. It preserves natural keys and
client-writable fields. Ambiguous assignments and already assembled contracts
with a conflicting default fail validation. Regenerate the affected contract
and module schema before use. Existing rows are never rekeyed automatically.

A server-assigned alias identifies the reviewed row for custom mutations
and page selection even when `search_by` is null. The canonical get selector
does not change. Neither the alias nor the storage ID is a workflow input.
A declared record precondition must resolve to one versioned collection.
Once a collection owns the ID, a writable reference with the same name on
another collection does not compete for it. This includes implicit CRUD
when `module_writes` is absent or null. An empty list grants no writes.
Conflicting primary keys, lookups and server-assigned IDs remain ambiguous.
A request for a matching entity ID without a valid version target fails
before the handler can write.

Canonical create/update responses declare Mongo `_id` when it is the generated
ID. Custom writes may return a public ID only. Page admission and final
validation reject direct checks that throw on an ID absent from the action's
declared item fields. This includes consecutive guards that check the item
first and its ID next. Use the returned public key or fetch the saved record.
Dynamic response transformations still require browser verification.

Custom React workers import the named `moduleAction` from
`../../lib/moduleApi.js`. During generation the worker may supply a literal
approved HTTP pair and its custom payload, for example
`moduleAction('notes/approve', draft, {upgradePrompt: true})`. Page admission
checks the pair against the same module inventory as declarative pages and
emits `moduleAction("notes", "approve", draft, {}, {upgradePrompt: true})`.
The compact form is authoring syntax only. The typed page and assembled
source contain the same executable call. Unchanged pages are carried forward.
Only literal pairs on the imported function qualify. A local parameter or
loop variable with the same name keeps its own behavior. An interpolated
pair such as `notes/${action}` requires correction. For dynamic calls pass
separate module and action arguments. In mixed tasks the correction includes
both custom call failures and declarative page errors.

For scoped requests use `moduleAction(moduleId, actionId, input, scope, options)`.
Only `tenant_id` and `workspace_id` belong in scope. An unscoped literal
containing only `upgradePrompt` and/or `signal` is placed in argument five.
Mixed or unknown literal scope keys require correction by the page owner.
The client validates dynamic scopes and the host still enforces permissions.

For an editable list, import `useRecordEditor` from `../../lib/recordEditor.js`.
Assembly supplies the hook only to bundles that import it. The app layout
registry permits this specific optional executable at `ui/lib/recordEditor.js`.
Other helpers still need an explicit registered path. The hook uses
`useRecordSelection` to restore the authorized row and projects only the
editable keys in the default draft.

```jsx
const { selectedRecord, setSelectedRecord, mode, draft, setDraft } =
  useRecordEditor(rows, 'note_id', 'notes.entries', { title: '', text: '' })
```

Call `setSelectedRecord(savedRow)` on selection or a successful write and
`setSelectedRecord(null)` on New. Keep the same rows array while a list request
is pending. The editor opts into `useRecordSelection` with `followList: true`.
A replacement list updates a clean editor from the one matching authorized
row and clears a missing or ambiguous selection. The first change via `setDraft` pins the
displayed row and version with the unsaved input. Render the editor from
`mode` and pass the saved row to `RecordWorkflowAction`. A selection-only
page can use `useRecordSelection` or an equivalent route-controlled selection.
For a versioned edit, read the ID and `updated_at` from `selectedRecord`.
A second target set only on manual selection can silently block Save after
reload. A separate confirmation step can explicitly capture the restored
row. Wire the shared React `Button` with `onClick` or a form submit handler.
The declarative page `action` property does not attach a React click handler.
Validation flags direct examples of these mistakes and a separate create-mode
switch hiding the action. Test custom interactions in a browser with a
nondefault row, a full reload and no reselection.

A custom decision using this key and a managed update timestamp must bind both
from the same setup row. Only the canonical producer's required
`item.updated_at` can supply a string revision from an untyped storage date.
For new actions use `expected_updated_at` so the runtime enforces the reviewed
version. An authored action accepting `updated_at` directly must enforce
its own conditional write.

Canonical get resolves `search_by`, then the record id canonical create assigns
(`<entity>_id`, else `id`), the same key update and delete address. A collection
without canonical create (workflow- or platform-written) resolves Mongo `_id`,
because a declared id field there may be missing or repeated.
`search_fields` names the declared string fields the canonical list search
matches; null searches every string field. DesignDocs owns it with the rest of
the contract, so a refinement that changes what a search covers is classified
as a design change and revisits DesignDocs before AppGenerator.
List/get responses retain Mongo `_id` as a string when it supplies either the
generated record identity or the get lookup, alongside the declared fields.
When a revision introduces a managed `updated_at` timestamp, Factory checks the
accepted get and list response contracts for that collection. A read that
previously allowed the timestamp to be absent continues to allow existing
records without it. Creation and updates record the actual timestamp. A read
that already required the timestamp keeps that guarantee. Fresh apps follow
the required fields in their reviewed collection contract.
Runtime smoke uses the stored lookup value for both the owner's successful get
and another user's denied get, while updates/deletes use the generated record id.
Create stamps declared `created_at`/`updated_at` fields; update and delete
address records by the generated id and answer 404 outside the caller's scope. The
closed create/update request schemas carry only writable scalar fields: ids,
owner fields, timestamps and scope metadata are never client input, and
structured (array/object) fields reach records only through defaults, hooks or
custom mutations. Per-user and per-workspace canonical actions require login and
owner filtering. Canonical reads receive a role permission only from an explicit
reviewed `access_policy` grant. Selecting either canonical list/get requires
both reads to be covered across the declared roles; write grants and custom-read
grants do not imply canonical read grants. Without an explicit read grant,
canonical owner-scoped reads have no role permission. A permission on a canonical write
survives only when `config/auth.yaml` `frontend.default_scopes` or an approved
`authorization.roles` grant declares it;
other permissions are removed with a logged normalization on owner-scoped
collections (and their unreferenced declarations dropped) and rejected on
app_wide collections. An authored `api_surface` of `internal` or
`admin_internal` on a canonical write is kept; `public` is rejected. Canonical
list/get actions never carry subscription gates; canonical writes may. A paid
view must use a declared custom read. An app_wide collection beside actions
with permissions, subscription gates or internal surfaces receives no open
canonical writes or reads: ConfigMiddlewareAgent declares each of them
explicitly with its access policy and ServiceAgent implements them. Ordinary
canonical implementations remain code-owned.

For a role-managed app-wide collection, a complete explicit create/update/delete
trio may narrow the writable input fields while keeping their canonical types,
enums and requiredness. Update/delete must retain the required record id. The
compiler preserves that authored contract and its implementations, then attaches
the exact approved role permission to each action. It rejects unknown or widened
fields, incomplete narrowed declarations and anonymous write exposure. Omitted
writes and requests equivalent to ordinary CRUD remain code-owned, including
after repeated closure and serialization. One ownership decision also controls
event materialization and the ServiceAgent instruction inventory.

Required stored fields are distinct from client input. When a protected
submission excludes requester identity or initial state, its authored service
derives and validates those values before persistence. The compiler never infers
trusted identity from a field name, changes the approved tenancy, or weakens
runtime input validation to make a form submit.

After this bounded CRUD normalization, every remaining action permission on a
`generated_module` or model-owned module contract must resolve against the admitted `config/auth.yaml`
`frontend.default_scopes` or code-compiled approved role grants. Before that file is materialized, an authenticated
plan or owner-scoped data contract uses the scopes in the canonical
`webapp_builder` auth template. Module permission catalogues and plan roles are
not grant mappings, and a candidate cannot approve its own restriction by
emitting an auth edit alongside it. An unresolved restriction rejects task
admission, repair persistence, and final materialization with the module path,
action, unknown permissions, and declared choices. The closure never strips
custom restrictions: repair must preserve the approved access intent, exposure, and
subscription gate, or revise the authorization contract before retrying.
Build tasks cannot own `config/auth.yaml`; auth-only task output is rejected at
admission, and assembly resolves scopes from the pre-merge admitted bundle.
Requested scopes do not prove that an identity provider issues them; runtime
dispatch still denies a caller lacking any required permission. This Factory
policy covers generated modules; selected pack templates and host-owned
permission resolvers retain their separate owners.

`backend/schemas.py` is rendered from the contract for every module owning
collections: record and input `TypedDict`s, field constants, a
`serialize_<entity>` allowlist, `<entity>_create_values`,
`<entity>_update_changes` and `new_<entity>_id`. Records are plain dicts.
When an explicit `lifecycle.module_writes` list omits `update`, the renderer
omits `<entity>_update_changes`. A canonical filter with no permitted fields
would silently discard the entire custom edit. Service admission and final
validation flag direct imports and qualified uses of that disabled helper.
Keep the reviewed operation list intact. Validate custom parameters in
`service.py`, then project only the supplied editable fields for that action
in `repo.py`. Preserve omitted values and apply any server-derived changes,
such as resetting approval on a text edit, separately. Identity, scope and
managed timestamps remain protected.

ServiceAgent writes business logic only as module-level hooks in `service.py`
(`before_create_<entity>(ctx, values)`, `after_create_<entity>(ctx, record)`,
`before_update_<entity>(ctx, record, changes)`, `after_update_<entity>(ctx,
record, changes)`, `before_delete_<entity>(ctx, record)`,
`after_delete_<entity>(ctx, record)`), which the rendered service calls when
present, and as custom mutations or reads written against the rendered repo API.
Task admission parses hooks: they must be module-level `async def` functions
with those signatures and an entity the module owns. A before hook may return
None (unchanged); ids and managed timestamps in its result are stripped with a
logged warning. An update hook cannot change the owner field either; a create
hook's owner value reaches the runtime, which rejects a foreign owner (403).
Field types come from the canonical list
(string, boolean, integer, number, date, datetime, object, array) and defaults
must be null or decode to the declared type; DesignDocs validates both at save
time and AppGenerator repeats the check only as a backstop. Determined default
corrections are saved with a logged `DATA_CONTRACT_FIELD_NORMALIZED` notice: a
managed timestamp (`created_at`/`updated_at` declared as date or datetime,
`MANAGED_TIMESTAMP_FIELDS`) has its default dropped because canonical writes
stamp it; a non-string default that means exactly one value (`True`, `yes`, `No`
or `"yes"` on a boolean, `3.0` on an integer, a bare ISO date) is JSON-encoded,
required or not (a non-string field with an enum is left for validation, which
names the enum first and the default each fix needs); an empty default
on a non-string field, and an optional non-string field's default that does not
decode to its type, become null; a required array or object field without a
default gets `"[]"` or `"{}"`. These corrections are also saved as
`field_normalizations` on the design and appended to the database document. A
required field's undecodable default and unknown types are still rejected with
the valid choices. A model-authored
`schemas.py` for a persistent module is overwritten by the rendered file with a
logged warning, and a `data_models` task with nothing left to author completes
without a worker turn.
Unique indexes on per-user and per-workspace collections compile to compound
keys led by the owner field, so keys are unique within one owner's rows.
On a revision with a reviewed design for the current build, Factory compares
each page's reviewed write bindings with the controls reachable on its inherited
page. An absent control gets a page task that owns the affected page and reads
the module contract. These additive tasks must preserve the accepted page's Ask
references, parameters and labels. Module validation checks the referenced
reads against the accepted archive. A separately planned change can revise
both the page and its read access. Already reachable controls keep their page.
If a retained plan loses its dispatch rows, Factory checks the accepted archive
again. A plan with ambiguous page ownership goes back through plan review.
For an indirect page edit in a workflow feature revision, Factory also retains
the existing control that triggers the reviewed workflow when its owning module
and action remain in DesignDocs. On a fresh or resumed chat, AppGenerator
verifies the source app, resolves its workflow inputs, and derives these
bindings before restoring executable plan rows. The page worker receives its owned page from
the accepted archive. Eligible Ask reads still declared by that page's owning
module retain their parameters and labels. On pages shared by several modules,
this check applies only to the eligible reads. Each other reference is still
validated against the assembled app. These rules apply whether the
affected path is exact or a pattern. A page-only revision, or a revised design
that removes the page's ownership of the workflow trigger, keeps its own scope.
Page bindings use the full approved action inventory. Managed facade entries use
the pack contract's full action set even when DesignDocs names a subset.
Subscription gate targets are restricted to approved writes and custom reads;
canonical collection reads and managed facade actions are excluded.

The DesignDocs save boundary first removes contract-identified platform state.
When identity data contains app fields with one determined app owner, its retained
collection is explicitly per-user with `owner_field: user_id` and a derived
`*_app_data` entity registered on that surface. Other missing ownership decisions
are rejected with valid choices before any artifact is saved.

## Deterministic Runtime Artifacts

DesignDocs may leave an index `name` null. Code derives a stable name from the
ordered keys and index options before saving the design and when materializing
recorded designs. Explicit names are preserved. Runtime index validation still
requires a name; it does not repair generated artifacts during startup.

AppGenerator stamps missing migration `version` and `schema_version` fields,
names migration indexes, and excludes operations belonging to selected managed
pack owners. A migration containing only managed-facade state keeps its
`migration_id` with an empty operation list, so runtime history can record its
application without creating app-owned provider collections. App-owned migration
operations must use the runtime's supported additive contract.

Subscription assignment stores are local entitlement policy data. For each
`assignment_store.data_alias` declared by the approved subscription contract,
materialization declares the alias and its literal Mongo collection in
`data/contract.json`. Missing stores become an `app_policy` surface named
`subscription_assignments`, with fields derived from the configured assignment
field mappings and a unique index over the configured subject identity fields.
Existing explicit collection mappings remain authoritative.
This applies to managed billing and self-hosted `entitlement_dispatch`; neither
path requires app-owned managed billing plans, invoices, or provider records.
Assignment storage does not generate public CRUD actions or grant capabilities
by itself. The configured entitlement adapter still checks the subject and plan.

## Persistence Collections For Database Contracts

Add canonical builder metadata collections under `mozaiksai`:

- `DataContracts`
- `DatabaseMigrations`

### `DataContracts`

Stores the latest and historical typed data contract artifacts.

Suggested keys:

- `app_id`
- `artifact_version_id`
- `build_id`
- `change_class`
- `data_contract`
- `created_at`
- `updated_at`

### `DatabaseMigrations`

Stores generated migration plans and application status.

Suggested keys:

- `migration_id`
- `app_id`
- `base_artifact_version_id`
- `target_artifact_version_id`
- `change_class`
- `diff_summary`
- `migration_document`
- `status`
- `applied_at`
- `warnings`

## Revision And Refinement Contract

Every refinement that can affect business data must compare:

- previous `data.json`
- new `data.json`

The diff output is the basis for the migration plan.

The current helper in
`factory_app/workflows/AppGenerator/tools/schema_migration.py` is the right
starting point, but it should be treated as part of this contract rather than a
standalone helper.

## Change-Class Rules

### `patch`

Default rule:

- data contract should not change

If DB changes appear in a `patch` refinement:

- route must escalate scope
- do not auto-apply

### `design`

Default rule:

- data contract is frozen

Visual or layout refinements should not mutate collection intent.

### `feature`

Default rule:

- additive changes only

Allowed:

- new collection
- new optional field
- new field with safe default
- new non-destructive index

Blocked by default:

- field removal
- collection removal
- type narrowing
- unique constraint that would invalidate existing data

### `core`

Default rule:

- create a new upstream concept revision
- mark downstream data contracts stale

`core` is not an in-place destructive migration flow.

## Safe Migration Categories

Before the first dispatch of a new app, plan review can replace `_app_key_`
with `_app_scoped_` in a draft migration ID for a single unique index on
`app_id` and a record ID. The app-owned module, collection, ordered keys and
unique constraint must agree with the approved data contract. Review updates
the ID, its sole task's filename and assignment together. The MongoDB index
keeps its original name. Existing migrations, revisions and ambiguous
ownership are ineligible. All filenames still pass the normal protected-path
checks before dispatch.

The runtime executes `ensure_collection` and `ensure_index`. Adding an
optional field to an existing collection only changes `data/contract.json`.
Stored documents can omit the field. A required backfill needs its own
reviewed implementation.

In a fresh build, when a migration task depends on the task producing `data/contract.json`,
assembly uses the contract's index name for an equivalent `ensure_index` on
the same module and collection. The ordered keys and options must match the
runtime readiness check. Conflicting definitions fail assembly. This step
leaves revision builds and pack-owned migrations untouched.

Safe to auto-apply:

- create collection
- add non-conflicting index

Needs explicit review:

- rename field
- make optional field required
- add unique index on existing dirty data
- change field type

Blocked by default:

- drop collection
- drop field
- destructive data rewrite

## Runtime Application Contract

The runtime/platform layer should apply migrations only from the staged/promoted
data migration artifact.

It should:

- load `data/contract.json`
- ensure declared indexes exist
- load any pending `data/migrations/*.json`
- record applied migration ids
- reject blocked/destructive operations unless explicitly approved by policy

Current implementation status: runtime loads `data/contract.json`,
verifies declared indexes exactly, creates missing definitions with all
declared options and rereads them, loads `data/migrations/*.json`, and
records migration state in `mozaiksai.AppDatabaseMigrations`. Supported
migration operations are limited to `ensure_collection` and `ensure_index`.
Runtime does not mutate existing documents, apply destructive changes, execute
arbitrary migration code, or support operator-approved destructive migrations
yet.

Database startup policy is controlled by `MOZAIKS_DATABASE_STARTUP_POLICY`:

- `best_effort` is the default for generated apps and existing app setups.
  Migration failures are logged and platform startup continues. Declared index
  readiness failures always abort startup because an incompatible uniqueness,
  partial-filter, collation, TTL, sparse, hidden, wildcard, or ordered-key
  definition can change application correctness.
- `required` is recommended for production persistent generated apps. Migration
  failures also fail startup with app id, app root, and original error context.

The index readiness comparison covers the name, ordered keys, `unique`,
`sparse`, `partialFilterExpression`, `collation`, `expireAfterSeconds`,
`hidden`, and `wildcardProjection`. A same-name mismatch or any same-key
definition under another name is a startup conflict. Runtime index
application is additive only: it never drops or rewrites an existing index.
Operators changing a definition must validate existing data, create an
additive replacement where Mongo permits coexistence, or perform an explicit
maintenance-window removal of the obsolete index before startup creates and
verifies the replacement.

App business data is stored in the generated-app database selected by:

1. an injected database name when the runtime adapter is constructed
2. `MOZAIKS_APP_DATABASE_NAME`
3. `MOZAIKS_APPS_DATABASE`
4. fallback `mozaiks_apps`

Migration history and locking:

- `mozaiksai.AppDatabaseMigrations` doubles as the migration lock collection.
- the runtime atomically claims a migration by inserting an `in_progress` record
  for `(app_id, migration_id)` before operations begin.
- the history collection has a unique `(app_id, migration_id)` index, so two
  platform/runtime instances cannot both claim the same app migration.
- `in_progress`: written before migration operations begin, with `claimed_at`
  and `lock_owner`.
- `applied`: written after all operations succeed.
- `failed`: written when an operation fails, including `error_type`,
  `error_message`, `failed_operation_index`, and
  `failed_operation_summary`.

Retry policy is conservative: an existing `applied` record with the same hash is
skipped; an existing `applied` record with a different hash errors; existing
`in_progress` or `failed` records error until an operator clears or repairs the
history record. There is no automatic lock takeover in the first pass.
`in_progress` means another instance is applying the migration or a prior
instance crashed after claim. This avoids silently reapplying ambiguous migration
state.

Operator health inspection is read-only. The runtime helper
`get_migration_health_report()` returns:

```json
{
  "summary": {"total": 12, "applied": 10, "in_progress": 1, "failed": 1, "unknown": 0},
  "items": [
    {
      "app_id": "app_123",
      "migration_id": "001_projects",
      "status": "failed",
      "migration_hash": "...",
      "failed_at": "...",
      "error_message": "...",
      "failed_operation_index": 1,
      "is_blocker": true,
      "unknown_status": false
    }
  ],
  "has_blockers": true,
  "has_unknown_statuses": false
}
```

The helper may filter by `app_id` and `status`, and it enforces a result limit.
It does not mutate history, clear failed records, repair stuck `in_progress`
records, retry migrations, or take over locks. Repair/clear workflows remain
future operator tooling.

Operators can inspect the same report from the CLI:

```text
mozaiks migrations status --app-id app_123
mozaiks migrations status --status failed --json
```

The command returns `0` when there are no blockers or unknown statuses, `1` when
failed/in-progress blockers or unknown statuses exist, and `2` for configuration
or Mongo/report loading errors. It is read-only and does not print Mongo
credentials.

## Generated App Persistence Runbook

Generated app persistence is now supported end to end for module-owned business
data. The canonical generated artifacts are:

```text
data/contract.json
data/migrations/{migration_id}.json
modules/{module_id}/backend/repo.py
modules/{module_id}/backend/policy.py
modules/{module_id}/backend/schemas.py
```

Generated apps must not use:

```text
backend/models.py
backend/models/*.py
backend/database/schema.json
backend/database/seed.json
```

At runtime, `ModuleContext` exposes `ctx.persistence` when the module request has
an `app_id`. `ctx.db` is not injected and is not canonical. Generated
`backend/repo.py` is the only generated backend layer that should touch
persistence, and it should use `ctx.persistence.collection(module_id,
collection_name)` with values that match `data/contract.json`. Generated
module code must not call `get_mongo_client()` or hardcode database names.

Layer responsibilities:

- `handler.py` dispatches action calls to service methods only.
- `service.py` owns orchestration, validation, and event emission after state is
  committed; it calls repo methods for data access.
- `repo.py` owns persistence access through `ctx.persistence`.
- `policy.py` is rendered deterministically as optional ownership preflight. Runtime persistence enforces collection tenancy and owner_field independently; domain authorization stays in service.py.
- `schemas.py` owns typed document shapes and pure normalization helpers.

Runtime app loading behavior:

- missing `data/contract.json` is allowed for non-persistent apps.
- valid `data/contract.json` is loaded and indexed by owning surface and
  `entity`.
- invalid JSON or invalid shape fails app load.
- declared indexes are applied idempotently and verified against materialized
  Mongo metadata before startup reports readiness.
- additive migration files are loaded from `data/migrations/*.json`.
- migration states are recorded in `mozaiksai.AppDatabaseMigrations`.
- supported migration operations are `ensure_collection` and `ensure_index`.
- destructive migrations and arbitrary migration code are not supported.
- index readiness failures always fail startup; production persistent apps
  should also set `MOZAIKS_DATABASE_STARTUP_POLICY=required` so migration
  failures fail closed.

Compact neutral example:

```json
{
  "version": "1",
  "surfaces": [
    {
      "surface_id": "projects",
      "surface_kind": "module",
      "collections": [
        {
          "name": "projects",
          "entity": "Project",
          "scope": "app",
          "tenancy": "per_user",
          "owner_field": "owner_id",
          "ownership": {"surface_id": "projects", "surface_kind": "module"},
          "fields": [{"name": "owner_id", "type": "string", "required": true}],
          "indexes": [
            {
              "name": "project_owner_created_at",
              "keys": [
                {"field": "owner_id", "order": 1},
                {"field": "created_at", "order": -1}
              ]
            }
          ]
        }
      ]
    }
  ]
}
```

```python
class ProjectsRepo:
    async def _collection(self, ctx):
        persistence = getattr(ctx, "persistence", None)
        if persistence is None:
            raise RuntimeError("Persistence is not available for this app context.")
        return persistence.collection("projects", "projects")
```

```json
{
  "migration_id": "001_projects_tasks_indexes",
  "version": "1",
  "operations": [
    {"type": "ensure_collection", "module_id": "projects", "entity_name": "projects"},
    {
      "type": "ensure_index",
      "module_id": "projects",
      "entity_name": "projects",
      "index": {
        "name": "project_owner_created_at",
        "keys": [{"field": "owner_id", "order": 1}, {"field": "created_at", "order": -1}]
      }
    }
  ]
}
```

Current coverage includes runtime persistence tests, generated app persistence
smokes, downstream persistent projects generation replay, and live AppPlanAgent
fixture replay.

## `data_entity` Contract Upgrade

The existing `data_entity` runtime path is directionally correct but separate
from generated module repo persistence.

Today it accepts:

- `schema`
- `indexes`
- `write_strategy`

Current support can validate required fields, create declared indexes, and
enforce basic types/enums in the workflow data-entity lane. That does not mean
generated module repos should use `ctx.db`; generated module repos use
`ctx.persistence` instead.

To fully match this contract, runtime/platform persistence still needs:

- support safe deferred flush semantics
- record applied collection setup state

## Context Loading Contract

Workflows should continue to read builder artifacts through
`context_variables.yaml` `data_reference` sources.

Add canonical context variables such as:

- `data_contract`
- `database_migration_plan`
- `database_migration_status`

Do not make downstream workflows depend on ad hoc collection names that drift
from the persisted source-of-truth artifact.

## Current Drift To Remove

These are known inconsistencies in the current system:

1. `ValueEngine` writes `ValueManifests`, while downstream contexts still read
   from `Concepts`.
2. Builder metadata must be consolidated under the canonical `mozaiksai`
   database namespace.
3. prompts and tests must not fall back to old `ctx.db`,
   `backend/database/*`, or `backend/models/*` artifacts.
4. generated repo guidance must stay aligned with `ctx.persistence` as the
   runtime-supported persistence boundary.

## Recommended Implementation Order

1. Normalize concept persistence naming.
   - unify `ValueManifests` vs `Concepts`
2. Introduce `data_contract` as a typed `DesignDocs` artifact.
3. Persist it to `mozaiksai.DataContracts`.
4. Write `data/contract.json` during `AppGenerator`.
5. Move migration output to `data/migrations/`.
6. Persist migration docs to `mozaiksai.DatabaseMigrations`.
7. Keep generated `repo.py` guidance aligned with `ctx.persistence`.
8. Exercise a persistent generated app smoke test.
9. Teach refinement routing to apply the change-class DB rules in this doc.

## Relationship To Other Docs

- [end-to-end-build-lifecycle.md](end-to-end-build-lifecycle.md)
  - overall builder lifecycle
- [generated-frontend-surface-contract.md](../frontend/ui-system/generated-frontend-surface-contract.md)
  - persistent frontend surface ownership and realization boundaries
- [refinement-engine.md](../workflows/refinement-engine.md)
  - refinement routing and artifact-version Refinement Engine

This document defines the missing database layer that those docs assume.




## Runtime Ownership and Generated Policy Preflight

Persistent generated modules use the DesignDocs-approved collection `tenancy`,
`owner_field`, and `entity` from `data_contract`. `per_user` maps to authenticated
`ctx.persistence.principal.user_id`; `per_workspace` maps to authenticated
`ctx.persistence.principal.workspace_id`; `app_wide`
has no additional owner field. The runtime's app partition remains enforced
independently. `scope` describes namespace ownership (`app`, `platform`, or
`hosted`) and never determines tenancy. Generated contracts require complete
metadata and missing scoped identity fails closed; field names and ownership
are never guessed. Existing collections without ownership metadata receive no
additional row filter. Apps without scoped ownership retain their existing
persistence behavior. AppBuildPlan has no
second editable copy of this contract.

Repo calls use `ctx.persistence.collection(module_id, collection_name)` with the
declared collection `name`. Its declared `entity` is also resolved to that same
physical collection; unknown names fail closed. Owned collections force
`app.json.authRequired=true` during materialization and trigger the canonical
auth scaffold. Model-written public intent cannot disable that requirement.

Code renders `modules/{module_id}/backend/policy.py` and
`modules/{module_id}/backend/schemas.py` before worker output acceptance.
ServiceAgent owns the policy path and ModelAgent the schema path, but neither
emits source for a module that owns collections.
These helpers are optional preflight: `scoped_query(context, filters,
entity_name=collection_name)` and `scope_record(context, record,
entity_name=collection_name)` use the immutable persistence principal.
Multiple collections require an explicit `entity_name`. Runtime persistence
enforces ownership on every collection operation whether generated code uses
these helpers or passes its domain filters and records directly. Canonical
reads use the collection directly. Business authorization and lifecycle checks
remain in `service.py`.

Queries omit `app_id` because `ctx.persistence` injects that mandatory partition.
Owned filters are conjoined with it; existing app-wide operations reject extra
`app_id` filters. App-wide policies add no other row filter.
Persistence filters reads, counts, updates, deletes, and aggregations by the
declared owner field. Inserts stamp it from the authenticated principal and
reject conflicting supplied values; updates cannot transfer ownership. The
optional record preflight follows the same conflict rule. Request-bound
authority is checked on every operation, including cached collection handles.
Action inputs and requested workspace IDs are never authority. A registered
host hook may assert `verified_workspace_id` only after authenticated membership
verification; omitted assertions preserve token scope and explicit `None`
revokes it. Auth-disabled development uses an explicit logged development
principal rather than treating request scope as authenticated claims.
Aggregations cannot introduce
foreign collection rows or write output, and admin permissions do not disable
ownership. To let an owner share one original record for reading, an app-owned
`per_user` collection declares `read_grant: verified_teammate`. Its reviewed
module action calls `collection.set_read_grantee(record_id, reader_user_id)`
with the selected teammate's authenticated account ID. The owner can replace the
reader or pass `None` to revoke access. An absent or null declaration keeps
the default private behavior. The approved page, action and data contracts still
govern which operations the app exposes.

When a feature adds sharing to an existing private collection, Factory retains
an accepted page's Ask reference only if the reviewed page binds that module's
grant action and the module still declares the read. The accepted read must
be public, Ask-safe, side-effect free, and free of role or entitlement gates.
A partial design hint can identify the sharing control for this check. Write
authority still comes from the reviewed action and data contracts.
Newly reviewed grant or revoke actions belong in `module.yaml`. The
`persistence_contract` task serializes the approved `data/contract.json`
before its module model and service consumers run.

For the corresponding form and selected-record controls, see the
[AppGenerator assembly contract](appgenerator-output-assembly-contract.md).

When an app declares scoped collections, literal access to those physical
targets is denied. Unowned aliases use a bounded facade retaining normal
operations and safe aggregation, without raw database introspection or
foreign-collection stages. Apps without owned collections retain raw aliases.
Generated-module scanning rejects private backing attributes, raw-client and
context factories, and principal-binding internals even through ordinary aliases.
Separate declared startup-service workers retain their explicit driver contract;
request code cannot import those storage implementations. Scoped shared
collections require an explicit owning surface; missing ownership fails loading.
The runtime-owned fields `user_id` and `workspace_id` can only serve as the owner
field for their corresponding tenancy; `app_id` and `tenant_id` are not valid
per-user or per-workspace owner fields.

A refinement that changes collection tenancy, ownership, or `owner_field` must
also include a `business_services` task owning that module's `backend/policy.py`.
Changing only the persistence contract leaves the old policy inconsistent and
assembly rejects it. Deterministic rendering does not expand task ownership.
Existing policy artifacts also require their matching data contract at assembly;
missing scope metadata cannot turn a policy into unconstrained custom code.
