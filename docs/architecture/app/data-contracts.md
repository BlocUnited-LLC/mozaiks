# Data Contracts

Data contracts are the app infrastructure lane for durable app business data.
They declare collection ownership, alias-to-collection mappings, indexes,
cross-module aggregate access, and additive migrations in a deterministic file
contract that agents and runtime loaders can validate.

The canonical app-bundle artifact is:

```text
app/data/contract.json
```

Older generator code and fixtures may still mention `app/config/data.json`; that
path is no longer canonical. Docs, prompts, generated bundles, and hosted product
workspaces must use `app/data/contract.json`.

The default module persistence model remains:

```python
ctx.persistence.collection(module_id, collection_name)
```

Module collections read BSON datetimes as timezone-aware UTC values, including
timestamps inside nested objects. Compare them with an aware clock such as
`datetime.now(timezone.utc)`. The setting is local to the module collection.

For a conditional edit, include content and state predicates in the atomic
update filter. The runtime binds the version for a reviewed record action.
For a service-managed version the repository must bind it explicitly.
A zero `matched_count` means the condition failed. A matched write can leave the data unchanged.
Return the persisted record to the client, including its stored version.

### Reviewed changes to one record

For a generated custom action that requires `expected_updated_at`, send the
selected row's ID and its original `updated_at` together. Capture both when
opening an editor. Approve only the version displayed to the reviewer. A
background refresh must never silently replace a draft's version.

The executor validates an offset-aware timestamp at BSON millisecond precision
and consumes this request field before calling the handler. For the selected
module collection the Mongo adapter adds the ID and expected timestamp to the
existing ownership and business predicates in one conditional update or
delete. A successful update advances the timestamp by at least one stored
millisecond. The service must reread the persisted row and emit success only
after the write succeeds. Keep prior side effects out of the action.

The browser sends `expected_updated_at` in the request. Handlers and services
cannot read that key from their arguments. Leave the action schema intact and
let the runtime enforce the original version even if the service rereads the
row. A separately declared `updated_at` business input remains available.

Missing or malformed versions return HTTP 400. A failed write precondition
returns HTTP 409 (`RECORD_CONFLICT`). Keep the unsaved draft visible and offer
reload and review. Never retry with a freshly fetched version on the user's
behalf. This is a single-record precondition. It does not make a multi-step
service transactional.

BSON stores dates to the millisecond. A fresh Python clock value can differ
from the reread value even after a successful write. Only for service-managed
versions, use `next_record_timestamp(stored["updated_at"])` from
`mozaiksai.core.runtime.persistence` for the new value. Pass the current
database value to this helper. Keep the client's expected version in the
filter. Even two edits in the same millisecond must have distinct versions.
AppGenerator flags direct equality checks against a newly written raw
datetime in custom repositories and returns the location to the service owner.

When items can only be appended and share a hard limit, the list itself can
own the total. Declare a unique index on the scoped list identity and position.
Compute the sum and maximum position together in a scoped aggregation across
the full list. Check the limit before inserting at the next position. If a
competing insert wins that position, recompute both values and check capacity
again before a bounded retry. Preserve other uniqueness errors. Changes to
existing items require separate concurrency controls.

Use the declared collection `name` for `collection_name`; an explicit declared
`entity` resolves to the same collection and ownership policy. Unknown references
fail closed when a data contract is loaded. Generated durable data declares
`app/data/contract.json`, including ownership, stable collection names, and
indexes that must be applied at startup.

## Contract Shape

The contract has four distinct sections. They should not be collapsed into one
loose object.

```json
{
  "version": "1",
  "metadata_kind": "data_contract",
  "app_id": "my-app",
  "aliases": [
    {
      "alias": "orders.lifecycle",
      "collection": "orders",
      "owner_module": "orders"
    }
  ],
  "surfaces": [
    {
      "surface_id": "orders",
      "surface_kind": "module",
      "collections": [
        {
          "name": "order",
          "entity": "order",
          "mongo_collection": "orders",
          "data_alias": "orders.lifecycle",
          "scope": "app",
          "ownership": {
            "surface_id": "orders",
            "surface_kind": "module"
          },
          "fields": [
            {"name": "order_id", "type": "string", "required": true},
            {"name": "owner_id", "type": "string", "required": true},
            {"name": "status", "type": "string", "required": true}
          ],
          "indexes": [
            {
              "name": "order_owner_status",
              "keys": [
                {"field": "owner_id", "order": 1},
                {"field": "status", "order": 1}
              ]
            }
          ],
          "lifecycle": {
            "write_mode": "module_action",
            "migration_policy": "additive_only"
          }
        }
      ]
    }
  ],
  "shared_collections": [],
  "documented_alias_exclusions": [],
  "policies": {
    "default_scope_field": "owner_id",
    "allow_destructive_migrations": false
  }
}
```

