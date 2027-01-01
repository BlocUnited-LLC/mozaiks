import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from factory_app.workflows._shared.document_revision import document_revision_baseline
from factory_app.workflows._shared.platform.build_target import require_build_binding, stock_export
from factory_app.workflows._shared.revision_app_source import (
    design_revision_source,
    revision_baseline_required,
)
from factory_app.workflows._shared.surface_ownership import (
    declare_collection_entities,
    entity_ownership_facts,
    normalize_surface_ownership,
    related_entity_name,
    selected_subscription_contract,
)
from factory_app.workflows.DesignDocs.tools.hook_accepted_module_actions import (
    validate_implicit_revision_writes,
)
from factory_app.workflows.DesignDocs.tools.page_input import validate_page_inputs
from logs.logging_config import get_workflow_logger
from mozaiksai.core.artifacts import persist_summary_artifact
from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore, concept_build_input
from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
from mozaiksai.core.runtime.persistence.collection_writes import MissingCreateDefaults
from mozaiksai.core.runtime.persistence.intent_loader import (
    iter_data_contract_collections,
    validate_collection_ownership,
)
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import (
    compile_data_contract,
    describe_page_path_collisions,
    page_path_collisions,
)
from mozaiksai.core.workflow.generator_support.data_contract_fields import (
    canonical_write_fields,
    normalize_search_by,
    normalize_structured_defaults,
    validate_collection_fields,
)
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    access_policy_sha256,
    collection_read_grants,
    explicit_module_writes,
    validate_design_page_roles,
)
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    CANONICAL_WRITE_OPERATIONS,
    canonical_read_actions_for_surface,
    canonical_write_action_id,
    canonical_write_actions_for_surface,
)
from mozaiksai.core.workflow.generator_support.module_role_grants import (
    PackAuthorization,
    compiled_role_grants,
    validate_access_policy,
    validate_reviewed_pack_data,
    verified_pack_authorization,
)
from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
    MissingPackSmokeRole,
    validate_pack_smoke_roles,
)
from mozaiksai.core.workflow.generator_support.persistence_artifacts import (
    normalize_data_contract_indexes,
)
from mozaiksai.core.workflow.ui_tools import use_ui_tool

logger = get_workflow_logger("design_docs")


class _AccessPolicyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "request_changes"]
    approved: StrictBool
    review_id: StrictStr
    rationale: StrictStr = Field(default="", max_length=4000)
    status: Literal["submitted"] = "submitted"
    workflow_name: Literal["DesignDocs"] = "DesignDocs"
    ui_event_id: str | None = None


class _AccessPolicyCancellation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["cancel"]
    status: Literal["cancelled"]
    ui_event_id: str | None = None


def _workflow_review_checkpoints(surface_map: dict[str, Any], context: Any) -> list[str]:
    surfaces = surface_map["surfaces"]
    has_workflow = any(surface["surface_kind"] == "workflow" for surface in surfaces)
    checkpoints = []
    if not has_workflow:
        intent = _cv_get(context, "change_intent") or {}
        impact = _cv_get(context, "impact_set") or {}
        if context.get("build_mode") != "revision" or not (
            intent.get("requires_workflow_revision") is True
            or "workflow_bundle" in (impact.get("affected_declarative_families") or [])
        ):
            return []
        checkpoints.append("This design declares no workflow surfaces.")

    for surface in surfaces:
        kind = surface["surface_kind"]
        events = surface.get("events_emitted") or []
        triggers = surface.get("workflow_triggers") or []
        facts = []
        if events and kind in {"module", "workflow"}:
            facts.append("Emitted events include " + ", ".join(events) + ".")
        if triggers:
            facts.append("Declared workflow triggers include " + ", ".join(triggers) + ".")
        elif kind == "workflow":
            facts.append("No workflow triggers are declared.")
        if facts:
            name = surface["surface_id"]
            if kind == "workflow" and surface.get("label") and surface["label"] != name:
                name = f"{surface['label']} ({name})"
            checkpoints.append(f"{kind.replace('_', ' ').capitalize()} {name}. " + " ".join(facts))
    return checkpoints