### `aliases`

`aliases` is the global name map. It gives module code and app-data helpers a
stable logical alias such as `orders.lifecycle` while keeping the literal Mongo
collection name centralized.

Aliases are addressability metadata. An alias alone does not mean the runtime
will create indexes for the collection. Index application comes from surfaced
collections.

### `surfaces`

`surfaces` is the executable data ownership contract. Each surface groups the
collections owned by a module, workflow, Refinement Engine surface, external
integration, or UI-only surface.

For module-owned business data, each collection should declare:

- `name` (the storage name) and `entity` (an entry from the owning surface's
  `primary_entities`)
- `mongo_collection` when the literal collection name must be stable
- `data_alias` when app-data helpers should resolve it by alias
- `ownership.surface_id` and `ownership.surface_kind`
- `fields`
- `indexes` when runtime startup should plan/apply indexes
- `lifecycle.write_mode`
- `lifecycle.migration_policy`

When editing a field must invalidate protected state, declare a single reviewed
module action for the edit. For example, a revision can atomically store a new
text and clear a prior approval. Keep the approval and its timestamp out of
public inputs. Compare against the saved version, preserve approval on unchanged
text and exclude a parallel canonical update that would bypass the rule.

For a module-owned collection, `lifecycle.module_writes` can specify the
canonical actions and public input fields. For example, this collection allows
a customer to open an order and update its instructions. A separate approved
action can populate the review result.

```json
{
  "write_mode": "module_action",
  "migration_policy": "additive_only",
  "module_writes": [
    {"operation": "create", "fields": ["description", "instructions"]},
    {"operation": "update", "fields": ["instructions"]}
  ]
}
```

The compiler supplies the record key on update and delete. The runtime supplies
ownership, and canonical writes manage declared date timestamps. Omit those
fields from the lists. Declare delete with an empty field list when the app
should offer it. An empty `module_writes` list disables all canonical writes.
An absent or null list keeps the existing create, update and delete defaults.
Custom actions, their permissions, and workflow result subscriptions retain
their own explicit contracts.

The index runner only applies indexes declared in
`surfaces[*].collections[*].indexes`. It validates index names, ordered keys,
and supported options, compares them with existing Mongo indexes, and creates
missing indexes idempotently. The canonical per-index options are `unique`,
`sparse`, `partialFilterExpression`, `collation`, `expireAfterSeconds`,
`hidden`, and `wildcardProjection`. Nested option documents are compared
semantically, so object key order does not matter; compound index key order
does matter. `background` is non-materialized compatibility metadata and does
not participate in readiness.

Index readiness is exact and fail closed:

- the same name with different keys or options is a conflict
- the same ordered keys under another name are a conflict, even when the other
  options match, because the declared name is part of the canonical identity
- a missing index is created with the complete declared option set, awaited,
  reread from Mongo, and accepted only when the materialized definition matches
- inspection, creation, and post-creation verification failures propagate
- the runtime never drops or rewrites an existing index

Platform startup awaits this check whenever persistence is enabled and a loaded
data contract declares indexes. Persistence is enabled by a configured Mongo
connection, `MOZAIKS_DATABASE_STARTUP_POLICY=required`, or a production
environment. A conflict or backend error then aborts startup even when the
general database startup policy is `best_effort`; that policy continues to
govern additive migration failure handling. Local best-effort workflows with no
Mongo connection skip index readiness, preserving intentionally non-persistent
operation even when a generated fixture contains a data contract.

### Changing an existing index

Index option changes are compatibility migrations, not in-place runtime
repairs. Before changing a contract, inspect the live collection and validate
that existing data satisfies the new constraint (especially uniqueness and
partial-filter changes). Create an additive replacement under a new name when
Mongo permits both definitions. If Mongo rejects coexistence, schedule an
operator-controlled maintenance step to remove the obsolete index, then deploy
the new contract and let startup create and verify its replacement. Remove old
contract declarations only after the replacement is verified. The runtime does
not automatically drop a conflicting index because that could change query or
write correctness without operator review.

### `shared_collections`

`shared_collections` declares intentional cross-module access to one literal
collection. Use it when one module owns the aggregate but another module may
read it or update a narrow lifecycle slice.

This section is a guardrail, not an index source. If the shared collection also
needs runtime-managed indexes, surface the collection under its owner in
`surfaces`.

An entry identifies the shared collection by a literal `mongo_collection`, or
by its owner's `owner_module` and declared `name` when the storage name is
derived from the module. It lists the receiving modules in `shared_with` or
`read_by`; the `access` and `purpose` notes are not enforced.

### Platform modules mounted into a workspace

A host can mount platform modules into a workspace; Studio mounts the packaged
`factory_app/app/modules`. Those modules declare their collections in their own
bundle's `data/contract.json`, using this same shape with `scope: platform`.
Runtime persistence composes the two contracts per dispatching module:

- an app module keeps the workspace contract as its allow-list and cannot reach
  a collection a mounted platform module declares, even when the workspace has
  no contract;
- a mounted platform module may reach only its own declared collections,
  collections another mounted platform module shares with it in
  `shared_collections`, and collections the workspace declares under its
  surface or shares with it;
- undeclared collections are refused for both.

Shares are enforced only for mounted platform modules; app modules keep the
workspace contract's existing, module-agnostic allow-list. A workspace that
overrides a platform module by id owns that module's data, and the platform
declarations for it, including shares made to or by it, no longer apply.
Redeclaring a mounted platform module's collection in the workspace contract
fails app load. Platform declarations carry no indexes into the workspace.

When platform declarations are mounted, every module's collection handles
reject foreign-collection aggregation and aggregation writes, including nested
stages. Literal aliases use the bounded Mongo facade rather than exposing
database handles. These protections also apply to `app_wide` collections and
workspaces with no data contract; they do not depend on per-user ownership.
Workspace literal grants cannot bypass the reservations of other mounted
platform modules, including by naming a collection's derived storage name.

### `documented_alias_exclusions`

`documented_alias_exclusions` is an explicit non-executable review ledger. It
answers: "this alias exists, so why is it not surfaced with index specs or
shared-access guardrails in this contract pass?"

Use it for aliases that are intentionally out of scope, usually because they
are single-owner collections, require a separate persistence review, or use a
temporary/manual indexing path.

Example:

```json
{
  "module": "billing",
  "aliases": ["billing.processed_webhook_events"],
  "reason": "single-owner billing collection; no cross-module access guardrail is declared in this phase"
}
```

The index planner reports these entries as `skipped`. It does not create,
delete, or compare indexes from them. This makes omissions auditable without
turning every known alias into a runtime indexing command.

## Deterministic Agent Output

Agents should produce data contracts as strict structured outputs, then
materialize the approved object to `app/data/contract.json`.

Generation should follow this order:

1. DesignDocs emits a typed `data_contract` object with finite fields, explicit
   surface ownership, declared fields, declared indexes, shared access, and
   migration policy.
2. AppGenerator carries that object into the staged app bundle without inventing
   extra helper code.
3. Module generation derives `backend/repo.py`, `backend/policy.py`, and
   `backend/schemas.py` from the same collection/entity contract.
4. Runtime app loading validates the JSON shape and indexes collections by
   owning surface and `entity` (or `name` when no entity is declared).
5. Startup index application plans or applies only declared surfaced indexes.
6. Additive migrations live under `app/data/migrations/{migration_id}.json` and
   are applied in deterministic filename order.

At scale, the important rule is that agents never infer database authority from
prose, module code, or sampled live collections. They emit structured contract
objects. Runtime code then validates and applies the small supported subset:
alias resolution, entity indexing, idempotent index creation, and additive
migration operations.

## Boundaries

`AppData` takes an immutable alias snapshot when constructed. Resolving its
default aliases reads the active data contract once, regardless of alias count.
A later `AppData` construction reads the current workspace and contract again;
existing views keep their original mapping. Explicit alias maps and contracts
that resolve to nonempty mappings supply the view without reading the default
contract. Empty mappings retain the existing default-resolution behavior.

- `app/data/contract.json` is declarative metadata, not Python code.
- Do not put helper Python files under `app/data/`.
- Module repos may use data contract aliases only when the module and access
  path are declared in the contract.
- `handler.py` and `service.py` must not access persistence directly.
- `repo.py` owns persistence calls through `ctx.persistence`.
- Shared access must be declared before another module reads or mutates a
  collection it does not own.
- Destructive migrations, document rewrites, collection drops, and arbitrary
  migration code are not supported by the generated app migration contract.

## Complex Workspace Example

`C:\Repos\BlocUnitedRepo\mozaiks-app\app\data\contract.json` is explicit because
that workspace has existing literal Mongo collection names, shared aggregates,
cross-module reads, and many index expectations. Those requirements are within
the generic app data contract boundary. A generated app with the same
requirements should use the same explicit contract shape.

- `aliases` lists stable app aliases such as `hosting.apps` and maps them to
  literal Mongo collections.
- `surfaces` declares the module-owned collections whose fields and indexes are
  runtime-auditable.
- `shared_collections` records the few aggregates intentionally shared across
  modules, such as an app registry collection extended by hosting lifecycle
  state.
- `documented_alias_exclusions` records aliases reviewed but intentionally not
  surfaced in this pass.

That file should be read as a declarative authority map, not as special hosted
runtime code.