async def _review_access_policy(
    policy: dict[str, Any], *, experience_spec: dict[str, Any], surface_map: dict[str, Any],
    binding: Any, context_variables: Any,
    pack_authorization: PackAuthorization | None = None, data_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    page_roles = validate_design_page_roles(experience_spec, policy)
    identities = [row.model_dump() for row in (pack_authorization.identities if pack_authorization else ())]
    module_writes = explicit_module_writes(data_contract)
    read_grants = collection_read_grants(data_contract)
    receipt = {
        "status": "not_required", "policy_sha256": access_policy_sha256(
            policy, experience_spec, pack_identities=identities, module_writes=module_writes, read_grants=read_grants,
        ),
        "target_app_id": binding.target_app_id, "build_id": binding.build_id,
        "pack_identities": identities,
    }
    empty_scope = not (module_writes or read_grants or identities or policy["grants"] or any(page_roles.values()))
    if empty_scope and not context_variables.get("design_docs_review_requested_changes"):
        return receipt
    user_id, chat_id = _cv_get(context_variables, "user_id"), _cv_get(context_variables, "chat_id")
    if not user_id or not chat_id:
        raise ValueError("Design permissions require an authenticated owner review in this chat")
    review_id = uuid4().hex
    labels = {role["role_id"]: role["label"] for role in policy["roles"]}
    checkpoints = _workflow_review_checkpoints(surface_map, context_variables)
    checkpoints.extend(f"{role['label']} ({role['role_id']}): {role['description']}" for role in policy["roles"])
    if empty_scope:
        checkpoints.append("The revised design selects no reusable packs, grants no role permissions and has no role-gated pages.")
    checkpoints.extend(
        f"{labels[grant['role_id']]} may {', '.join(grant['actions'])} on {grant['collection']}."
        for grant in policy["grants"]
    )
    for row in module_writes:
        collection = f"{row['module']}.{row['collection']}"
        if not row["actions"]:
            checkpoints.append(f"{collection} has no canonical module write actions.")
        for action, fields in row["actions"].items():
            inputs = "client-editable fields " + ", ".join(fields) if fields else "no client-editable fields"
            checkpoints.append(f"{collection} allows {action} with {inputs}.")
    for row in read_grants:
        checkpoints.append(f"{row['module']}.{row['collection']} lets an owner share one record with one verified teammate "
                           "in the same workspace. The teammate can read it. Only the owner can edit or change sharing.")
    checkpoints.extend(f"Selected pack {row['pack_id']} version {row['version']} ({row['digest']})." for row in identities)
    from factory_app.workflows._shared.pack_selection import rows_for_pack_choices

    reviewed_packs = rows_for_pack_choices(context_variables, identities)
    checkpoints.extend(
        f"Managed provider choice: {row['id']}. Approve only if you choose this provider for this app. "
        "Selection does not activate a provider, collect payment, or grant entitlements."
        for row in reviewed_packs
        if row.get("capability_source") == "managed_capability"
    )
    checkpoints.extend(
        f"Page {route}: " + (
            "requires a verified role of " + ", ".join(f"{labels[role]} ({role})" for role in roles) + "."
            if roles else "no page-role gate; authentication and record ownership still apply."
        )
        for route, roles in page_roles.items()
    )
    def readable(name: str) -> str:
        return name.replace("_", " ").replace("-", " ")

    role_note = "Login does not assign roles." if policy["roles"] else ""
    permissions_breakdown = {
        "features": [
            str(surface.get("label") or readable(surface["surface_id"]))
            for surface in surface_map["surfaces"] if surface["surface_kind"] in {"module", "workflow"}
        ],
        "access": ([role_note] if role_note else []) + [
            f"{labels[grant['role_id']]} can {', '.join(map(readable, grant['actions']))} in {readable(grant['collection'])}."
            for grant in policy["grants"]
        ] + [
            f"{', '.join(labels[role] for role in roles)} can open {readable(route.strip('/')) or 'Home'}."
            for route, roles in page_roles.items() if roles
        ] + [
            f"An owner can share a {readable(row['collection'])} record with one verified teammate in the same workspace. "
            "The teammate can read it. Only the owner can edit it or change sharing."
            for row in read_grants
        ] + [
            f"{readable(row['collection'])} supports " + ", ".join(map(readable, row["actions"])) + "."
            for row in module_writes if row["actions"]
        ] + [
            f"Selected pack: {readable(row['pack_id'])}." for row in identities
        ] + [
            f"Selected managed provider: {row['id']}. Approval does not activate it or collect payment."
            for row in reviewed_packs
            if row.get("capability_source") == "managed_capability"
        ],
    }
    raw_response = await use_ui_tool(
        "save_design_docs_bundle",
        {
            "title": "Review app permissions",
            "summary": (
                "Review the listed read and write actions, who can use app features, and any selected packs."
                + (f" {role_note}" if role_note else "")
            ),
            "review_id": review_id, "checkpoints": checkpoints,
            "permissions_breakdown": permissions_breakdown,
            "actions": [
                {"id": action, "label": label, "variant": variant, "approved": action == "approve",
                 "payload": {"review_id": review_id}}
                for action, label, variant in (
                    ("approve", "Approve permissions", "primary"),
                    ("request_changes", "Request changes", "secondary"),
                )
            ],
        },
        chat_id=str(chat_id), workflow_name="DesignDocs", display="inline",
    )
    if isinstance(raw_response, dict) and raw_response.get("status") == "cancelled":
        _AccessPolicyCancellation.model_validate(raw_response)
        return {**receipt, "status": "cancel"}
    response = _AccessPolicyResponse.model_validate(raw_response)
    if response.review_id != review_id or response.approved is not (response.action == "approve"):
        raise ValueError("Role permission review does not match this design")
    return {
        **receipt, "status": response.action, "review_id": review_id,
        "reviewed_by": str(user_id), "reviewed_at": datetime.now(UTC).isoformat(),
        "rationale": response.rationale.strip(),
    }


class DesignDocKinds:
    FRONTEND: str = "frontend"
    BACKEND: str = "backend"
    DATABASE: str = "database"
    UI_SCHEMA: str = "ui_schema"


_DOC_KINDS = (
    DesignDocKinds.FRONTEND,
    DesignDocKinds.BACKEND,
    DesignDocKinds.DATABASE,
    DesignDocKinds.UI_SCHEMA,
)
_FIRST_DOC = DesignDocKinds.FRONTEND
_LAST_DOC = DesignDocKinds.UI_SCHEMA


async def _upsert_design_doc(
    *,
    store: BuilderArtifactStore,
    app_id: str,
    user_id: str | None,
    kind: str,
    stage: str,
    content: str,
    source_workflow: str,
    source_chat_id: str | None,
    extra_fields: dict[str, Any] | None = None,
) -> None:
    await store.upsert_design_doc(
        app_id=app_id,
        user_id=user_id,
        kind=kind,
        stage=stage,
        content=content,
        source_workflow=source_workflow,
        source_chat_id=source_chat_id,
        extra_fields=extra_fields,
    )


async def _mark_design_docs_status(
    *,
    store: BuilderArtifactStore,
    app_id: str,
    user_id: str | None,
    stage: str,
    status: str,
    error: str | None = None,
) -> None:
    await store.mark_design_doc_status(
        app_id=app_id,
        user_id=user_id,
        stage=stage,
        status=status,
        kinds=_DOC_KINDS,
        error=error,
    )


def _cv_get(context_variables: Any, key: str) -> Any | None:
    """Read a context value as plain data.

    Every live container freezes on read, so without detach() this returns a
    MappingProxyType and every `isinstance(..., dict)` on the result is False.
    #671's workflow-surface guard was dead in production for exactly that
    reason until #708 detached at its one call site; detaching here is what
    keeps the next reader from rediscovering it.
    """
    if context_variables is None:
        return None
    if hasattr(context_variables, "get"):
        try:
            return detach(context_variables.get(key))
        except Exception:
            return None
    data = getattr(context_variables, "data", None)
    if isinstance(data, dict):
        return detach(data.get(key))
    return None


def _cv_set(context_variables: Any, key: str, value: Any) -> None:
    if context_variables is None:
        return
    setter = getattr(context_variables, "set", None)
    if callable(setter):
        try:
            setter(key, value)
            return
        except Exception:
            return
    data = getattr(context_variables, "data", None)
    if isinstance(data, dict):
        data[key] = value


def _refused(
    context_variables: Any,
    reason: str,
    detail: str,
    *,
    outcome: str = "revise",
) -> dict[str, Any]:
    """Report a rejection the agent can act on.

    The declared `outcome` is what keeps it intact: a payload without one is
    unrecognised by tool-outcome validation, which discards it for
    `invalid_tool_outcome` and loses the text naming what was wrong. The same
    text is written to `design_docs_save_feedback`, because the retry turn reads
    the reason from context rather than from this return value.

    `revise` repairs the design and `reselect` repairs a pack mismatch.
    Only `review_changes` preserves the structural attempt count after an
    owner correction. `blocked` ends the workflow when a retry cannot help.
    """
    _cv_set(context_variables, "design_docs_save_feedback", detail)
    _cv_set(context_variables, "design_docs_failure_feedback", detail)
    return {"ok": False, "outcome": outcome, "reason": reason, "error": detail}


def _normalize_kind(kind: str) -> str | None:
    if not isinstance(kind, str):
        return None
    k = kind.strip().lower()
    if k in {DesignDocKinds.FRONTEND, DesignDocKinds.BACKEND, DesignDocKinds.DATABASE, DesignDocKinds.UI_SCHEMA}:
        return k
    return None


def _extract_bundle(context_variables: Any) -> dict[str, Any] | None:
    if context_variables is None:
        return None

    raw = detach(_cv_get(context_variables, "structured_output"))
    if not isinstance(raw, dict):
        return None

    return raw


def _canonical_surface_map(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("surface_map must be an object")
    surfaces = raw.get("surfaces")
    if not isinstance(surfaces, list) or not surfaces:
        raise ValueError("surface_map.surfaces must be a non-empty list")
    for idx, surface in enumerate(surfaces):
        if not isinstance(surface, dict):
            raise ValueError(f"surface_map.surfaces[{idx}] must be an object")
    return {"surfaces": surfaces}


def _realize_undeclared_workflow_surfaces(
    surface_map: dict[str, Any],
    data_contract: Any,
    concept_blueprint: Any,
) -> list[dict[str, Any]]:
    """Realize a workflow surface the approved concept never asked for as the app surface it is.

    An app whose concept records no agentic capabilities cannot carry an AI
    workflow: downstream `pattern_selection` compares its workflow partition
    against the map and fails the build terminally. A live tool-lending library
    whose concept recorded `agentic_capabilities: []` still got

        surface_map: module tool_catalog, workflow borrow_requests, ui_only overdue_list

    Refusing it did not help: the model changes its output at most once after a
    rejection and then resubmits it unchanged until the run is blocked. The
    correction is determined by what the surface declares, so it is constructed
    here: a surface with entities, mutations, reads or collections of its own is
    durable app logic (`module`), any other is presentation (`ui_only`). Its
    data_contract group and the collections it owns (grouped or shared) take
    the same kind, and a collection it owns written by `workflow_write` is
    written by the module instead: no workflow exists to write it. Each
    correction is returned for the saved record.

    Accept any mapping, not only `dict`. Every live container freezes on read, so
    the caller receives a `MappingProxyType`; an `isinstance(..., dict)` test made
    the original guard a no-op in production while its tests passed on plain
    dicts. The caller detaches as well, because a silent skip here is
    indistinguishable from an approved concept.
    """
    if not isinstance(concept_blueprint, Mapping):
        return []  # no approved concept in scope; nothing to judge against
    if "agentic_capabilities" not in concept_blueprint or concept_blueprint.get("agentic_capabilities"):
        return []
    contract = data_contract if isinstance(data_contract, dict) else {}
    groups = [group for group in contract.get("surfaces") or [] if isinstance(group, dict)]
    grouped = [
        (group.get("surface_id"), collection)
        for group in groups for collection in group.get("collections") or [] if isinstance(collection, dict)
    ]
    grouped.extend(
        (None, collection) for collection in contract.get("shared_collections") or [] if isinstance(collection, dict)
    )
    realized: list[dict[str, Any]] = []
    for surface in surface_map.get("surfaces") or []:
        if surface.get("surface_kind") != "workflow":
            continue
        surface_id = str(surface.get("surface_id"))
        owned = [
            collection for group_id, collection in grouped
            if surface_id in {group_id, (collection.get("ownership") or {}).get("surface_id")}
        ]
        durable = surface.get("primary_entities") or surface.get("owned_mutations") or surface.get("custom_reads")
        kind = "module" if durable or owned else "ui_only"
        surface["surface_kind"] = kind
        for group in groups:
            if group.get("surface_id") == surface_id:
                group["surface_kind"] = kind
        rewritten: list[str] = []
        for collection in owned:
            ownership = collection.get("ownership")
            if isinstance(ownership, dict) and ownership.get("surface_id") == surface_id:
                ownership["surface_kind"] = kind
            lifecycle = collection.get("lifecycle")
            if kind == "module" and isinstance(lifecycle, dict) and lifecycle.get("write_mode") == "workflow_write":
                lifecycle["write_mode"] = "module_action"
                rewritten.append(str(collection.get("name")))
        entry: dict[str, Any] = {
            "surface_id": surface_id, "owner": str(surface.get("owner") or "app"), "removed_collections": [],
            "realized_surface_kind": {"from": "workflow", "to": kind},
        }
        if rewritten:
            entry["module_written_collections"] = rewritten
        realized.append(entry)
    # With no workflow in the app, a module collection declared workflow_write is the module's to write too.
    kinds = {surface.get("surface_id"): surface.get("surface_kind") for surface in surface_map.get("surfaces") or []}
    others: dict[str, list[str]] = {}
    for group_id, collection in grouped:
        owner_id = (collection.get("ownership") or {}).get("surface_id") or group_id
        lifecycle = collection.get("lifecycle")
        if (
            kinds.get(owner_id) == "module" and isinstance(lifecycle, dict)
            and lifecycle.get("write_mode") == "workflow_write"
        ):
            lifecycle["write_mode"] = "module_action"
            others.setdefault(str(owner_id), []).append(str(collection.get("name")))
    for owner_id, names in others.items():
        existing = next((entry for entry in realized if entry["surface_id"] == owner_id), None)
        if existing is not None:
            existing["module_written_collections"] = [*existing.get("module_written_collections", []), *names]
        else:
            realized.append({
                "surface_id": owner_id, "owner": "app", "removed_collections": [], "module_written_collections": names,
            })
    return realized


def _drop_canonical_custom_reads(
    records: list[dict[str, Any]], surface_map: dict[str, Any], data_contract: dict[str, Any],
) -> None:
    """Code owns each module collection's list/get reads; the same ids declared as custom reads go.

    The read exists either way, so a design listing ``list_tasks`` among its
    custom reads is determined, not a decision: the live model changes a
    rejected design at most once, and refusing it blocked a run. Canonical reads
    exist only for module-owned collections, so a workflow or ui_only surface
    keeps what it lists. Runs after ownership normalization, against the
    collections each surface still owns. The removal is recorded as
    ``removed_reads`` on the surface's own record (a workflow surface realized
    as a module, for one), or on a new one.
    """
    for surface in surface_map.get("surfaces") or []:
        reads = surface.get("custom_reads")
        if not isinstance(reads, list):
            continue  # the collection checks below name what is wrong with it
        try:
            canonical = set(canonical_read_actions_for_surface(surface, data_contract))
        except ValueError:
            continue  # the collection checks below name what is wrong with the contract
        duplicates = list(dict.fromkeys(read for read in reads if isinstance(read, str) and read in canonical))
        if not duplicates:
            continue
        surface["custom_reads"] = [read for read in reads if read not in duplicates]
        surface_id, owner = str(surface.get("surface_id")), str(surface.get("owner") or "app")
        entry = next((item for item in records if (item["surface_id"], item["owner"]) == (surface_id, owner)), None)
        if entry is None:
            entry = {"surface_id": surface_id, "owner": owner, "removed_collections": []}
            records.append(entry)
        entry["removed_reads"] = duplicates


def _mirror_collection_kinds(data_contract: dict[str, Any], surface_map: dict[str, Any]) -> list[dict[str, Any]]:
    """Give each collection its owning surface's kind; the surface_map declares it once.

    ``ownership.surface_kind`` repeats the owner's ``surface_kind``, so a stale
    copy (a surface the design made a module without updating its collections)
    is determined. Returns one record per surface whose collections changed.
    """
    kinds = {surface.get("surface_id"): surface.get("surface_kind") for surface in surface_map.get("surfaces") or []}
    owners = {surface.get("surface_id"): surface.get("owner") for surface in surface_map.get("surfaces") or []}
    mirrored: dict[str, list[str]] = {}
    groups = [(group["surface_id"], group["collections"]) for group in data_contract["surfaces"]]
    groups.append(("", data_contract["shared_collections"]))
    for group_id, collections in groups:
        for collection in collections:
            ownership = collection.get("ownership") if isinstance(collection, dict) else None
            if not isinstance(ownership, dict):
                continue
            owner_id = ownership.get("surface_id")
            if owner_id not in kinds or (group_id and owner_id != group_id):
                continue
            if ownership.get("surface_kind") != kinds[owner_id]:
                ownership["surface_kind"] = kinds[owner_id]
                mirrored.setdefault(str(owner_id), []).append(str(collection.get("name")))
    return [
        {
            "surface_id": surface_id, "owner": str(owners.get(surface_id) or "app"), "removed_collections": [],
            "mirrored_collection_kinds": names,
        }
        for surface_id, names in mirrored.items()
    ]


def _canonical_data_contract(
    raw: Any,
    *,
    app_id: str,
    artifact_version_id: str | None,
    surface_map: dict[str, Any],
    allow_empty: bool = False,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("data_contract must be an object")

    raw_surfaces = raw.get("surfaces")
    if not isinstance(raw_surfaces, list) or (not raw_surfaces and not allow_empty):
        raise ValueError("data_contract.surfaces must be a non-empty list")

    known_surface_ids = {
        str(surface.get("surface_id")): str(surface.get("surface_kind"))
        for surface in surface_map.get("surfaces", [])
        if isinstance(surface, dict) and surface.get("surface_id")
    }

    normalized_surfaces = []
    for index, surface in enumerate(raw_surfaces):
        if not isinstance(surface, dict):
            raise ValueError(f"data_contract.surfaces[{index}] must be an object")
        surface_id = str(surface.get("surface_id") or "").strip()
        surface_kind = str(surface.get("surface_kind") or "").strip()
        if not surface_id or not surface_kind:
            raise ValueError(f"data_contract.surfaces[{index}] requires surface_id and surface_kind")
        expected_kind = known_surface_ids.get(surface_id)
        if expected_kind and expected_kind != surface_kind:
            raise ValueError(
                f"data_contract.surfaces[{index}] surface_kind must match surface_map "
                f"for '{surface_id}'"
            )
        collections = surface.get("collections")
        if not isinstance(collections, list):
            raise ValueError(f"data_contract.surfaces[{index}].collections must be a list")
        normalized_surfaces.append(
            {
                "surface_id": surface_id,
                "surface_kind": surface_kind,
                "collections": collections,
            }
        )

    shared_collections = raw.get("shared_collections")
    if shared_collections is None:
        shared_collections = []
    if not isinstance(shared_collections, list):
        raise ValueError("data_contract.shared_collections must be a list")

    policies = raw.get("policies")
    if policies is None:
        policies = {
            "default_scope_field": "app_id",
            "allow_destructive_migrations": False,
        }
    if not isinstance(policies, dict):
        raise ValueError("data_contract.policies must be an object")

    default_scope_field = str(policies.get("default_scope_field") or "app_id").strip()
    if not default_scope_field:
        raise ValueError("data_contract.policies.default_scope_field must be non-empty")

    return normalize_data_contract_indexes({
        "version": str(raw.get("version") or "1"),
        "app_id": str(app_id),
        "artifact_version_id": str(artifact_version_id).strip() if artifact_version_id else None,
        "surfaces": normalized_surfaces,
        "shared_collections": shared_collections,
        "policies": {
            "default_scope_field": default_scope_field,
            "allow_destructive_migrations": bool(policies.get("allow_destructive_migrations", False)),
        },
    })


def _entity_home(surface: dict[str, Any], entity: Any) -> str:
    """How a collection's entity gets onto its owner: added by the save for a module, declared otherwise."""
    if surface.get("surface_kind") == "module":
        return "the save adds a module-owned collection's entity to the module's primary_entities"
    return f"declare it in {surface['surface_id']!r}.primary_entities"


def _reject_undeclared_entity(
    path: str,
    collection: dict[str, Any],
    surface: dict[str, Any],
    surfaces: dict[str, dict[str, Any]],
    collections: list[dict[str, Any]],
    *,
    reserved: Any,
    facades: set[str],
) -> None:
    """Name the change that gives a collection a declared entity; every option offered saves.

    ``declare_collection_entities`` already added every entity a module owns
    alone, so what reaches here is a design decision: records on a ui_only
    surface, an entity another surface declares or another module's records
    also hold, a differently spelled declared entity, an undeclared entity on a
    non-module surface, or a platform or provider entity. ``reserved`` tells a
    platform identity or selected-provider entity, which no app surface may own.
    """
    surface_id = surface["surface_id"]
    kind = surface.get("surface_kind")
    name, entity = collection.get("name"), collection.get("entity")
    if not isinstance(entity, str) or not entity.strip():
        raise ValueError(f"{path}.entity must name the collection's records; {_entity_home(surface, entity)}")
    platform_entity = reserved(collection)
    declared_elsewhere = any(
        other_id != surface_id and entity in (other.get("primary_entities") or []) for other_id, other in surfaces.items()
    )
    own_entity = (
        f"an app entity of its own ({entity!r} names platform identity or selected-provider state)"
        if platform_entity else "an entity of its own"
    )
    if kind == "ui_only":
        modules = sorted(
            other_id for other_id, other in surfaces.items()
            if other.get("surface_kind") == "module" and other.get("owner") == "app" and other_id not in facades
        )
        move = (
            f"Move {name!r} into the data_contract group of an app module (one of {modules}), with its "
            f"ownership.surface_id set to that module and ownership.surface_kind 'module'"
            + (f" and {own_entity}" if platform_entity or declared_elsewhere else "")
            + "; "
            if modules else ""
        )
        make = (
            f"make {surface_id!r} a module surface (surface_kind module in surface_map and its data_contract "
            f"group) whose records have {own_entity}"
        )
        raise ValueError(
            f"{path} is owned by ui_only surface {surface_id!r}, which holds no durable records. "
            f"{move + make if move else make[0].upper() + make[1:]}; or drop the collection and declare a custom "
            "read on the module that owns its data."
        )
    shared = sorted(
        (str(other.get("name")), str((other.get("ownership") or {}).get("surface_id")))
        for other in collections
        if other is not collection and other.get("entity") == entity
        and (other.get("ownership") or {}).get("surface_id") != surface_id
        and not any(entity in (candidate.get("primary_entities") or []) for candidate in surfaces.values())
    )
    if shared:
        raise ValueError(
            f"{path}.entity {entity!r} is also the entity of {[f'{n} on {o}' for n, o in shared]}, and no surface "
            f"declares it, so no module owns it alone. Give each of these collections an entity of its own; "
            f"{_entity_home(surface, entity)}."
        )
    declared_by = sorted(
        other_id for other_id, other in surfaces.items()
        if other_id != surface_id and entity in (other.get("primary_entities") or [])
    )
    if declared_by:
        holders = [
            other_id for other_id in declared_by
            if surfaces[other_id].get("surface_kind") == "ui_only" or any(
                other.get("entity") == entity and (other.get("ownership") or {}).get("surface_id") == other_id
                for other in collections
            )
        ]
        targets = [other_id for other_id in declared_by if other_id not in holders]
        move = (
            f"Move {name!r} into the data_contract group of {targets[0]!r}, with its ownership.surface_id set "
            f"to {targets[0]!r}, or give it an entity of its own"
            if len(targets) == 1 else "Give it an entity of its own"
        )
        raise ValueError(
            f"{path}.entity {entity!r} is declared by {declared_by}, not by its owner {surface_id!r} "
            f"(primary_entities={surface.get('primary_entities') or []}), and each collection holds its own "
            f"entity's records. {move}; {_entity_home(surface, entity)}."
        )
    spelling = related_entity_name(entity, surface.get("primary_entities"))
    if spelling is not None and any(
        other.get("entity") == spelling and (other.get("ownership") or {}).get("surface_id") == surface_id
        for other in collections
    ):
        spelling = None  # its records already have a collection: the spelling would duplicate it
    if spelling is not None and not platform_entity:
        raise ValueError(
            f"{path}.entity {entity!r} is not one of {surface_id!r}'s primary_entities; valid "
            f"choices={surface.get('primary_entities') or []}. Use the declared spelling {spelling!r}, or give "
            f"{name!r} an entity of its own; {_entity_home(surface, entity)}."
        )
    if platform_entity:
        raise ValueError(
            f"{path}.entity {entity!r} names platform identity or selected-provider state, and {surface_id!r} does "
            f"not declare it. Name the records for what they are: keep only app data in {name!r} under an app "
            f"entity of its own (for example {surface_id.title().replace('_', '')}{entity}), keyed by user_id where "
            f"it describes a user; {_entity_home(surface, entity)}."
        )
    free = [
        choice for choice in surface.get("primary_entities") or []
        if not any(
            other is not collection and other.get("entity") == choice
            and (other.get("ownership") or {}).get("surface_id") == surface_id
            for other in collections
        )
    ]
    raise ValueError(
        f"{path}.entity {entity!r} must be an explicit primary_entities entry on {surface_id!r}; valid "
        f"choices={surface.get('primary_entities') or []}. Declare it in {surface_id!r}.primary_entities"
        + (f", or use one of {free}." if free else "; each collection holds its own entity's records.")
    )


def _compose_reviewed_pack_data(
    data_contract: dict[str, Any], surface_map: dict[str, Any], pack_authorization: PackAuthorization,
) -> dict[str, Any]:
    """Compose exact verified pack data and its module surfaces into the reviewed design."""
    if not pack_authorization.data_contracts:
        return data_contract
    compiled = compile_data_contract(data_contract, pack_data_contracts=list(pack_authorization.data_contracts))
    surfaces = {surface["surface_id"]: surface for surface in surface_map["surfaces"]}
    for contribution in pack_authorization.data_contracts:
        for group in contribution.get("surfaces") or []:
            module_id = group["surface_id"]
            pack_id = pack_authorization.module_packs[module_id]
            surface = surfaces.get(module_id)
            if surface is None:
                surface = {
                    "surface_id": module_id, "label": module_id.replace("_", " ").title(),
                    "surface_kind": "module", "owner": "app", "source_capability_packs": [pack_id],
                    "primary_entities": [], "owned_pages": [], "owned_mutations": [], "custom_reads": [],
                    "events_emitted": [], "workflow_triggers": [], "integrations": [], "notes": None,
                }
                surface_map["surfaces"].append(surface)
                surfaces[module_id] = surface
            if surface.get("surface_kind") != "module" or surface.get("owner") != "app":
                raise ValueError(f"verified pack module {module_id!r} requires an app-owned module surface")
            surface["source_capability_packs"] = list(dict.fromkeys([*(surface.get("source_capability_packs") or []), pack_id]))
            surface["primary_entities"] = list(dict.fromkeys([
                *(surface.get("primary_entities") or []),
                *(collection["entity"] for collection in group.get("collections") or []),
            ]))
    return compiled


def _validate_design_collections(
    data_contract: dict[str, Any], surface_map: dict[str, Any], context_variables: Any = None,
    *, pack_authorization: PackAuthorization | None = None,
) -> list[str]:
    """Resolve explicit entity and row ownership after determined platform normalization.

    Returns the determined field corrections, one message each.
    """
    surfaces = {surface["surface_id"]: surface for surface in surface_map["surfaces"]}
    pack_authorization = pack_authorization or PackAuthorization((), (), {}, {})
    validate_reviewed_pack_data(data_contract, pack_authorization)
    pack_surfaces = {
        surface["surface_id"] for contribution in pack_authorization.data_contracts
        for surface in contribution.get("surfaces") or []
    }
    field_normalizations: list[str] = []
    collections = [
        (group["surface_id"], collection)
        for group in data_contract["surfaces"] for collection in group["collections"]
    ]
    collections.extend(("", collection) for collection in data_contract["shared_collections"])
    # Each owner's collections hold distinct entities: (owner, entity) -> collection name.
    holders: dict[tuple[str, str], str] = {}
    for group_id, collection in collections:
        if not isinstance(collection, dict):
            raise ValueError(f"data_contract collection on {group_id!r} must be an object")
        name = collection.get("name")
        path = f"data_contract collection {name!r}"
        if group_id in pack_surfaces:
            surface = surfaces.get(group_id)
            if surface is None or surface.get("surface_kind") != "module" or surface.get("owner") != "app":
                raise ValueError(f"verified pack collection {name!r} requires its app-owned module surface {group_id!r}")
            validate_collection_ownership(collection, path)
            continue
        ownership = collection.get("ownership") or {}
        surface_id = ownership.get("surface_id")
        surface = surfaces.get(surface_id)
        if surface is None or (group_id and surface_id != group_id):
            raise ValueError(
                f"{path}.ownership.surface_id must match its surface; valid choices={sorted(surfaces)}"
            )
        if ownership.get("surface_kind") != surface.get("surface_kind"):
            raise ValueError(f"{path}.ownership.surface_kind must be {surface['surface_kind']!r}")
        entities = surface.get("primary_entities") or []
        entity = collection.get("entity")
        if entity not in entities:
            reserved, facades = entity_ownership_facts(context_variables)
            _reject_undeclared_entity(
                path, collection, surface, surfaces, [item for _, item in collections if isinstance(item, dict)],
                reserved=reserved, facades=facades,
            )
        holder = holders.setdefault((str(surface_id), str(entity)), str(name))
        if holder != name:
            raise ValueError(
                f"data_contract collections {holder!r} and {name!r} on {surface_id!r} both declare entity "
                f"{entity!r}, but each collection holds the records of its own entity. Give {name!r} an entity "
                f"of its own; {_entity_home(surface, entity)}."
            )
        if collection.get("tenancy") == "app_wide":
            collection.setdefault("owner_field", None)
        validate_collection_ownership(collection, path)
        # Field types, defaults and lookups are decided here, where the design agent can revise them.
        for message in normalize_structured_defaults(collection, path):
            logger.warning(f"DATA_CONTRACT_FIELD_NORMALIZED: {message}")
            field_normalizations.append(message)
        validate_collection_fields(collection, path)
        for message in normalize_search_by(collection, path):
            logger.warning(f"DATA_CONTRACT_FIELD_NORMALIZED: {message}")
            field_normalizations.append(message)
        writes = canonical_write_fields(collection)
        if writes is not None:
            disabled = {canonical_write_action_id(collection["entity"], op) for op in CANONICAL_WRITE_OPERATIONS if op not in writes}
            conflicts = disabled.intersection(surface.get("owned_mutations") or [])
            if conflicts:
                raise ValueError(
                    f"{path}.lifecycle.module_writes disables {sorted(conflicts)} declared in "
                    f"{surface_id}.owned_mutations. Remove those actions or enable their operations with approved input fields."
                )
    # One owner/entity and owner/name must identify one collection across both locations.
    list(iter_data_contract_collections(data_contract))
    for surface in surfaces.values():
        reads = surface.get("custom_reads") or []
        if not isinstance(reads, list) or any(
            not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", action)
            for action in reads
        ):
            raise ValueError(f"surface {surface['surface_id']!r}.custom_reads must be snake_case action ids")
        overlap = set(reads) & set(surface.get("owned_mutations") or [])
        if len(reads) != len(set(reads)) or overlap:
            raise ValueError(f"surface {surface['surface_id']!r}.custom_reads must be unique and distinct from owned_mutations")
    return field_normalizations


def _remember_default_repair(context_variables: Any, error: MissingCreateDefaults) -> None:
    """Remember only omitted inputs. A rejected design is never an approved contract."""
    collection = error.collection
    owner = (collection.get("ownership") or {}).get("surface_id")
    if not owner:
        return
    writes = {w["operation"]: w["fields"] for w in collection["lifecycle"]["module_writes"]}
    entry = {
        "owner": owner, "collection": collection["name"],
        "create": error.fields, "update": sorted(set(error.fields).difference(writes.get("update", []))),
    }
    repairs = detach(context_variables.get("design_docs_default_repairs")) or []
    if entry not in repairs:
        context_variables.set("design_docs_default_repairs", [*repairs, entry])


def _validate_default_repairs(context_variables: Any, data_contract: dict[str, Any]) -> None:
    """An automatic default correction cannot grant new client write access."""
    repairs = detach(context_variables.get("design_docs_default_repairs"))
    if not repairs:
        return
    collections = {(owner, c["name"]): c for owner, _, c in iter_data_contract_collections(data_contract)}
    for repair in repairs:
        owner, name = repair["owner"], repair["collection"]
        collection = collections.get((owner, name))
        if not collection:
            raise ValueError(f"Keep {owner}.{name} when repairing missing defaults")
        writes = canonical_write_fields(collection)
        for operation in ("create", "update"):
            excluded = set(repair[operation])
            if writes is None or excluded.intersection(writes.get(operation, ())):
                raise ValueError(
                    f"{owner}.{name}: keep the explicit module_writes lists. Repair missing defaults "
                    f"on {repair['create']} without adding them to client {operation} inputs."
                )


def _surface_map_yaml_block(surface_map: dict[str, Any]) -> str:
    return str(yaml.safe_dump(
        {"surface_map": surface_map},
        sort_keys=False,
        allow_unicode=False,
        default_flow_style=False,
    )).strip()


def _inject_backend_surface_map(backend_markdown: str, surface_map: dict[str, Any]) -> str:
    doc = str(backend_markdown or "").strip()
    if not doc:
        raise ValueError("backend_markdown must be a non-empty string")

    block = "## Surface Realization Map\n\n```yaml\n" + _surface_map_yaml_block(surface_map) + "\n```"
    # Walk whole fences so a literal example cannot masquerade as an owned
    # section. Older designs also used a third-level heading and bare surfaces.
    heading = re.compile(r" {0,3}#{1,6}[ \t]+Surface Realization Map(?:[ \t]+#+)?", re.I)
    fence = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
    lines = iter(doc.splitlines(keepends=True))
    rendered: list[str] = []
    inserted = False
    after_heading = False
    for line in lines:
        if heading.fullmatch(line.rstrip()):
            if not inserted:
                rendered.append(block + "\n")
                inserted = True
            after_heading = True
            continue
        if after_heading and not line.strip():
            continue
        opening = fence.match(line)
        if opening:
            marker, language = opening.groups()
            candidate = after_heading and language.strip().lower() in {"yaml", "yml", ""}
            example = [line]
            for inner in lines:
                example.append(inner)
                closing = fence.match(inner)
                if closing and closing[1].startswith(marker) and not closing[2].strip():
                    break
                if candidate and (closing or re.match(r" {0,3}#{2,6}\s", inner)):
                    raise ValueError("Unclosed Surface Realization Map fence in backend_markdown")
            else:
                raise ValueError("Unclosed code fence in backend_markdown")
            # A different YAML example may itself contain a nested surfaces key.
            content = (row.strip() for row in example[1:-1])
            first_key = next((row for row in content if row and row != "---" and not row.startswith("#")), "")
            if not candidate or not re.match(r"(?:surface_map|surfaces)\s*:", first_key):
                rendered.extend(example)
        else:
            rendered.append(line)
        after_heading = False
    return "".join(rendered).rstrip() if inserted else doc + "\n\n" + block


def _canonical_experience_spec(raw: Any, *, surface_map: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalise the typed ExperienceSpec from the bundle.

    Returns the canonical dict ready to be stored in the experience_spec extra_field
    and set on context_variables.
    """
    if not isinstance(raw, dict):
        raise ValueError("experience_spec must be an object")
    navigation_model = str(raw.get("navigation_model") or "").strip()
    if not navigation_model:
        raise ValueError("experience_spec.navigation_model must be non-empty")
    brand_direction = str(raw.get("brand_direction") or "").strip()
    pages = raw.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ValueError("experience_spec.pages must be a non-empty list")
    for idx, page in enumerate(pages):
        if not isinstance(page, dict):
            raise ValueError(f"experience_spec.pages[{idx}] must be an object")
        if not page.get("name") or not page.get("route"):
            raise ValueError(f"experience_spec.pages[{idx}] requires name and route")
        ui_surface = page.get("ui_surface")
        if ui_surface not in {"declarative_page", "custom_react_page"}:
            raise ValueError(
                f"experience_spec.pages[{idx}].ui_surface must explicitly be "
                "declarative_page or custom_react_page; choose the rendering contract "
                "that preserves the requested interaction."
            )
        sections = page.get("sections")
        if not isinstance(sections, list):
            raise ValueError(f"experience_spec.pages[{idx}].sections must be a list")
        if ui_surface == "declarative_page" and not sections:
            raise ValueError(f"experience_spec.pages[{idx}].sections must be a non-empty list")
        for sidx, section in enumerate(sections):
            if not isinstance(section, dict):
                raise ValueError(f"experience_spec.pages[{idx}].sections[{sidx}] must be an object")
            if not section.get("primitive") or not section.get("intent"):
                raise ValueError(
                    f"experience_spec.pages[{idx}].sections[{sidx}] requires primitive and intent"
                )
    return {
        "navigation_model": navigation_model,
        "brand_direction": brand_direction,
        "pages": pages,
    }


async def _plan_review_checks_page_files(context_variables: Any) -> bool:
    """Whether app plan review will hold this design's pages to distinct files.

    validate_plan_coverage skips page files for a brownfield build and for a
    revision of an accepted app (revision_baseline_required), whose pages keep
    the files they already have. AppGenerator settles the second only in
    hydrate_revision_files: a design revision whose design has no
    implementation yet is a first generation, planned like a new app.
    DesignDocs runs before that hydration, so it asks the same question.
    """
    if _cv_get(context_variables, "brownfield_build_path"):
        return False
    if not revision_baseline_required(context_variables):
        return True
    return (
        context_variables.get("workflow_sequence") == "design_revision"
        and await design_revision_source(context_variables) is None
    )


async def _validate_distinct_page_files(experience_spec: dict[str, Any], context_variables: Any) -> None:
    """Every approved page needs its own page file.

    App planning must keep each approved route, so two routes that materialize
    to one file leave it no valid plan (mozaiks#1198 run 50: /shifts and
    /manage/shifts). Routes are chosen here, where they can still change. Run
    it on the pages left after ownership normalization, which removes
    platform-owned pages.
    """
    collisions = page_path_collisions(experience_spec["pages"])
    if collisions and await _plan_review_checks_page_files(context_variables):
        raise ValueError(
            "experience_spec pages must materialize to distinct page files: "
            f"{describe_page_path_collisions(collisions)}. A page file is named from the last "
            "segment of its route, so give each of these pages a distinct last segment and use "
            "that route everywhere the design names the page."
        )


def _validate_app_button_writes(
    experience_spec: dict[str, Any], surface_map: dict[str, Any], data_contract: dict[str, Any], pack_modules: set[str],
) -> None:
    """Keep app-owned write controls executable after ownership and facade corrections."""
    writes = {
        (surface["surface_id"], action)
        for surface in surface_map["surfaces"]
        if surface.get("surface_kind") == "module" and surface.get("owner") == "app" and surface["surface_id"] not in pack_modules
        for action in (*(surface.get("owned_mutations") or []), *canonical_write_actions_for_surface(surface, data_contract))
    }
    for page in experience_spec["pages"]:
        if page["ui_surface"] != "declarative_page":
            continue
        for section in page.get("sections") or []:
            if section["primitive"] != "ActionButton":
                continue
            try:
                hint = json.loads(section.get("config_hint") or "{}")
            except (TypeError, ValueError):
                continue
            ref = hint.get("data_source") if isinstance(hint, dict) else None
            if (isinstance(ref, dict) and isinstance(ref.get("module_id"), str) and isinstance(ref.get("action_id"), str)
                    and (ref["module_id"], ref["action_id"]) in writes):
                raise ValueError(
                    f"{page['route']} section {section.get('id')!r}: put each ActionButton module write in "
                    "actions[] with a label, action_type and its own data_source containing module_id and action_id."
                )


def _materialize_facade_pages(
    experience_spec: dict[str, Any],
    surface_map: dict[str, Any],
    *,
    pack_id: str,
    contract: dict[str, Any],
) -> set[str]:
    """Project pack-owned page intent before the design inventory is persisted.

    ExperienceSpec requires sections. A header carries the declared identity and
    actions without redesigning the pack UI; AppGenerator's assembly applies the
    pack's full page templates after page_bundle generation.
    """
    pages = experience_spec["pages"]
    surfaces = surface_map["surfaces"]
    required_routes: set[str] = set()
    for facade in contract["facades"]:
        module_id = facade["module_id"]
        owners = [surface for surface in surfaces if surface.get("surface_id") == module_id]
        if len(owners) > 1:
            raise ValueError(f"surface_map must declare facade {module_id!r} at most once.")
        if owners:
            owner = owners[0]
        else:
            owner = {
                "surface_id": module_id,
                "label": module_id.replace("_", " ").title(),
                "surface_kind": "module",
                "owner": "app",
                "source_capability_packs": [pack_id],
                "primary_entities": [],
                "owned_pages": [],
                "owned_mutations": list(dict.fromkeys(
                    action for page in facade["pages"] for action in page["primary_actions"]
                )),
                "integrations": [facade["provider_module"]],
                "notes": "App-owned facade; provider records and usage ledgers remain provider/runtime-owned.",
            }
            surfaces.append(owner)
        owner.update(surface_kind="module", owner="app")
        owner["source_capability_packs"] = list(dict.fromkeys([
            *(owner.get("source_capability_packs") or []), pack_id,
        ]))
        for declared_page in facade["pages"]:
            route = declared_page["route"]
            required_routes.add(route)
            matches = [page for page in pages if page["route"] == route]
            if len(matches) > 1:
                raise ValueError(f"Monetization page {route} must appear exactly once in experience_spec.pages.")
            name = matches[0]["name"] if matches else declared_page["name"]
            conflicting_routes = [page["route"] for page in pages if page["name"] == name and page["route"] != route]
            if conflicting_routes:
                raise ValueError(
                    f"Facade page {name!r} requires route {route}; rename the app-owned "
                    f"pages on {conflicting_routes} so surface_map ownership is unambiguous."
                )
            if matches:
                page = matches[0]
            else:
                intent = f"Use {module_id} for {', '.join(declared_page['primary_actions'])}."
                page = {
                    "name": name,
                    "route": route,
                    "ui_surface": "declarative_page",
                    "layout": "full-width",
                    "intent": intent,
                    "sections": [{
                        "id": "page-header",
                        "primitive": "PageHeader",
                        "intent": intent,
                        "config_hint": json.dumps({"title": name}),
                    }],
                }
                pages.append(page)
            # Ownership follows the facade contract even when the model already
            # designed this route under a different page name or surface.
            name = page["name"]
            for surface in surfaces:
                owned_pages = surface.get("owned_pages") or []
                if name in owned_pages:
                    surface["owned_pages"] = [owned for owned in owned_pages if owned != name]
            owner["owned_pages"] = [*(owner.get("owned_pages") or []), name]
    return required_routes


def _complete_monetization_pages(
    experience_spec: dict[str, Any],
    surface_map: dict[str, Any],
    context_variables: Any,
) -> None:
    """Materialize declared facades; require design only for app-owned pricing."""
    if _cv_get(context_variables, "brownfield_build_path"):
        return
    enabled = _cv_get(context_variables, "monetization_enabled")
    pages = experience_spec["pages"]
    if enabled is not True:
        if enabled is False and any(page["route"] == "/pricing" for page in pages):
            raise ValueError(
                "monetization_enabled is false: remove the /pricing monetization page "
                "and its surface ownership from this free app's design."
            )
        return

    required_routes = {"/pricing"}
    contract = selected_subscription_contract(context_variables)
    if contract is not None:
        required_routes.update(_materialize_facade_pages(
            experience_spec, surface_map, pack_id=contract["contract_id"], contract=contract,
        ))

    missing = required_routes - {page["route"] for page in pages}
    if missing:
        raise ValueError(
            f"Monetized design is missing required pages {sorted(missing)}. "
            "Design them in experience_spec.pages and the frontend document, and "
            "assign each one primary surface_map owner before saving. Subscription "
            "design and app planning must preserve this approved page inventory."
        )
    for route in sorted(required_routes):
        matches = [page for page in pages if page["route"] == route]
        if len(matches) != 1:
            raise ValueError(f"Monetization page {route} must appear exactly once in experience_spec.pages.")
        name = matches[0]["name"]
        owners = [
            surface for surface in surface_map["surfaces"]
            if name in (surface.get("owned_pages") or [])
        ]
        if len(owners) != 1:
            raise ValueError(
                f"Monetization page {name!r} ({route}) requires exactly one primary "
                "surface_map owner whose owned_pages includes the page name."
            )


def _experience_spec_to_yaml(
    experience_spec: dict[str, Any], surface_map: dict[str, Any], ownership_normalizations: list | None = None,
) -> str:
    """Generate a human-readable YAML representation of the typed ExperienceSpec.

    This is stored as the `content` field in DesignDocuments so that agents that
    read the ui_schema doc as a string (AgentGenerator, AppSchemaAgent) still get
    valid YAML.
    """
    doc: dict[str, Any] = {
        "experience": {
            "navigation_model": experience_spec.get("navigation_model", ""),
            "brand_direction": experience_spec.get("brand_direction", ""),
        },
        "surface_map": surface_map,
        "pages": experience_spec.get("pages", []),
    }
    content = str(yaml.safe_dump(
        doc,
        sort_keys=False,
        allow_unicode=False,
        default_flow_style=False,
    )).strip() + "\n"
    if ownership_normalizations:
        content += yaml.safe_dump({"ownership_normalizations": ownership_normalizations}, sort_keys=False)
    return content


def verified_design_summary(output: BuildRecord, *, user_id: str, build_id: str) -> dict[str, Any]:
    summary = verified_summary_payload(output)
    surface_map, experience = summary.get("surface_map"), summary.get("experience_spec")
    if (not isinstance(surface_map, dict) or not isinstance(experience, dict)
            or not output.source_chat_id or output.source_workflow != "DesignDocs"):
        raise ValueError("Saved design is missing the source or the reviewed design surfaces")
    review = summary.get("access_policy_review") or {}
    if (review.get("build_id") != build_id or review.get("target_app_id") != output.app_id
            or review.get("status") not in {"approved", "not_required"}
            or review.get("status") == "approved" and review.get("reviewed_by") != user_id):
        raise ValueError("The saved design review does not belong to this build and owner")
    return summary


def verify_generator_design_inputs(context: Any, output: BuildRecord, *, user_id: str, build_id: str) -> None:
    """Verify the generator's loaded design against its reviewed artifact."""
    summary = verified_design_summary(output, user_id=user_id, build_id=build_id)
    surface_map = summary["surface_map"]
    ui_spec = _experience_spec_to_yaml(summary["experience_spec"], surface_map, summary.get("ownership_normalizations"))
    if (context.get("backend_design_document") != summary["backend_markdown"]
            or context.get("experience_spec_document") != ui_spec
            or detach(context.get("design_surface_map")) != surface_map):
        raise ValueError("The design presented to the generator differs from its pinned input")


async def verify_design_projections(output: BuildRecord, *, user_id: str, build_id: str) -> None:
    """Check the target's DesignDocuments against this completed DesignDocs output at retry admission."""
    summary = verified_design_summary(output, user_id=user_id, build_id=build_id)
    surface_map, experience = summary["surface_map"], summary["experience_spec"]
    expected: dict[str, dict[str, Any]] = {
        DesignDocKinds.FRONTEND: {"content": summary.get("frontend_markdown")},
        DesignDocKinds.DATABASE: {"content": summary.get("database_markdown")},
        DesignDocKinds.BACKEND: {"content": summary.get("backend_markdown"), "surface_map": surface_map,
                                 "access_policy": summary.get("access_policy"),
                                 "access_policy_review": summary.get("access_policy_review")},
        DesignDocKinds.UI_SCHEMA: {
            "content": _experience_spec_to_yaml(experience, surface_map, summary.get("ownership_normalizations", [])),
            "experience_spec": experience, "surface_map": surface_map,
        },
    }
    docs = await BuilderArtifactStore().list_design_docs(app_id=output.app_id)
    indexed = {doc["kind"]: doc for doc in docs}
    for kind, fields in expected.items():
        doc = indexed.get(kind, {})
        if (not fields["content"] or doc.get("status") != "succeeded" or doc.get("user_id") != user_id
                or doc.get("source") != {"workflow": output.source_workflow, "chat_id": output.source_chat_id}
                or any(doc.get(key) != value for key, value in fields.items())):
            raise ValueError(f"The {kind} design input no longer matches the saved design for this stage")


async def save_design_doc(
    *,
    kind: str,
    stage: str,
    content: str,
    context_variables: Any = None,
) -> dict[str, Any]:
    app_id = require_build_binding(context_variables).target_app_id
    chat_id = _cv_get(context_variables, "chat_id")
    user_id = _cv_get(context_variables, "user_id")

    if not app_id or not isinstance(app_id, str):
        return {"ok": False, "reason": "missing_app_id"}

    normalized_kind = _normalize_kind(kind)
    if not normalized_kind:
        return {"ok": False, "reason": "invalid_kind"}

    if not isinstance(content, str) or not content.strip():
        return {"ok": False, "reason": "empty_content"}

    pm = AG2PersistenceManager()
    store = BuilderArtifactStore(pm=pm)
    normalized_stage = str(stage or "draft")

    if normalized_kind == _FIRST_DOC:
        await _mark_design_docs_status(
            store=store,
            app_id=app_id,
            user_id=str(user_id) if user_id else None,
            stage=normalized_stage,
            status="running",
        )

    await _upsert_design_doc(
        store=store,
        app_id=app_id,
        user_id=str(user_id) if user_id else None,
        kind=normalized_kind,
        stage=normalized_stage,
        content=content,
        source_workflow="DesignDocs",
        source_chat_id=str(chat_id) if chat_id else None,
    )

    if normalized_kind == _LAST_DOC:
        await _mark_design_docs_status(
            store=store,
            app_id=app_id,
            user_id=str(user_id) if user_id else None,
            stage=normalized_stage,
            status="succeeded",
        )

    return {
        "ok": True,
        "app_id": app_id,
        "kind": normalized_kind,
        "stage": normalized_stage,
        "len": len(content),
    }


async def save_design_docs_bundle(
    *,
    context_variables: Any = None,
) -> dict[str, Any]:
    binding = require_build_binding(context_variables)
    app_id = binding.target_app_id
    chat_id = _cv_get(context_variables, "chat_id")
    user_id = _cv_get(context_variables, "user_id")
    artifact_version_id = _cv_get(context_variables, "artifact_version_id")
    build_id = binding.build_id
    revision_scope = _cv_get(context_variables, "revision_scope")
    build_mode = "revision" if binding.phase == "refinement" else "genesis"

    concept_id = _cv_get(context_variables, "concept_artifact_version_id")
    if stock_export(context_variables) and not concept_id:
        raise ValueError("DesignDocs requires the approved concept pin")
    try:
        document_baseline = document_revision_baseline(context_variables)
        # Studio relays the selected design's concept into a new refinement run.
        # Only its admitted snapshot can establish that cross-build reference.
        if (document_baseline is not None and concept_id is not None
                and concept_id != document_baseline.inputs["concept"].id):
            raise ValueError("Concept pin differs from the selected design's input")
    except ValueError as err:
        return _refused(context_variables, "invalid_document_baseline", str(err), outcome="blocked")

    if concept_id and document_baseline is None:
        from factory_app.workflows._shared.rebuild_provenance import approved_concept
        from mozaiksai.core.artifacts import get_artifact_store

        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("DesignDocs requires the approved concept owner")
        _, approved = await approved_concept(get_artifact_store().get_build_record, binding, user_id, concept_id)
        projection = await BuilderArtifactStore().get_concept(app_id=app_id)
        if (not projection or projection.get("review_id") != approved["review_id"]
                or projection.get("reviewed_by") != user_id or projection.get("status") != "approved"
                or projection.get("ConceptOverview") != approved.get("concept_overview")
                or concept_build_input(projection["Blueprint"]) != detach(_cv_get(context_variables, "concept_blueprint"))):
            raise ValueError("DesignDocs concept projection differs from the reviewed input")

    if not app_id or not isinstance(app_id, str):
        # Nothing the agent writes can bind a target app, so this is terminal.
        return _refused(
            context_variables,
            "missing_app_id",
            "No target app is bound to this run.",
            outcome="blocked",
        )

    bundle = _extract_bundle(context_variables)
    if not isinstance(bundle, dict):
        return _refused(
            context_variables,
            "missing_design_docs_bundle",
            "No DesignDocsBundle was produced for this turn.",
        )

    try:
        selection = detach(context_variables.get("pack_selection"))
        if not isinstance(selection, list):
            raise ValueError("Call select_capability_packs before saving the design; [] explicitly selects none")
        pack_authorization = verified_pack_authorization(context_variables, selection=selection)
        from factory_app.workflows._shared.pack_selection import (
            design_assignment_error,
            subscription_assignment_writers,
        )

        assignment_error = design_assignment_error(context_variables, subscription_assignment_writers(context_variables))
        if assignment_error:
            return _refused(context_variables, "pack_assignment_mismatch", assignment_error, outcome="reselect")
        frontend_markdown = str(bundle.get("frontend_markdown") or "").strip()
        backend_markdown = str(bundle.get("backend_markdown") or "").strip()
        database_markdown = str(bundle.get("database_markdown") or "").strip()
        surface_map = _canonical_surface_map(bundle.get("surface_map"))
        realized_surfaces = _realize_undeclared_workflow_surfaces(
            surface_map,
            bundle.get("data_contract"),
            document_baseline.context["concept_blueprint"] if document_baseline else _cv_get(context_variables, "concept_blueprint"),
        )
        experience_spec = _canonical_experience_spec(
            bundle.get("experience_spec"),
            surface_map=surface_map,
        )
        if binding.phase == "genesis":
            _complete_monetization_pages(experience_spec, surface_map, context_variables)
        authored_data = bundle.get("data_contract")
        if authored_data == "selected_pack_data":
            if not any(
                group.get("collections") for pack in pack_authorization.data_contracts
                for group in pack.get("surfaces") or []
            ):
                raise ValueError("selected_pack_data requires a verified selected pack that contributes collections")
            authored_data = {"surfaces": []}
        data_contract = _canonical_data_contract(
            authored_data,
            app_id=app_id,
            artifact_version_id=str(artifact_version_id) if artifact_version_id else None,
            surface_map=surface_map,
            allow_empty=bool(selection),
        )
        declared_entities = declare_collection_entities(
            surface_map,
            context_variables=context_variables,
            data_contract=data_contract,
        )
        ownership_normalizations = realized_surfaces + declared_entities + normalize_surface_ownership(
            surface_map,
            context_variables=context_variables,
            data_contract=data_contract,
            experience_spec=experience_spec,
        )
        await _validate_distinct_page_files(experience_spec, context_variables)
        data_contract = _compose_reviewed_pack_data(data_contract, surface_map, pack_authorization)
        if not data_contract["surfaces"]:
            raise ValueError("data_contract.surfaces must be a non-empty list")
        ownership_normalizations += _mirror_collection_kinds(data_contract, surface_map)
        _drop_canonical_custom_reads(ownership_normalizations, surface_map, data_contract)
        field_normalizations = _validate_design_collections(
            data_contract, surface_map, context_variables, pack_authorization=pack_authorization,
        )
        _validate_default_repairs(context_variables, data_contract)
        await validate_implicit_revision_writes(context_variables, data_contract, set(pack_authorization.module_packs))
        access_policy = validate_access_policy(
            bundle.get("access_policy"), data_contract=data_contract, design_surface_map=surface_map,
            pack_authorization=pack_authorization,
        )
        # A revision can retain app-authored fixtures instead of rendering the stock recipe.
        if binding.phase == "genesis" and pack_authorization.module_packs:
            roles = compiled_role_grants(access_policy, data_contract=data_contract, pack_authorization=pack_authorization)
            validate_pack_smoke_roles(
                context_variables, module_packs=pack_authorization.module_packs, actions=pack_authorization.actions,
                grants={role["id"]: set(role["permissions"]) for role in roles},
            )
        validate_design_page_roles(experience_spec, access_policy)
        _validate_app_button_writes(experience_spec, surface_map, data_contract, set(pack_authorization.module_packs))
        validate_page_inputs(surface_map, experience_spec, data_contract)
        if not frontend_markdown or not backend_markdown or not database_markdown:
            raise ValueError("DesignDocsBundle must include all three Markdown documents")
        normalization_messages = [
            f"DESIGN_OWNERSHIP_NORMALIZED surface={entry['surface_id']} owner={entry['owner']} "
            f"removed=[{','.join(entry['removed_collections'])}]"
            + (
                f" surface_kind={entry['realized_surface_kind']['from']}->{entry['realized_surface_kind']['to']}"
                if entry.get("realized_surface_kind") else ""
            )
            + "".join(
                f" {key}=[{','.join(entry[key])}]"
                for key in (
                    "added_entities", "module_written_collections", "mirrored_collection_kinds",
                    "removed_mutations", "removed_reads", "removed_events",
                ) if entry.get(key)
            )
            + "".join(
                f" mapped={item['from']}->{item['to']}" for item in entry.get("mapped_actions", [])
            )
            + (
                " released_pages=["
                + ",".join(f"{page['name']}->{'|'.join(page['owners'])}" for page in entry["released_pages"])
                + "]"
                if entry.get("released_pages") else ""
            )
            + (
                " removed_pages=["
                + ",".join(
                    f"{page['name']}@{page['route']}"
                    + (f"->admin:{page['builtin_panel']}" if page.get("builtin_panel") else "")
                    for page in entry["removed_pages"]
                )
                + "]"
                if entry.get("removed_pages") else ""
            )
            + (
                " removed_navigation=["
                + ",".join(
                    f"{item['page']}/{item['section']}:{item['route']}({item['removed']})"
                    for item in entry["removed_navigation"]
                )
                + "]"
                if entry.get("removed_navigation") else ""
            )
            + (
                " redirected=["
                + ",".join(
                    f"{item['page']}/{item['section']}:{item['from']}->{item['to']}"
                    for item in entry["redirected_navigation"]
                )
                + "]"
                if entry.get("redirected_navigation") else ""
            )
            + "".join(
                f" split={split['name']}->{split['target_surface_id']}/{split['target_collection']}"
                f" retained=[{','.join(split['retained_fields'])}]"
                f" stripped=[{','.join(split['removed_fields'])}]"
                for split in entry.get("split_collections", [])
            )
            + "".join(
                f" rebound={item['page']}/{item['section']}:{item['from']}->{item['to']}"
                for item in entry.get("rebound_sections", [])
            )
            + "".join(
                f" removed_section={item['page']}/{item['section']}:{item['binding']}"
                for item in entry.get("removed_sections", [])
            )
            for entry in ownership_normalizations
        ]
        if normalization_messages:
            notice = (
                "\n\n## Ownership normalizations\n\n"
                "These corrections supersede conflicting ownership or storage claims in the design prose. "
                "The saved surface_map, data_contract, and experience_spec are authoritative: app-owned "
                "pages are preserved, pages duplicating the platform's sign-in are removed because the "
                "auth contract already serves them, and pages listing platform user accounts are removed "
                "(with any navigation to them) because the platform administers users itself."
                + "".join(
                    clause for key, clause in (
                        ("mapped_actions", " A provider action maps to the facade action that serves it."),
                        ("released_pages", " A page an app-owned surface also owns stays the app's."),
                        ("realized_surface_kind", " An AI workflow surface the concept never asked for is "
                                                  "realized as a module or ui_only surface."),
                        ("added_entities", " A module lists the entities of the collections it owns."),
                    )
                    if any(entry.get(key) for entry in ownership_normalizations)
                )
                + "\n\n"
                + "\n".join(f"- `{message}`" for message in normalization_messages)
            )
            frontend_markdown += notice
            backend_markdown += notice
            database_markdown += notice
        if field_normalizations:
            database_markdown += (
                "\n\n## Data contract field normalizations\n\n"
                "These determined default corrections supersede the field defaults in the design prose; the "
                "saved data_contract is authoritative.\n\n"
                + "\n".join(f"- `{message}`" for message in field_normalizations)
            )
        backend_markdown = _inject_backend_surface_map(backend_markdown, surface_map)
        backend_markdown += "\n\n## App role permissions\n\n```yaml\n" + yaml.safe_dump(
            {"access_policy": access_policy}, sort_keys=False,
        ) + "```\n"
        # Generate human-readable YAML for agents that consume ui_schema as a string
        ui_schema_content = _experience_spec_to_yaml(experience_spec, surface_map, ownership_normalizations)
    except MissingPackSmokeRole as err:
        feedback = (
            f"Required pack check cannot run: {err}. Reselect only packs supplying requested actions. "
            "Omit unrelated packs and keep app-owned behavior. Retain a required pack only when the "
            "requested access model supports its actions. Never add privileges to satisfy a test."
        )
        return _refused(context_variables, "pack_role_mismatch", feedback, outcome="reselect")
    except Exception as err:
        # DataContractLoadError retains the typed collection error as its cause.
        cause = err.__cause__ or err
        if isinstance(cause, MissingCreateDefaults):
            _remember_default_repair(context_variables, cause)
        return _refused(context_variables, "invalid_design_docs_bundle", str(err))

    try:
        access_policy_review = await _review_access_policy(
            access_policy, experience_spec=experience_spec, surface_map=surface_map, binding=binding,
            context_variables=context_variables, pack_authorization=pack_authorization, data_contract=data_contract,
        )
        if access_policy_review["status"] == "approve":
            if detach(context_variables.get("pack_selection")) != selection:
                raise ValueError("Pack selection changed during owner review; renew DesignDocs review")
            verified_pack_authorization(context_variables, selection=selection)
        elif access_policy_review["status"] == "request_changes":
            context_variables.set("design_docs_review_requested_changes", True)
            context_variables.set("design_docs_owner_feedback", access_policy_review["rationale"])
        if context_variables.get("design_docs_default_repairs"):
            context_variables.set("design_docs_default_repairs", [])
    except Exception as err:
        return _refused(context_variables, "access_policy_review_failed", str(err), outcome="blocked")
    if access_policy_review["status"] == "request_changes":
        return _refused(
            context_variables, "access_policy_changes_requested",
            access_policy_review["rationale"] or "Revise the proposed role permissions before requesting review again.",
            outcome="review_changes",
        )
    if access_policy_review["status"] == "cancel":
        return _refused(context_variables, "access_policy_review_cancelled", "Role permission review was cancelled.", outcome="blocked")
    if access_policy_review["status"] == "approve":
        access_policy_review["status"] = "approved"

    pm = AG2PersistenceManager()
    store = BuilderArtifactStore(pm=pm)
    normalized_stage = "draft"

    await _mark_design_docs_status(
        store=store,
        app_id=app_id,
        user_id=str(user_id) if user_id else None,
        stage=normalized_stage,
        status="running",
    )

    docs: tuple[tuple[str, str, dict[str, Any] | None], ...] = (
        (DesignDocKinds.FRONTEND, frontend_markdown, None),
        (DesignDocKinds.BACKEND, backend_markdown, {
            "surface_map": surface_map, "access_policy": access_policy, "access_policy_review": access_policy_review,
        }),
        (DesignDocKinds.DATABASE, database_markdown, None),
        # Store human-readable YAML as content; typed ExperienceSpec in extra_fields
        # so AppPlanAgent can load it as a structured object via the experience_spec field.
        (DesignDocKinds.UI_SCHEMA, ui_schema_content, {"surface_map": surface_map, "experience_spec": experience_spec}),
    )

    for kind, content, extra_fields in docs:
        if ownership_normalizations:
            extra_fields = {**(extra_fields or {}), "ownership_normalizations": ownership_normalizations}
        if field_normalizations and kind == DesignDocKinds.DATABASE:
            extra_fields = {**(extra_fields or {}), "field_normalizations": field_normalizations}
        await _upsert_design_doc(
            store=store,
            app_id=app_id,
            user_id=str(user_id) if user_id else None,
            kind=kind,
            stage=normalized_stage,
            content=content,
            source_workflow="DesignDocs",
            source_chat_id=str(chat_id) if chat_id else None,
            extra_fields=extra_fields,
        )

    await store.save_data_contract(
        app_id=app_id,
        build_id=str(build_id or chat_id or "design-docs"),
        artifact_version_id=str(artifact_version_id) if artifact_version_id else None,
        change_class=str(revision_scope) if revision_scope else None,
        data_contract=data_contract,
        user_id=str(user_id) if user_id else None,
        source_workflow="DesignDocs",
        source_chat_id=str(chat_id) if chat_id else None,
    )

    inputs = document_baseline.document.canonical_inputs_version if document_baseline else (
        {"concept": concept_id} if concept_id else None
    )
    design_record = await persist_summary_artifact(
        build_binding=binding if concept_id else None,
        app_id=app_id,
        artifact_kind="design_docs",
        artifact_key="design_docs",
        summary_payload={
            "frontend_markdown": frontend_markdown,
            "backend_markdown": backend_markdown,
            "database_markdown": database_markdown,
            "experience_spec": experience_spec,
            "surface_map": surface_map,
            "data_contract": data_contract,
            "access_policy": access_policy,
            "access_policy_review": access_policy_review,
            "ownership_normalizations": ownership_normalizations,
            **({"field_normalizations": field_normalizations} if field_normalizations else {}),
        },
        source_workflow="DesignDocs",
        source_chat_id=str(chat_id) if chat_id else None,
        author_user_id=str(user_id) if user_id else None,
        revision_mode=str(build_mode or "").strip().lower() == "revision",
        parent_version_id=document_baseline.document.id if document_baseline else None,
        canonical_inputs_version=inputs,
        input_artifact_kinds=() if inputs is not None else ("concept",),
    )
    if isinstance(context_variables, dict):
        context_variables["design_docs_artifact_version_id"] = design_record.id
    else:
        context_variables.set("design_docs_artifact_version_id", design_record.id)

    await _mark_design_docs_status(
        store=store,
        app_id=app_id,
        user_id=str(user_id) if user_id else None,
        stage=normalized_stage,
        status="succeeded",
    )

    _cv_set(context_variables, "frontend_design_document", frontend_markdown)
    _cv_set(context_variables, "backend_design_document", backend_markdown)
    _cv_set(context_variables, "database_design_document", database_markdown)
    # Human-readable YAML for agents that consume ui_schema as a string (AgentGenerator, AppSchemaAgent)
    _cv_set(context_variables, "ui_design_document", ui_schema_content)
    _cv_set(context_variables, "experience_spec_document", ui_schema_content)
    # Typed object for AppPlanAgent — authoritative structured page specification
    _cv_set(context_variables, "experience_spec", experience_spec)
    _cv_set(context_variables, "design_surface_map", surface_map)
    _cv_set(context_variables, "data_contract", data_contract)
    _cv_set(context_variables, "access_policy", access_policy)
    if access_policy_review["status"] == "approved" and context_variables.get("design_docs_review_requested_changes"):
        context_variables.set("design_docs_review_requested_changes", False)
        context_variables.set("design_docs_owner_feedback", "")
    for message in normalization_messages:
        logger.info(message)

    return {
        "ok": True,
        "app_id": app_id,
        "stage": normalized_stage,
        "kinds": list(_DOC_KINDS),
        "outcome": "saved",
        "surface_count": len(surface_map.get("surfaces", [])),
        "page_count": len(experience_spec.get("pages", [])),
        "data_surface_count": len(data_contract.get("surfaces", [])),
    }

