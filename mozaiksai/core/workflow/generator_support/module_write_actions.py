"""Construct canonical writes and typed record shapes from approved entity ownership.

For module-action collections, render only the approved canonical operations,
``backend/schemas.py`` and the handler, service and repository functions
that implement those operations. The data contract decides the record
id field, the stamped timestamps and the writable fields; the runtime scopes
and stamps ownership. ServiceAgent owns custom actions and optional write hooks.
"""
from __future__ import annotations

import ast
import copy
import logging
import re
from collections.abc import Mapping
from typing import Any

import yaml

from mozaiksai.core.runtime.app.module_loader import (
    CANONICAL_EVENT_PREFIXES,
    ModuleDefinition,
    is_handler_method_name,
    validate_collection_write_actions,
)
from mozaiksai.core.runtime.app.paths import APP_AUTH_CONFIG_PATH, normalize_app_path
from mozaiksai.core.runtime.app.result_schema import result_object_schema
from mozaiksai.core.runtime.persistence.collection_writes import (
    EXPECTED_UPDATED_AT,
    SCOPE_FIELDS,
    approved_write_request,
    canonical_write_fields,
    canonical_write_input_schema,
    checked_version_target,
    version_identity,
    versioned_record_target,
)
from mozaiksai.core.semantics.closed_contract_schema import import_closed_contract_schema
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import (
    _FILE_ENTRY_LANES,
    _materialize_schema_contract,
    _unwrap_output_envelope,
    auth_required_from_strategy,
    data_contract_requires_auth,
    extract_code_file_map_from_payload,
    extract_deleted_file_paths_from_payload,
)
from mozaiksai.core.workflow.generator_support.data_contract_fields import (
    DATE_FIELD_TYPES,
    STRUCTURED_FIELD_TYPES,
    is_managed_timestamp,
    parse_default,
    record_id_field,
    validate_collection_fields,
)
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    CANONICAL_WRITE_EVENT_VERBS,
    CANONICAL_WRITE_OPERATIONS,
    authored_module_actions,
    canonical_read_action_id,
    canonical_write_action_id,
    canonical_write_event_aliases,
    canonical_write_event_for,
    canonical_write_event_type,
    canonical_write_operations,
    collection_has_canonical_writes,
    entity_identifier,
    unapproved_module_actions_error,
)
from mozaiksai.core.workflow.generator_support.module_authored_code import (
    RECORD_PRECONDITION_HINT,
    action_input_keys,
    canonical_handler_class,
    parse_rendered_python,
    prune_repository,
    reads_record_precondition,
    reconcile_emit_literals,
    service_entrypoints,
    source_lines,
)
from mozaiksai.core.workflow.generator_support.module_read_actions import (
    _owned_collections,
    _property,
    _replace_functions,
    close_module_read_actions,
)
from mozaiksai.core.workflow.generator_support.module_read_grants import (
    close_read_grant_events,
    reviewed_read_grant_actions,
)
from mozaiksai.resources import resolve_factory_app_root

logger = logging.getLogger(__name__)

# Canonical logical types map to one closed request type and one Python annotation.
# Structured types have no closed request representation; canonical writes
# leave them to defaults, hooks and custom mutations.
_FIELD_TYPES: dict[str, tuple[str | None, str]] = {
    "string": ("string", "str"), "boolean": ("boolean", "bool"), "integer": ("integer", "int"),
    "number": ("number", "float"), "date": ("string", "datetime"), "datetime": ("string", "datetime"),
    "object": (None, "dict[str, Any]"), "array": (None, "list[Any]"),
}
_RESTRICTED_SURFACES = frozenset({"internal", "admin_internal"})
_ANONYMOUS_SURFACES = frozenset({"public", "public_readonly"})
_AUTHORED_ACCESS_KEYS = frozenset({"handler_method", "input_schema", "output_schema", "permissions", "api_surface"})
_HOOK_SIGNATURES: dict[str, tuple[str, ...]] = {
    "before_create": ("ctx", "values"), "after_create": ("ctx", "record"),
    "before_update": ("ctx", "record", "changes"), "after_update": ("ctx", "record", "changes"),
    "before_delete": ("ctx", "record"), "after_delete": ("ctx", "record"),
}
_HOOK_NAME = re.compile(r"^(before|after)_(create|update|delete)_([A-Za-z0-9_]+)$")
_COMPANION_PATHS = {"reactions_yaml": "contracts/reactions.yaml", "notifications_yaml": "contracts/notifications.yaml"}


def _pascal(identifier: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in identifier.split("_") if part)


def collection_record_shape(module_id: str, collection: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve every code-owned decision about one collection's records.

    DesignDocs validates field types, defaults and lookups at save; the checks
    run again here only as a backstop for recorded or hand-built contracts.
    """
    name = str(collection.get("name") or "")
    location = f"{module_id}: collection {name!r}"
    validate_collection_fields(collection, location)
    fields = [field for field in collection.get("fields") or [] if isinstance(field, Mapping)]
    names = [str(field["name"]) for field in fields]
    owner_field = collection.get("owner_field")
    id_field = record_id_field(collection, names)
    entity = str(collection.get("entity") or "")
    identifier = entity_identifier(entity)
    timestamps: dict[str, str] = {}
    writable: list[dict[str, Any]] = []
    for field in fields:
        field_name = str(field["name"])
        kind = str(field["type"])
        json_type, annotation = _FIELD_TYPES[kind]
        if is_managed_timestamp(field):
            timestamps[field_name] = field_name
            continue
        if field_name in {"_id", id_field, owner_field} or field_name in SCOPE_FIELDS:
            continue
        has_default, default = parse_default(field, location)
        writable.append({
            "name": field_name, "json_type": json_type, "annotation": annotation,
            "required": bool(field.get("required")) and not has_default,
            "has_default": has_default, "default": default,
            "enum": list(field["enum"]) if field.get("enum") else None,
            "nullable": bool(field.get("nullable")),
        })
    policy = canonical_write_fields(collection)
    return {
        "name": name, "entity": entity, "identifier": identifier, "class_name": _pascal(identifier),
        "constant": identifier.upper(), "fields": fields, "field_names": names,
        "id_field": id_field, "search_by": collection.get("search_by"), "owner_field": owner_field,
        "timestamps": timestamps, "writable": writable, "read_grant": collection.get("read_grant"),
        "operations": canonical_write_operations(collection), "write_policy": policy,
        "request_fields": [field for field in writable if field["json_type"] is not None],
    }


def _record_schema(shape: dict[str, Any]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for field in shape["fields"]:
        field_name = str(field["name"])
        kind = str(field["type"])
        declaration: dict[str, Any] = {}
        if field_name == "_id":
            declaration["type"] = "string"
        elif kind in STRUCTURED_FIELD_TYPES:
            declaration["type"] = kind
        elif kind not in DATE_FIELD_TYPES:
            declaration["type"] = [kind, "null"] if field.get("nullable") else kind
        if field.get("enum"):
            declaration["enum"] = [*field["enum"], *([None] if field.get("nullable") else [])]
        properties[field_name] = declaration
        if field.get("required"):
            required.append(field_name)
    # Keep the response in sync with the generated record serializer and list/get.
    if shape["id_field"] == "_id" and "_id" not in properties:
        properties["_id"] = {"type": "string"}
        required.append("_id")
    result: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        result["required"] = required
    return result


def _write_action(shape: dict[str, Any], operation: str) -> dict[str, Any]:
    action_id = canonical_write_action_id(shape["entity"], operation)
    entity, id_field = shape["entity"], shape["id_field"]
    allowed = [f["name"] for f in _operation_fields(shape, operation) if f["json_type"] is not None]
    input_schema = canonical_write_input_schema(operation, shape["fields"], allowed if operation != "delete" else [], id_field)
    if operation == "create":
        description = (
            f"Create one {entity} record. The record id ({id_field}), ownership and declared timestamps are "
            "assigned by code; the runtime stamps the authenticated owner."
        )
    elif operation == "update":
        description = (
            f"Update the declared fields of one {entity} record addressed by {id_field} within the "
            "requesting principal's declared data scope; omitted fields keep their stored values."
        )
    else:
        description = (
            f"Delete one {entity} record addressed by {id_field} within the requesting principal's "
            "declared data scope."
        )
    output_schema: dict[str, Any] = (
        {"type": "object", "properties": {"deleted": {"type": "boolean"}}, "required": ["deleted"]}
        if operation == "delete" else
        {"type": "object", "properties": {"item": _record_schema(shape)}, "required": ["item"]}
    )
    return {
        "id": action_id, "description": description, "handler_method": action_id, "api_surface": None,
        "input_schema": input_schema, "output_schema": output_schema, "permissions": [], "emits": [],
        "entitlement_gate": None, "ask_context_safe": False,
    }


def _operation_fields(shape: dict[str, Any], operation: str) -> list[dict[str, Any]]:
    policy = shape["write_policy"]
    writable: list[dict[str, Any]] = shape["writable"]
    if policy is None:
        return writable
    return [field for field in writable if field["name"] in policy.get(operation, ())]


def _write_collections(module_id: str, plan: dict[str, Any], contract: Any) -> list[dict[str, Any]]:
    collections = [
        collection for collection in _owned_collections(module_id, plan, contract)
        if collection_has_canonical_writes(collection)
    ]
    seen: dict[str, str] = {}
    for collection in collections:
        action_id = canonical_write_action_id(collection["entity"], "create")
        if action_id in seen:
            raise ValueError(
                f"{module_id}: entities {seen[action_id]!r} and {collection['entity']!r} produce the same "
                f"canonical write ids; declare distinct entity names"
            )
        seen[action_id] = collection["entity"]
    return collections


def _canonical_read_ids(module_id: str, plan: dict[str, Any], contract: Any) -> set[str]:
    return {
        canonical_read_action_id(collection["name"], operation)
        for collection in _owned_collections(module_id, plan, contract) for operation in ("get", "list")
    }


# --------------------------------------------------------------------------- access policy


def auth_contract_scopes(
    files: Mapping[str, str], *, app_build_plan: Any = None, data_contract: Any = None,
    include_role_grants: bool = True,
) -> frozenset[str]:
    """Resolve declared scopes from admitted auth or its approved default scaffold.

    Requested scopes establish generation intent, not proof of an issuer grant.
    The runtime still enforces the caller's scopes and held-role grants. Plan
    roles and module permission catalogues do not grant permissions. Runtime
    smoke uses include_role_grants=False for ordinary test-user token scopes.
    Before auth scaffolding runs, authenticated generation uses that scaffold's
    actual template; a supplied auth file always takes precedence.
    """
    raw = files.get("config/auth.yaml")
    plan = detach(app_build_plan) or {}
    if not isinstance(plan, dict):
        raise ValueError("Generated action authorization requires a structured app_build_plan")
    if raw is None and (
        auth_required_from_strategy(plan.get("auth_strategy"), roles=plan.get("roles"), field="app_build_plan.auth_strategy")
        or data_contract_requires_auth(detach(data_contract))
    ):
        root = resolve_factory_app_root()
        if root is None:
            raise ValueError("Generated action authorization requires the Factory auth scaffold")
        raw = (root / "build_context/webapp_builder/templates/config/auth.yaml").read_text(encoding="utf-8")
        raw = raw.replace("{{AUTH_DEFAULT_ROUTE}}", "/")
    if raw is None:
        return frozenset()
    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError:
        return frozenset()
    if not isinstance(document, dict):
        return frozenset()
    frontend = document.get("frontend")
    scopes = frontend.get("default_scopes") if isinstance(frontend, dict) else None
    granted = {scope for scope in scopes if isinstance(scope, str)} if isinstance(scopes, list) else set()
    if include_role_grants:
        for role in (document.get("authorization") or {}).get("roles") or []:
            granted.update(role.get("permissions") or [])
    return frozenset(granted)


def _module_file_owner(plan: Mapping[str, Any], task_type: str, path: str) -> dict[str, Any] | None:
    return next((
        task for task in plan.get("build_tasks") or []
        if isinstance(task, dict) and task.get("task_type") == task_type
        and any(normalize_app_path(owned) == path for owned in task.get("owned_paths") or [])
    ), None)


def _check_handler_dependency(module_id: str, manifest: Mapping[str, Any], plan: Mapping[str, Any]) -> None:
    """Reject an unusable entrypoint at its producer, before dependent services can start."""
    producer = _module_file_owner(plan, "module_contract", f"modules/{module_id}/module.yaml")
    if not producer or not producer.get("task_id"):
        return
    consumer = _module_file_owner(plan, "business_services", f"modules/{module_id}/backend/handler.py")
    if consumer and producer["task_id"] in (consumer.get("depends_on") or []):
        canonical_handler_class(module_id, manifest["module"].get("handler"))
        for action in manifest.get("actions") or []:
            method = str(action.get("handler_method") or "").strip()
            if not is_handler_method_name(method):
                raise ValueError(
                    f"modules/{module_id}/module.yaml: action {action.get('id')!r} requires "
                    f"handler_method to be a valid Python method name, got {method!r}"
                )


def assert_generated_action_permissions(
    module_id: str, manifest: Mapping[str, Any], plan: Mapping[str, Any], scopes: frozenset[str],
) -> None:
    """Reject unresolved restrictions after bounded canonical CRUD normalization."""
    declared_generated = any(
        pack.get("capability_pack_id") == module_id and pack.get("capability_source") == "generated_module"
        for pack in plan.get("capability_packs") or [] if isinstance(pack, dict)
    )
    manifest_path = f"modules/{module_id}/module.yaml"
    authored_by_task = _module_file_owner(plan, "module_contract", manifest_path) is not None
    if not declared_generated and not authored_by_task:
        return  # Selected packs and host-authored modules have their own authorization owner.
    for action in manifest.get("actions") or []:
        permissions = action.get("permissions")
        if permissions is None:
            permissions = []
        if not isinstance(permissions, list) or any(not isinstance(item, str) for item in permissions):
            raise ValueError(
                f"modules/{module_id}/module.yaml: action {action['id']!r} permissions must be a list of strings"
            )
        unresolved = sorted(set(permissions) - scopes)
        if unresolved:
            raise ValueError(
                f"modules/{module_id}/module.yaml: action {action['id']!r} has unresolved permissions "
                f"{unresolved!r} in the approved generated auth contract; declared scopes={sorted(scopes)!r}. "
                "Resolve the reference against config/auth.yaml frontend.default_scopes, authorization.roles or its approved "
                "auth scaffold. Preserve the intended restriction, api_surface and entitlement_gate; "
                "do not remove permissions or substitute an unrelated scope just to pass validation. "
                "If no declared scope expresses the approved policy, revise the authorization contract "
                "before retrying. Plan roles, module permission declarations, and auth changes in this "
                "candidate cannot approve a new grant."
            )


def _approved_gates(module_id: str, subscription_contract: Any) -> dict[str, str]:
    approved = detach(subscription_contract) or {}
    return {
        str(update.get("action_id")): str(update.get("entitlement_gate"))
        for update in approved.get("module_contract_updates") or []
        if update.get("module_id") == module_id and update.get("entitlement_gate")
    }


def _restricted_declaration(action: Mapping[str, Any], approved_gates: Mapping[str, str], granted: frozenset[str]) -> bool:
    """An authored write is restricted by a runtime-only surface, a gate, or satisfiable permissions."""
    if action.get("api_surface") in _RESTRICTED_SURFACES:
        return True
    if action.get("entitlement_gate") or approved_gates.get(str(action.get("id"))):
        return True
    permissions = [str(item) for item in action.get("permissions") or []]
    return bool(permissions) and all(item in granted for item in permissions)


def _protected_siblings(
    actions: list[dict[str, Any]], canonical_read_ids: set[str], *, module_id: str, subscription_contract: Any,
) -> list[str]:
    """Describe every action whose access is restricted, mirroring the read closure."""
    approved_gates = _approved_gates(module_id, subscription_contract)
    protected: list[str] = []
    for action in actions:
        action_id = action.get("id")
        if not isinstance(action_id, str) or action_id in canonical_read_ids:
            continue
        reasons = []
        if action.get("permissions"):
            reasons.append(f"permissions={list(action['permissions'])!r}")
        gate = action.get("entitlement_gate") or approved_gates.get(action_id)
        if gate:
            reasons.append(f"entitlement_gate={gate!r}")
        if action.get("api_surface") in _RESTRICTED_SURFACES:
            reasons.append(f"api_surface={action['api_surface']!r}")
        if reasons:
            protected.append(f"{action_id} ({', '.join(reasons)})")
    return protected


def _authored_write(prior: dict[str, Any] | None) -> bool:
    return prior is not None and _AUTHORED_ACCESS_KEYS.issubset(prior)


def _request_differences(
    schema: Mapping[str, Any], accepted: Mapping[str, Any], *, exact: bool, record_id: str | None,
) -> str:
    """Name what separates a refused request from the accepted one, so one correction can fix all of it."""
    return "; ".join(_difference_notes(schema, accepted, exact=exact, record_id=record_id)) or (
        "its declaration differs from the accepted request"
    )


def _unreadable_request_detail(
    error: ValueError, declared: Any, accepted: Mapping[str, Any], *, exact: bool, record_id: str | None, where: str,
) -> str:
    """Keep a nullable request's other differences visible; they would otherwise surface one retry later."""
    detail = str(error)
    if not isinstance(declared, Mapping) or not isinstance(declared.get("properties"), list):
        return detail
    relaxed = {**declared, "properties": [
        {**prop, "nullable": False} if isinstance(prop, Mapping) and prop.get("nullable") is True else prop
        for prop in declared["properties"]
    ]}
    try:
        readable = _materialize_schema_contract(relaxed, closed_request=True, where=where)
    except ValueError:
        return detail
    notes = _difference_notes(readable, accepted, exact=exact, record_id=record_id)
    return "; ".join([detail, *notes])


def _difference_notes(
    schema: Mapping[str, Any], accepted: Mapping[str, Any], *, exact: bool, record_id: str | None,
) -> list[str]:
    have, want = schema.get("properties", {}), accepted.get("properties", {})
    have_required, want_required = set(schema.get("required", [])), set(accepted.get("required", []))
    notes = []
    if schema.get("type") != "object":
        notes.append("declare a closed object request")
    if extra := sorted(set(have) - set(want)):
        notes.append(f"remove {extra}, which the request does not declare")
    if record_id and record_id not in have_required:
        notes.append(f"address the record by the required {record_id!r}")
    if exact and (missing := sorted(set(want) - set(have) - {record_id})):
        notes.append(f"add {missing}")
    if changed := sorted(name for name in set(have) & set(want) if have[name] != want[name]):
        notes.append(f"restore the declared type and enum of {changed}")
    if exact and (optional := sorted((have_required & set(want)) - want_required)):
        notes.append(f"make {optional} optional")
    if dropped := sorted((want_required & set(have)) - have_required - {record_id}):
        notes.append(f"keep {dropped} required")
    return notes


def _request_refusal(
    module_id: str, action_id: str, collection: Mapping[str, Any], accepted: Mapping[str, Any], *, detail: str,
) -> str:
    return (
        f"{module_id}/{action_id}: {detail}. An authored role write uses a closed subset of its canonical request "
        f"{dict(accepted)}, retaining their types, enums and requiredness and the required record id for "
        "update/delete. Omit server-supplied fields entirely; do not widen the request contract."
    )


def _adopt_reviewed_request(
    module_id: str, action_id: str, collection: Mapping[str, Any], action: dict[str, Any],
    approved: dict[str, Any], record_id: str | None,
) -> dict[str, Any]:
    """Write the request a reviewed ``lifecycle.module_writes`` fixes exactly, and return it.

    The module loader admits a canonical write only with this request, so it is
    not the worker's to author: its decisions are the handler, permissions,
    api_surface and gate, which are kept. Run 31 (2026-12-05) kept a request
    missing two fields; runs 36, 56 and 62 spent their one correction, run 62
    its last attempt, retyping a request the refusal had already spelled out
    (run 62's nullable image_url). A difference is logged, never raised.
    """
    authored = action.get("input_schema") or {}
    where = f"{module_id}/{action_id}.input_schema"
    try:
        request = _materialize_schema_contract(authored, closed_request=True, where=where)
        # A raw schema the closed contract cannot import (additionalProperties: true, a
        # nullable union) is as replaceable as any other differing request.
        imported = import_closed_contract_schema(request)
    except ValueError as exc:
        difference = _unreadable_request_detail(
            exc, authored, approved, exact=True, record_id=record_id, where=where,
        )
    else:
        if imported == import_closed_contract_schema(approved):
            return request
        difference = _request_differences(request, approved, exact=True, record_id=record_id)
    action["input_schema"] = copy.deepcopy(approved)
    logger.warning(
        "CANONICAL_WRITE_REQUEST_NORMALIZED: module=%s action=%s took the reviewed "
        "lifecycle.module_writes request for collection %r (%s)",
        module_id, action_id, collection["name"], difference,
    )
    return copy.deepcopy(approved)


def _authored_role_write_contracts(
    module_id: str, collection: dict[str, Any], actions: list[dict[str, Any]],
) -> bool:
    """Recognize explicit client-field subsets without mistaking rendered CRUD for authored code.

    Required stored fields may be omitted from an authored request when its service
    supplies them. Retained fields keep their canonical type and requiredness;
    update/delete still address the canonical record id. A reviewed
    ``lifecycle.module_writes`` fixes each request exactly instead, as the module
    loader admits nothing else. No new schema dialect or persisted ownership flag
    is introduced.

    Every request problem of the collection is refused together. A failed contract
    task gets one correction: run 36 (2026-12-05) was told only that ``photo_url``
    could not be nullable, corrected that, and was then refused, with no attempt
    left, for the ``id`` it had also used in place of the record id ``tool_id``.
    """
    shape = collection_record_shape(module_id, collection)
    existing = {action["id"]: action for action in actions if action.get("id")}
    narrowed = False
    write_ids = []
    problems: list[str] = []
    for operation in shape["operations"]:
        expected = _write_action(shape, operation)
        action_id = expected["id"]
        write_ids.append(action_id)
        prior = existing.get(action_id)
        if prior is None or "input_schema" not in prior:
            continue
        canonical = expected["input_schema"]
        record_id = shape["id_field"] if operation != "create" else None
        approved = approved_write_request(collection, operation)
        if approved is not None:
            # A reviewed request is exact, so code writes it (see _adopt_reviewed_request).
            schema = _adopt_reviewed_request(module_id, action_id, collection, prior, approved, record_id)
            narrowed |= set(schema.get("properties", {})) != set(canonical["properties"]) or set(
                schema.get("required", []),
            ) != set(canonical.get("required", []))
            continue
        try:
            schema = _materialize_schema_contract(
                prior["input_schema"], closed_request=True, where=f"{module_id}/{action_id}.input_schema",
            )
            import_closed_contract_schema(schema)
        except ValueError as exc:
            problems.append(_request_refusal(
                module_id, action_id, collection, canonical,
                detail=_unreadable_request_detail(
                    exc, prior["input_schema"], canonical, exact=False, record_id=record_id,
                    where=f"{module_id}/{action_id}.input_schema",
                ),
            ))
            continue
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        invalid = (
            schema.get("type") != "object"
            or not set(properties) <= set(canonical["properties"])
            or any(value != canonical["properties"].get(name) for name, value in properties.items())
            or not (set(canonical.get("required", [])) & set(properties)) <= required
            or (operation != "create" and shape["id_field"] not in required)
        )
        if invalid:
            problems.append(_request_refusal(
                module_id, action_id, collection, canonical,
                detail=_request_differences(schema, canonical, exact=False, record_id=record_id),
            ))
            continue
        narrowed |= set(properties) != set(canonical["properties"]) or required != set(canonical.get("required", []))
    if problems:
        raise ValueError("\n".join(problems))
    if narrowed and not all(_authored_write(existing.get(action_id)) for action_id in write_ids):
        raise ValueError(
            f"{module_id}: collection {collection['name']!r} has an authored role write request; explicitly "
            f"declare all canonical writes {write_ids!r} with handler_method, input_schema, output_schema, "
            "permissions and api_surface so ServiceAgent implements the complete protected write contract."
        )
    return narrowed


def _uses_authored_writes(
    module_id: str, collection: dict[str, Any], actions: list[dict[str, Any]], read_ids: set[str], *,
    subscription_contract: Any, role_permissions: Mapping[str, str],
) -> bool:
    """One ownership decision for action closure, events, implementations and prompt projection."""
    if collection["tenancy"] != "app_wide":
        return False
    if all(canonical_write_action_id(collection["entity"], operation) in role_permissions
           for operation in canonical_write_operations(collection)):
        return _authored_role_write_contracts(module_id, collection, actions)
    return bool(_protected_siblings(
        actions, read_ids, module_id=module_id, subscription_contract=subscription_contract,
    ))


def _apply_prior_access(
    module_id: str, collection: dict[str, Any], prior: dict[str, Any], action: dict[str, Any],
    granted: frozenset[str],
) -> list[str]:
    """Carry authored access forward only where the platform can honor it.

    Returns the permission ids removed from the canonical action.
    """
    action_id = action["id"]
    permissions = [str(item) for item in prior.get("permissions") or []]
    surface = prior.get("api_surface")
    if surface in _ANONYMOUS_SURFACES:
        raise ValueError(
            f"{module_id}: canonical write {action_id!r} on collection {collection['name']!r} declares "
            f"api_surface {surface!r}; anonymous canonical writes are never constructed. Keep api_surface null: "
            "it serves signed-in users, and in an app without sign-in (app.json.authRequired false) every "
            "visitor reaches it as the anonymous user. Otherwise declare a separately named custom mutation "
            "with that surface."
        )
    if surface in _RESTRICTED_SURFACES:
        action["api_surface"] = surface  # Authored runtime-only exposure is kept, never widened.
    kept = [item for item in permissions if item in granted]
    stripped = [item for item in permissions if item not in granted]
    if stripped and collection["tenancy"] == "app_wide":
        raise ValueError(
            f"{module_id}: app_wide collection {collection['name']!r} canonical write {action_id!r} requires "
            f"permissions {stripped!r} that no declared auth scope grants (declared grants={sorted(granted)!r}). "
            "Declare per_user or per_workspace tenancy for owner-scoped writes, declare the scope in "
            "config/auth.yaml frontend.default_scopes, or remove the permission."
        )
    if stripped:
        logger.warning(
            "CANONICAL_WRITE_NORMALIZED: module=%s action=%s collection=%s tenancy=%s stripped permissions=%r "
            "(declared auth grants=%r); runtime persistence enforces ownership",
            module_id, action_id, collection["name"], collection["tenancy"], stripped, sorted(granted),
        )
    action["permissions"] = kept
    return stripped


def _referenced_permission_ids(manifest: dict[str, Any], companions: Mapping[str, Any]) -> set[str]:
    referenced: set[str] = set()
    for action in [*(manifest.get("actions") or []), *(manifest.get("capabilities") or [])]:
        if isinstance(action, dict):
            referenced.update(str(item) for item in action.get("permissions") or [])
    reactions = companions.get("reactions_yaml") or {}
    for reaction in reactions.get("reactions") or [] if isinstance(reactions, dict) else []:
        if isinstance(reaction, dict):
            referenced.update(str(item) for item in reaction.get("permissions") or [])
    notifications = companions.get("notifications_yaml") or {}
    for rule in notifications.get("notifications") or [] if isinstance(notifications, dict) else []:
        audience = rule.get("audience") if isinstance(rule, dict) else None
        if isinstance(audience, dict):
            referenced.update(str(item) for item in audience.get("permissions") or [])
    return referenced


def _drop_stripped_permission_declarations(
    module_id: str, manifest: dict[str, Any], stripped: set[str], companions: Mapping[str, Any],
) -> None:
    declared = manifest.get("permissions")
    if not stripped or not isinstance(declared, list):
        return
    referenced = _referenced_permission_ids(manifest, companions)
    removable = {item for item in stripped if item not in referenced}
    if not removable:
        return
    manifest["permissions"] = [
        entry for entry in declared
        if not (isinstance(entry, dict) and entry.get("id") in removable)
    ]
    logger.warning(
        "CANONICAL_WRITE_NORMALIZED: module=%s removed unreferenced permission declarations %r",
        module_id, sorted(removable),
    )


def _close_manifest_writes(
    module_id: str, manifest: dict[str, Any], plan: dict[str, Any], contract: Any, *,
    subscription_contract: Any, granted: frozenset[str], companions: Mapping[str, Any],
    role_permissions: Mapping[str, str],
) -> None:
    collections = _write_collections(module_id, plan, contract)
    if not collections:
        return
    actions = manifest.setdefault("actions", [])
    existing = {action["id"]: action for action in actions if action.get("id")}
    read_ids = _canonical_read_ids(module_id, plan, contract)
    stripped: set[str] = set()
    for collection in collections:
        shape = collection_record_shape(module_id, collection)
        operations = shape["operations"]
        disabled = [canonical_write_action_id(shape["entity"], op) for op in CANONICAL_WRITE_OPERATIONS if op not in operations]
        if conflicts := sorted(set(existing).intersection(disabled)):
            raise ValueError(
                f"{module_id}: remove canonical actions {conflicts} from module.yaml and their generated handlers; "
                f"the reviewed lifecycle.module_writes for collection {collection['name']!r} allows {list(operations)}"
            )
        write_ids = [canonical_write_action_id(shape["entity"], op) for op in operations]
        authored = _uses_authored_writes(
            module_id, collection, actions, read_ids,
            subscription_contract=subscription_contract, role_permissions=role_permissions,
        )
        for operation, action_id in zip(operations, write_ids, strict=True):
            prior = existing.get(action_id)
            # Authored writes meet the exact reviewed request below, which names every mismatch at once.
            if (shape["write_policy"] is not None and not authored and prior is not None
                    and isinstance(prior.get("input_schema"), dict)):
                request = _materialize_schema_contract(prior["input_schema"], closed_request=True, where=f"{module_id}/{action_id}")
                allowed = _write_action(shape, operation)["input_schema"]["properties"]
                if extra := sorted(set(request.get("properties", {})).difference(allowed)):
                    raise ValueError(
                        f"{module_id}/{action_id}: remove input fields {extra}; the reviewed "
                        f"lifecycle.module_writes for {collection['name']!r} admits {sorted(allowed)}"
                    )
            if prior is not None and prior.get("api_surface") in _ANONYMOUS_SURFACES:
                _apply_prior_access(module_id, collection, prior, _write_action(shape, operation), granted)
            if action_id not in role_permissions:
                continue
            if action_id not in existing:
                action = _write_action(shape, operation)
                actions.append(action)
                existing[action_id] = action
            existing[action_id]["permissions"] = [role_permissions[action_id]]
        if authored:
            # An app-wide collection beside restricted actions never receives open writes:
            # each write must be explicitly declared and itself restricted, or it is rejected.
            gates = _approved_gates(module_id, subscription_contract)
            open_writes = [
                action_id for action_id in write_ids
                if not _authored_write(existing.get(action_id))
                or not _restricted_declaration(existing[action_id], gates, granted)
            ]
            if open_writes:
                protected = _protected_siblings(
                    actions, read_ids, module_id=module_id, subscription_contract=subscription_contract,
                )
                raise ValueError(
                    f"{module_id}: app_wide collection {collection['name']!r} has protected actions "
                    f"{protected!r}; canonical writes {open_writes!r} are not constructed open. Explicitly declare "
                    "each of them in module.yaml.actions with handler_method, input_schema, output_schema, "
                    "permissions and api_surface, restricted by api_surface internal or admin_internal, an "
                    "approved entitlement gate, or permissions declared in config/auth.yaml "
                    f"(declared grants={sorted(granted)!r}); ServiceAgent implements them. Otherwise declare "
                    "per_user or per_workspace tenancy so code constructs owner-scoped writes."
                )
            # A reviewed lifecycle.module_writes fixes each request exactly; code writes it.
            for operation, action_id in zip(operations, write_ids, strict=True):
                approved = approved_write_request(collection, operation)
                if approved is not None:
                    _adopt_reviewed_request(
                        module_id, action_id, collection, existing[action_id], approved,
                        shape["id_field"] if operation != "create" else None,
                    )
            continue  # Authored restricted app-wide writes keep their declared access.
        for operation, action_id in zip(operations, write_ids, strict=True):
            action = _write_action(shape, operation)
            prior = existing.get(action_id)
            if prior is None:
                actions.append(action)
                existing[action_id] = action
                continue
            stripped.update(_apply_prior_access(module_id, collection, prior, action, granted))
            # Declared events and approved gates are business decisions; keep them.
            action["emits"] = list(prior.get("emits") or [])
            action["entitlement_gate"] = prior.get("entitlement_gate")
            prior.clear()
            prior.update(action)
    _drop_stripped_permission_declarations(module_id, manifest, stripped, companions)


def _close_result_actions(manifest: dict[str, Any], schemas: dict[str, dict[str, Any]]) -> None:
    """The pinned producer owns the internal action's input; record identity stays with the host."""
    actions = manifest.setdefault("actions", [])
    for name, schema in schemas.items():
        existing = [action for action in actions if action.get("id") == name]
        if not existing:
            actions.append({
                "id": name, "handler_method": name, "description": f"Commit the approved {name} workflow result.",
                "api_surface": "internal", "permissions": [], "emits": [], "input_schema": schema,
                "output_schema": {"type": "object", "properties": {"accepted": {"type": "boolean"}},
                                  "required": ["accepted"], "additionalProperties": False},
            })
            continue
        action = existing[0]
        if (len(existing) != 1 or action.get("api_surface") != "internal" or action.get("permissions")
                or action.get("emits") or action.get("entitlement_gate") or action.get("ask_context_safe")):
            raise ValueError(f"{name}: the approved workflow receiver must be one internal action with no grants or events")
        request = _materialize_schema_contract(action.get("input_schema") or {}, closed_request=True, where=name)
        if import_closed_contract_schema(result_object_schema(request)) != import_closed_contract_schema(schema):
            raise ValueError(f"{name}: the receiver input must match the pinned workflow result schema exactly")


def _require_declared_design_actions(module_id: str, manifest: dict[str, Any], design_surface_map: Any) -> None:
    surface_map = detach(design_surface_map) or {}
    approved = {
        action for surface in surface_map.get("surfaces") or []
        if surface.get("surface_id") == module_id and surface.get("surface_kind") == "module"
        for action in [*(surface.get("owned_mutations") or []), *(surface.get("custom_reads") or [])]
    }
    missing = approved - {action.get("id") for action in manifest.get("actions") or []}
    if missing:
        raise ValueError(
            f"{module_id}: declare approved actions {sorted(missing)!r} in module.yaml.actions with their "
            "access policies; ServiceAgent must implement declared custom reads and custom mutations"
        )


def _close_record_versions(
    module_id: str, bundle: dict[str, Any], collections: list[dict[str, Any]],
    design_surface_map: Any, excluded: set[str], write_shapes: list[dict[str, Any]],
) -> None:
    """Bind a reviewed custom mutation to the version its caller actually saw."""
    if not collections:
        return
    mutations = {
        name for surface in (detach(design_surface_map) or {}).get("surfaces") or []
        if surface.get("surface_id") == module_id and surface.get("surface_kind") == "module"
        and surface.get("owner") == "app" for name in surface.get("owned_mutations") or []
    }
    if not mutations:
        return
    for collection in collections:
        mutations.difference_update(canonical_write_action_id(collection["entity"], op) for op in CANONICAL_WRITE_OPERATIONS)
        mutations.difference_update(canonical_read_action_id(collection["name"], op) for op in ("get", "list"))
    mutations -= excluded
    selectors: dict[str, str] = {}
    for action in bundle["module_yaml"].get("actions") or []:
        name = action.get("id")
        if name not in mutations or action.get("api_surface") in _RESTRICTED_SURFACES:
            continue
        schema = action.get("input_schema")
        if not isinstance(schema, dict):
            continue
        where = f"{module_id}/{name}.input_schema"
        request = _materialize_schema_contract(schema, closed_request=True, where=where)
        target = checked_version_target(collections, request.get("required") or [])
        if target is None:
            continue
        _, key = target
        import_closed_contract_schema(request)
        properties = request["properties"]
        version = EXPECTED_UPDATED_AT
        if properties[key]["type"] != "string" or properties.get(version, {"type": "string"}) != {"type": "string"}:
            raise ValueError(f"{where}: {key} and {version} must be string inputs without a fixed version")
        if name in selectors:
            raise ValueError(f"{where}: duplicate selected-record mutation")
        selectors[name] = key
        if version in request["required"]:
            continue
        if isinstance(schema["properties"], list):
            member = next((field for field in schema["properties"] if field["name"] == version), None)
            if member is None:
                schema["properties"].append(_property(version, "string", required=True))
            else:
                member["required"] = True
        else:
            properties[version] = {"type": "string"}
            request["required"].append(version)
    if selectors and bundle.get(_FIXTURES_KEY) is not None:
        from .module_smoke_fixtures import bind_record_versions

        # Only writes implemented by the generator guarantee the item envelope.
        keys = {row["name"]: version_identity(row) for row in collections}
        item_actions = {
            canonical_write_action_id(shape["entity"], op): keys[shape["name"]]
            for shape in write_shapes for op in shape["operations"] if op in {"create", "update"}
        }
        bundle[_FIXTURES_KEY] = bind_record_versions(module_id, bundle[_FIXTURES_KEY], selectors, item_actions)


def _companions_from_files(module_id: str, files: Mapping[str, str]) -> dict[str, Any]:
    companions: dict[str, Any] = {}
    for key, relative in _COMPANION_PATHS.items():
        raw = files.get(f"modules/{module_id}/{relative}")
        if raw is None:
            continue
        try:
            document = yaml.safe_load(raw)
        except yaml.YAMLError:
            continue
        if isinstance(document, dict):
            companions[key] = document
    return companions


# --------------------------------------------------------------------------- events


def _built_write_shapes(
    module_id: str, manifest: dict[str, Any], plan: dict[str, Any], contract: Any, subscription_contract: Any,
    role_permissions: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Record shapes of the collections whose canonical writes code constructs and implements."""
    actions = manifest.get("actions") or []
    read_ids = _canonical_read_ids(module_id, plan, contract)
    shapes = []
    for collection in _write_collections(module_id, plan, contract):
        if _uses_authored_writes(
            module_id, collection, actions, read_ids,
            subscription_contract=subscription_contract, role_permissions=role_permissions,
        ):
            continue  # Explicitly declared protected app-wide writes keep their authored contract.
        shapes.append(collection_record_shape(module_id, collection))
    return shapes


def _design_events(module_id: str, design_surface_map: Any) -> list[str]:
    surface_map = detach(design_surface_map) or {}
    return [
        str(event) for surface in surface_map.get("surfaces") or [] if isinstance(surface, dict)
        and surface.get("surface_id") == module_id for event in surface.get("events_emitted") or []
    ]


def _canonical_event_entry(module_id: str, shape: dict[str, Any], operation: str) -> dict[str, Any]:
    verb = CANONICAL_WRITE_EVENT_VERBS[operation]
    return {
        "type": canonical_write_event_type(shape["entity"], operation),
        "version": 1,
        "description": (
            f"A {shape['entity']} record was {verb} by {canonical_write_action_id(shape['entity'], operation)}; "
            "the payload is the stored record's declared fields."
        ),
        "producer": module_id,
        "payload_schema": _record_schema(shape),
    }


def _rename_companion_events(
    document: Any, key: str, rename: Any,
) -> list[str]:
    """Rename event references in reactions/notifications; return one note per rename."""
    notes: list[str] = []
    entries = document.get("reactions" if key == "reactions_yaml" else "notifications") if isinstance(document, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        for field in ("event_type", "on"):
            value = entry.get(field)
            renamed = rename(value) if isinstance(value, str) else None
            if renamed and renamed != value:
                entry[field] = renamed
                notes.append(f"{_COMPANION_PATHS[key]} {entry.get('id')!r}.{field}: {value!r} -> {renamed!r}")
    return notes


def close_module_events(
    module_id: str, manifest: dict[str, Any], events_document: Any, companions: dict[str, Any], *,
    shapes: list[dict[str, Any]], aliases: dict[str, str], design_surface_map: Any,
) -> Any:
    """Declare, emit and reconcile a module's events; return the closed events document.

    Canonical writes own their events: ``domain.<entity>.<created|updated|deleted>``
    (one naming rule) is emitted by the canonical action when the approved design
    or the module contract names it under any spelling, and code renders its
    events.yaml entry with the stored record as payload. A custom event keeps
    its own name; an emit and a declaration that differ only by the required
    ``domain.`` prefix are reconciled to the prefixed name. Anything else is one
    error naming both the emit and the declarations. ``manifest`` and the
    companion documents are edited in place.
    """
    canonical: dict[str, tuple[dict[str, Any], str]] = {
        canonical_write_event_type(shape["entity"], operation): (shape, operation)
        for shape in shapes for operation in shape["operations"]
    }
    action_events = {
        canonical_write_action_id(shape["entity"], operation): event_type
        for event_type, (shape, operation) in canonical.items()
    }

    def own(value: Any) -> str | None:
        event_type = canonical_write_event_for(value, aliases)
        return event_type if event_type in canonical else None

    document = events_document if isinstance(events_document, dict) else None
    entries = [entry for entry in (document or {}).get("events") or [] if isinstance(entry, dict)]
    actions = [action for action in manifest.get("actions") or [] if isinstance(action, dict)]
    approved = {event for event in (own(value) for value in _design_events(module_id, design_surface_map)) if event}
    approved.update(event for action in actions for value in action.get("emits") or [] if (event := own(value)))
    approved.update(event for entry in entries if (event := own(entry.get("type"))))

    notes: list[str] = []
    custom: list[dict[str, Any]] = []

    def is_rendered(entry: dict[str, Any], event_type: str) -> bool:
        expected = _canonical_event_entry(module_id, *canonical[event_type])
        schemas = (expected["payload_schema"], _materialize_schema_contract(expected["payload_schema"]))
        return entry.get("type") == event_type and entry.get("payload_schema") in schemas and all(
            entry.get(key) == expected[key] for key in ("version", "producer", "description")
        )

    replaced = [
        str(entry.get("type")) for entry in entries
        if (event_type := own(entry.get("type"))) and not is_rendered(entry, event_type)
    ]
    if replaced:
        notes.append(f"events.yaml canonical write declarations {replaced!r} are rendered from the record contract")
    renamed: dict[str, str] = {}
    errors: list[str] = []
    for entry in entries:
        if own(entry.get("type")):
            continue
        event_type = str(entry.get("type") or "")
        if event_type and not event_type.startswith(CANONICAL_EVENT_PREFIXES):
            renamed[event_type] = f"domain.{event_type}"
            entry["type"] = renamed[event_type]
            notes.append(f"events.yaml {event_type!r} -> {entry['type']!r} (module events use the domain. prefix)")
        custom.append(entry)
    seen: dict[str, dict[str, Any]] = {}
    for entry in custom:
        prior = seen.get(entry["type"])
        if prior is None:
            seen[entry["type"]] = entry
        elif prior.get("payload_schema") != entry.get("payload_schema"):
            errors.append(
                f"{module_id}: contracts/events.yaml declares {entry['type']!r} twice with different payload "
                "schemas (once without the domain. prefix); keep one declaration"
            )
    rendered = [
        _canonical_event_entry(module_id, *canonical[event_type])
        for event_type in canonical if event_type in approved
    ]
    declared = {*approved, *seen}
    for action in actions:
        own_event = action_events.get(str(action.get("id")))
        original = list(action.get("emits") or [])
        emits: list[str] = [own_event] if own_event in approved else []
        for value in original:
            record_event = own(value)
            if record_event is not None:
                if own_event is None:
                    emits.append(record_event)  # A custom mutation may publish the canonical record event.
                continue  # A canonical write emits only its own event.
            value = renamed.get(value, value)
            if value not in declared and not str(value).startswith(CANONICAL_EVENT_PREFIXES) and f"domain.{value}" in declared:
                value = f"domain.{value}"
            if value not in declared:
                suggestion = value if str(value).startswith(CANONICAL_EVENT_PREFIXES) else f"domain.{value}"
                errors.append(
                    f"{module_id}: module.yaml action {action.get('id')!r} emits {value!r}, but "
                    f"contracts/events.yaml declares {sorted(declared) or 'no events'}. A custom event keeps its "
                    f"own name: declare {suggestion!r} in module_contract.events_yaml (version, producer "
                    f"{module_id!r}, payload_schema) and emit that type, or remove it from the action's emits. "
                    "Canonical record writes emit domain.<entity>.<created|updated|deleted>, which code declares "
                    "and emits."
                )
                continue
            emits.append(str(value))
        emits = list(dict.fromkeys(emits))
        if emits != original:
            action["emits"] = emits
            notes.append(f"module.yaml action {action.get('id')!r} emits {original!r} -> {emits!r}")
    if errors:
        raise ValueError("\n".join(errors))

    def rename(value: str) -> str | None:
        return canonical_write_event_for(value, aliases) or renamed.get(value)

    for key in ("reactions_yaml", "notifications_yaml"):
        notes.extend(_rename_companion_events(companions.get(key), key, rename))
    for note in notes:
        logger.info("CANONICAL_EVENTS_NORMALIZED: module=%s %s", module_id, note)
    events = rendered + list(seen.values())
    if document is None and not events:
        return None
    return {**(document or {}), "schema_version": "mozaiks.events.v1", "events": events}


def _warn_read_fixture_diagnostic_failure() -> None:
    try:
        logger.warning("Module read-fixture diagnostic failed after write rejection")
    except Exception:
        pass  # A logging failure must not replace the rejected write's feedback.


_BACKEND_STUBS = {
    "backend/base_handler.py": ("handler", "Custom action dispatch"),
    "backend/handler.py": ("handler", "Workspace entrypoint"),
    "backend/service.py": ("service", "Business logic"),
    "backend/repo.py": ("repo", "Scoped persistence"),
    "backend/policy.py": ("policy", "Collection scope"),
    "backend/schemas.py": ("schemas", "Data shapes"),
}


def _complete_backend_stubs(module_id: str, bundle: dict[str, Any], plan: dict[str, Any]) -> None:
    """Describe only files already assigned by the plan. No stub grants file ownership."""
    paths = {
        path for task in plan.get("build_tasks") or []
        if isinstance(task, dict) and task.get("capability_pack_id") == module_id
        and task.get("task_type") in ("business_services", "data_models")
        for path in task.get("owned_paths") or []
    }
    if not paths:
        return
    stubs = bundle.get("python_stubs") or []
    declared: set[str] = set()
    for stub in stubs:
        path = stub["path"]
        if path in declared:
            raise ValueError(f"{module_id}: duplicate python_stubs path {path!r}")
        declared.add(path)
        if path in _BACKEND_STUBS and stub["kind"] != _BACKEND_STUBS[path][0]:
            raise ValueError(f"{module_id}: {path} requires python_stubs kind {_BACKEND_STUBS[path][0]!r}")
    for path, (kind, purpose) in _BACKEND_STUBS.items():
        if path not in declared and f"modules/{module_id}/{path}" in paths:
            stubs.append({"path": path, "kind": kind, "purpose": purpose, "contract_refs": []})
    if stubs:
        bundle["python_stubs"] = stubs


def close_module_actions(
    payload: Any, *, app_build_plan: Any, data_contract: Any = None, design_surface_map: Any = None,
    subscription_contract: Any = None, declared_auth_scopes: frozenset[str] | None = None,
    companion_files: Mapping[str, str] | None = None, validate_generated_permissions: bool = True,
    admit_record_versions: bool = True,
    access_policy: Any = None, result_action_schemas: dict[str, dict[str, dict[str, Any]]] | None = None,
    fixture_owner: str | None = None,
) -> Any:
    """Return detached output with every canonical write and read declared.

    Writes close first so an app-wide access conflict is reported as the write
    decision it is, before read closure asks for explicit read declarations.
    ``declared_auth_scopes`` come from approved auth; when omitted they are read
    from admitted ``companion_files`` or the approved default auth scaffold.
    Candidate files cannot approve their own permissions. Remaining action
    restrictions must resolve after canonical CRUD normalization.
    """
    output = _unwrap_output_envelope(detach(payload))
    if isinstance(output, dict):
        raw_file_lanes = {lane: output.get(lane) for lane in _FILE_ENTRY_LANES}
        raw_file_lanes["service_foundation_bundle"] = output.get("service_foundation_bundle")
        if APP_AUTH_CONFIG_PATH in extract_code_file_map_from_payload(raw_file_lanes):
            raise ValueError(
                f"Generated task output cannot author {APP_AUTH_CONFIG_PATH}; "
                "the admitted app baseline or save_auth_scaffold owns auth."
            )
        if APP_AUTH_CONFIG_PATH in extract_deleted_file_paths_from_payload(output):
            raise ValueError(
                f"Generated task output cannot delete {APP_AUTH_CONFIG_PATH}; "
                "the admitted app baseline or save_auth_scaffold owns auth."
            )
    plan = detach(app_build_plan)
    if not isinstance(output, dict) or not isinstance(plan, dict):
        return output
    contract = detach(data_contract)
    if contract is not None and not isinstance(contract, dict):
        raise ValueError("Write action closure requires a structured data_contract")
    companion_files = dict(companion_files or {})
    from mozaiksai.core.workflow.generator_support.module_role_grants import (
        apply_module_role_permissions,
        approved_module_role_permissions,
    )

    role_grants = approved_module_role_permissions(
        access_policy, data_contract=contract, design_surface_map=design_surface_map,
    )
    granted = declared_auth_scopes if declared_auth_scopes is not None else auth_contract_scopes(
        companion_files, app_build_plan=plan, data_contract=contract,
    )
    granted = granted | frozenset(permission for actions in role_grants.values() for permission in actions.values())
    bundle = output.get("module_contract")
    if not isinstance(bundle, dict):
        files = extract_code_file_map_from_payload(output)
        module_inputs = {**companion_files, **files}
        for path in list(module_inputs):
            match = re.fullmatch(r"modules/([^/]+)/module\.yaml", path)
            if match and not any(
                f"modules/{match[1]}/{relative}" in files
                for relative in ("module.yaml", _EVENTS_PATH, _FIXTURES_PATH, *_COMPANION_PATHS.values())
            ):
                # A service task cannot repair an inherited manifest. Retain
                # owners of edited contract companions for event normalization.
                del module_inputs[path]
        changes = materialize_module_actions(
            module_inputs, app_build_plan=plan, data_contract=contract,
            design_surface_map=design_surface_map, subscription_contract=subscription_contract,
            declared_auth_scopes=granted,
            inherited_manifest_paths=frozenset(module_inputs.keys() - files.keys()),
            access_policy=access_policy, result_action_schemas=result_action_schemas,
        )
        # A manifest's generated events and fixture versions travel with it.
        changes = {
            path: content for path, content in changes.items()
            if path in files or any(
                path.endswith(f"/{relative}") and path.removesuffix(relative) + "module.yaml" in files
                for relative in (_EVENTS_PATH, _FIXTURES_PATH)
            )
        }
        if changes:
            files.update(changes)
            output["code_files"] = [{"filename": path, "content": content} for path, content in sorted(files.items())]
        return output
    manifest = bundle.get("module_yaml")
    if not isinstance(manifest, dict):
        return output
    module_id = str(bundle.get("module_id") or "")
    if manifest.get("module", {}).get("id") != module_id:
        raise ValueError("Write action closure requires matching module_contract and module.yaml identities")
    companions = {
        key: bundle[key] for key in _COMPANION_PATHS if isinstance(bundle.get(key), dict)
    } or _companions_from_files(module_id, companion_files)
    role_permissions = role_grants.get(module_id, {})
    collections = _owned_collections(module_id, plan, contract)
    if collections:
        _complete_backend_stubs(module_id, bundle, plan)
    grants = reviewed_read_grant_actions(module_id, collections, design_surface_map, manifest)
    declarations = manifest.setdefault("actions", [])
    for name, grant in grants.items():
        matches = [action for action in declarations if action.get("id") == name]
        if len(matches) > 1:
            raise ValueError(f"{module_id}: duplicate read grant action {name!r}")
        if not matches:
            declarations.append({"id": name})
        grant.close_declaration(matches[0] if matches else declarations[-1])
    apply_module_role_permissions(manifest, role_permissions)
    try:
        _close_manifest_writes(
            module_id, manifest, plan, contract, subscription_contract=subscription_contract, granted=granted,
            companions=companions, role_permissions=role_permissions,
        )
    except ValueError as write_error:
        # Read closure is diagnostic only: it cannot make a rejected write admissible.
        try:
            read_probe = close_module_read_actions(
                payload, app_build_plan=plan, data_contract=contract,
                design_surface_map=design_surface_map, subscription_contract=subscription_contract,
                access_policy=access_policy,
            )
        except Exception:
            _warn_read_fixture_diagnostic_failure()
            raise write_error from None
        probe_bundle = read_probe.get("module_contract") if isinstance(read_probe, dict) else None
        if isinstance(probe_bundle, dict) and isinstance(probe_bundle.get("module_yaml"), dict):
            from .module_smoke_fixtures import validate_module_fixture_record_identities

            try:
                validate_module_fixture_record_identities(
                    module_id, probe_bundle.get("fixtures_yaml"), data_contract=contract,
                    manifest=probe_bundle["module_yaml"],
                )
            except ValueError as read_error:
                raise ValueError(f"{write_error}\n{read_error}") from write_error
            except Exception:
                _warn_read_fixture_diagnostic_failure()
        raise write_error from None
    output = close_module_read_actions(
        output, app_build_plan=plan, data_contract=contract, design_surface_map=design_surface_map,
        subscription_contract=subscription_contract,
        access_policy=access_policy,
    )
    closed = output["module_contract"]
    from .module_smoke_fixtures import validate_module_fixture_record_identities

    receiver_schemas = (result_action_schemas or {}).get(module_id, {})
    if receiver_schemas:
        _close_result_actions(closed["module_yaml"], receiver_schemas)
    _check_handler_dependency(module_id, closed["module_yaml"], plan)
    _require_declared_design_actions(module_id, closed["module_yaml"], design_surface_map)
    _close_user_data_scope(module_id, closed["module_yaml"], plan, contract)
    write_shapes = _built_write_shapes(module_id, closed["module_yaml"], plan, contract, subscription_contract, role_permissions)
    if validate_generated_permissions:
        assert_generated_action_permissions(module_id, closed["module_yaml"], plan, granted)
        if fixture_owner == module_id and collections and f"modules/{module_id}/{_FIXTURES_PATH}" not in companion_files:
            from .module_smoke_fixtures import complete_generated_fixtures

            complete_generated_fixtures(closed, collections, _approved_gates(module_id, subscription_contract))
        if admit_record_versions:
            _close_record_versions(
                module_id, closed, collections, design_surface_map, set(grants) | set(receiver_schemas), write_shapes,
            )
    validate_module_fixture_record_identities(
        module_id, closed.get("fixtures_yaml"), data_contract=contract, manifest=closed["module_yaml"],
    )
    _require_table_query_on_paged_reads(module_id, closed["module_yaml"], plan)
    events = close_module_events(
        module_id, closed["module_yaml"], closed.get("events_yaml"),
        {key: closed[key] for key in _COMPANION_PATHS if isinstance(closed.get(key), dict)},
        shapes=write_shapes,
        aliases=canonical_write_event_aliases(contract), design_surface_map=design_surface_map,
    )
    close_read_grant_events(grants, closed["module_yaml"]["actions"], events)
    if events is not None or closed.get("events_yaml") is not None:
        closed["events_yaml"] = events
    return output


def _require_table_query_on_paged_reads(module_id: str, manifest: dict[str, Any], plan: dict[str, Any]) -> None:
    """Refuse a planned table's paged read that no table can call, while its contract task can fix it."""
    from .page_data_bindings import paged_read_query_error, planned_table_bindings

    tables = planned_table_bindings(plan)
    errors = [
        f"{module_id}/{action.get('id')}: {error}"
        for action in manifest.get("actions") or []
        if (module_id, action.get("id")) in tables and (error := paged_read_query_error(action))
    ]
    if errors:
        raise ValueError("\n".join(errors))


def per_user_collections(module_id: str, plan: dict[str, Any], contract: Any) -> list[dict[str, Any]]:
    """The module's approved collections whose rows belong to one account."""
    return [
        collection for collection in _owned_collections(module_id, plan, contract)
        if collection.get("tenancy") == "per_user" and collection.get("owner_field")
    ]


def _close_user_data_scope(module_id: str, manifest: dict[str, Any], plan: dict[str, Any], contract: Any) -> None:
    """A module owning per-user rows takes part in account export and deletion."""
    module = manifest.get("module")
    if not isinstance(module, dict) or not per_user_collections(module_id, plan, contract):
        return
    if module.get("user_data_scope") is not True:
        logger.info(
            "USER_DATA_SCOPE_NORMALIZED: module=%s user_data_scope %r -> true; it owns per_user collections, "
            "whose account-data handler code renders",
            module_id, module.get("user_data_scope"),
        )
        module["user_data_scope"] = True


_EVENTS_KEY, _EVENTS_PATH = "events_yaml", "contracts/events.yaml"
_FIXTURES_KEY, _FIXTURES_PATH = "fixtures_yaml", "contracts/fixtures.yaml"


def materialize_module_actions(
    files_map: Mapping[str, str], *, app_build_plan: Any, data_contract: Any = None,
    design_surface_map: Any = None, subscription_contract: Any = None,
    declared_auth_scopes: frozenset[str] | None = None,
    pack_owned_manifest_paths: frozenset[str] = frozenset(),
    inherited_manifest_paths: frozenset[str] = frozenset(),
    access_policy: Any = None, result_action_schemas: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, str]:
    """Render closed module manifests and their event companions for an admitted app bundle."""
    changed: dict[str, str] = {}
    if app_build_plan is None:
        return changed
    granted = declared_auth_scopes if declared_auth_scopes is not None else auth_contract_scopes(
        files_map, app_build_plan=app_build_plan, data_contract=data_contract,
    )
    companion_paths = {_EVENTS_KEY: _EVENTS_PATH, _FIXTURES_KEY: _FIXTURES_PATH, **_COMPANION_PATHS}
    for path, content in files_map.items():
        match = re.fullmatch(r"modules/([^/]+)/module\.yaml", path)
        if not match:
            continue
        manifest = yaml.safe_load(content)
        if not isinstance(manifest, dict):
            raise ValueError(f"{path}: module manifest must be an object")
        module_id = match[1]
        bundle: dict[str, Any] = {"module_id": module_id, "module_yaml": manifest}
        authored: dict[str, Any] = {}
        for key, relative in companion_paths.items():
            raw = files_map.get(f"modules/{module_id}/{relative}")
            if raw is None:
                continue
            try:
                document = yaml.safe_load(raw)
            except yaml.YAMLError:
                continue  # The companion manifest gate reports unparseable YAML.
            if isinstance(document, dict):
                bundle[key] = document
                authored[key] = document
        closed = close_module_actions(
            {"module_contract": bundle}, app_build_plan=app_build_plan, data_contract=data_contract,
            design_surface_map=design_surface_map, subscription_contract=subscription_contract,
            declared_auth_scopes=granted, companion_files=files_map,
            validate_generated_permissions=path not in pack_owned_manifest_paths,
            admit_record_versions=path not in inherited_manifest_paths,
            access_policy=access_policy,
            result_action_schemas=result_action_schemas if path not in pack_owned_manifest_paths else None,
        )["module_contract"]
        expanded = closed["module_yaml"]
        for action in expanded.get("actions") or []:
            for key in ("input_schema", "output_schema"):
                if isinstance(action.get(key), dict):
                    action[key] = _materialize_schema_contract(
                        action[key], closed_request=key == "input_schema",
                        where=f"{module_id}/{action.get('id', '<unnamed>')}.{key}",
                    )
        if expanded != manifest:
            changed[path] = yaml.safe_dump(expanded, sort_keys=False, allow_unicode=True)
        if any(canonical_write_fields(c) is not None for c in _write_collections(module_id, app_build_plan, data_contract)):
            validate_collection_write_actions(ModuleDefinition.model_validate(expanded), data_contract)
            surface = next((row for row in (detach(design_surface_map) or {}).get("surfaces", [])
                            if row.get("surface_id") == module_id and row.get("owner") == "app"), None)
            if surface is not None and path not in pack_owned_manifest_paths:
                receivers = (result_action_schemas or {}).get(module_id, {})
                approved = {module_id: [*authored_module_actions(surface, data_contract), *receivers]}
                if issue := unapproved_module_actions_error(module_id, (a["id"] for a in expanded["actions"]), approved):
                    raise ValueError(issue)
        for key, relative in companion_paths.items():
            document = closed.get(key)
            if not isinstance(document, dict) or (key != _EVENTS_KEY and key not in authored):
                continue
            if key == _EVENTS_KEY:
                for event in document.get("events") or []:
                    if isinstance(event.get("payload_schema"), dict):
                        event["payload_schema"] = _materialize_schema_contract(
                            event["payload_schema"], where=f"{module_id} event {event.get('type', '<unnamed>')}.payload_schema",
                        )
            if document != authored.get(key):
                changed[f"modules/{module_id}/{relative}"] = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    return changed


# --------------------------------------------------------------------------- schemas.py


def _annotation(field: dict[str, Any]) -> str:
    return f"{field['annotation']} | None" if field["nullable"] else str(field["annotation"])


def _render_record_class(shape: dict[str, Any]) -> str:
    lines = [f"class {shape['class_name']}Record(TypedDict, total=False):"]
    lines.append(f'    """One stored {shape["entity"]} document; every key is a declared contract field."""')
    for field in shape["fields"]:
        annotation = _FIELD_TYPES[str(field["type"])][1]
        if field.get("nullable"):
            annotation = f"{annotation} | None"
        lines.append(f"    {field['name']}: {annotation}")
    if shape["id_field"] == "_id":
        lines.append("    _id: Any")
    return "\n".join(lines) + "\n"


def _render_input_classes(shape: dict[str, Any]) -> str:
    create = [f"class {shape['class_name']}CreateInput(TypedDict, total=False):"]
    create.append(f'    """Writable fields accepted by create_{shape["identifier"]}."""')
    update = [f"class {shape['class_name']}UpdateInput(TypedDict, total=False):"]
    update.append(f'    """Writable fields accepted by update_{shape["identifier"]}."""')
    for field in _operation_fields(shape, "create"):
        create.append(f"    {field['name']}: {_annotation(field)}")
    for field in _operation_fields(shape, "update"):
        update.append(f"    {field['name']}: {_annotation(field)}")
    if len(create) == 2:
        create.append("    pass")
    if len(update) == 2:
        update.append("    pass")
    return "\n".join(create) + "\n\n\n" + "\n".join(update) + "\n"


def _render_collection_schema(module_id: str, shape: dict[str, Any]) -> str:
    prefix, identifier = shape["constant"], shape["identifier"]
    create = tuple(field["name"] for field in _operation_fields(shape, "create"))
    update = tuple(field["name"] for field in _operation_fields(shape, "update"))
    writable = tuple(dict.fromkeys((*create, *update)))
    required = tuple(field["name"] for field in _operation_fields(shape, "create") if field["required"])
    create_fields = update_fields = hook_fields = f"{prefix}_WRITABLE_FIELDS"
    operation_constants = create_hook_defaults = ""
    if shape["write_policy"] is not None:
        create_fields, update_fields = f"{prefix}_CREATE_FIELDS", f"{prefix}_UPDATE_FIELDS"
        operation_constants = f"{create_fields} = {create!r}\n{update_fields} = {update!r}\n"
        hook_fields = f"({create_fields} if operation == 'create' else {update_fields})"
        create_hook_defaults = (
            "    if operation == 'create':\n"
            f"        prepared = {identifier}_create_values(values)\n"
        )
        if shape["owner_field"]:
            create_hook_defaults += (f"        if {prefix}_OWNER_FIELD in values:\n"
                                     f"            prepared[{prefix}_OWNER_FIELD] = values[{prefix}_OWNER_FIELD]\n")
        create_hook_defaults += "        return prepared\n"
    defaults = {field["name"]: field["default"] for field in shape["writable"] if field["has_default"]}
    nullable = tuple(field["name"] for field in shape["writable"] if field["nullable"] and not field["has_default"])
    serializer = (
        f"def serialize_{identifier}(record: Mapping[str, Any]) -> dict[str, Any]:\n"
        f'    """Project a stored {shape["entity"]} document onto its declared fields only."""\n'
        f"    return {{\n"
        f"        field: str(record[field]) if field == '_id' else record[field]\n"
        f"        for field in {prefix}_FIELDS if field in record\n"
        f"    }}\n"
    )
    new_id = (
        f"def new_{identifier}_id() -> str:\n"
        f'    """Assign the generated {shape["id_field"]} value for a new {shape["entity"]} record."""\n'
        f"    return uuid.uuid4().hex\n"
    ) if shape["id_field"] != "_id" else ""
    # An empty canonical filter silently discards even a valid custom edit.
    update_helper = (
        f"def {identifier}_update_changes(values: Mapping[str, Any]) -> dict[str, Any]:\n"
        f'    """Keep only declared writable fields; ids, ownership and timestamps are never client-set."""\n'
        f"    return {{field: values[field] for field in {update_fields} if field in values}}\n\n\n"
    ) if shape["write_policy"] is None or "update" in shape["write_policy"] else ""
    return (
        f"{_render_record_class(shape)}\n\n{_render_input_classes(shape)}\n\n"
        f"{prefix}_COLLECTION = {shape['name']!r}\n"
        f"{prefix}_FIELDS = {tuple(shape['field_names']) + (('_id',) if shape['id_field'] == '_id' else ())!r}\n"
        f"{prefix}_ID_FIELD = {shape['id_field']!r}\n"
        f"{prefix}_LOOKUP_FIELD = {shape['search_by'] or shape['id_field']!r}\n"
        f"{prefix}_OWNER_FIELD = {shape['owner_field']!r}\n"
        f"{prefix}_CREATED_AT_FIELD = {shape['timestamps'].get('created_at')!r}\n"
        f"{prefix}_UPDATED_AT_FIELD = {shape['timestamps'].get('updated_at')!r}\n"
        f"{prefix}_WRITABLE_FIELDS = {writable!r}\n"
        f"{operation_constants}"
        f"{prefix}_REQUIRED_CREATE_FIELDS = {required!r}\n"
        f"{prefix}_DEFAULTS: dict[str, Any] = {defaults!r}\n"
        f"{prefix}_NULLABLE_FIELDS = {nullable!r}\n\n\n"
        f"{serializer}\n\n"
        f"def {identifier}_create_values(values: Mapping[str, Any]) -> dict[str, Any]:\n"
        f'    """Keep declared writable fields; apply defaults and store null for omitted nullable fields."""\n'
        f"    prepared = {{field: values[field] for field in {create_fields} if field in values}}\n"
        f"    for field, default in {prefix}_DEFAULTS.items():\n"
        f"        prepared.setdefault(field, copy.deepcopy(default))\n"
        f"    for field in {prefix}_NULLABLE_FIELDS:\n"
        f"        prepared.setdefault(field, None)\n"
        f"    return prepared\n\n\n"
        f"{update_helper}"
        f"def {identifier}_hook_values(values: Mapping[str, Any], operation: str) -> dict[str, Any]:\n"
        f'    """Allowlist a write hook result; the id and managed timestamps stay code-owned.\n\n'
        f"    A create hook's owner value is left for the runtime to verify (a foreign owner is\n"
        f'    rejected); an update hook can never change the owner.\n'
        f'    """\n'
        + (
            # A create hook's owner value reaches the runtime, which rejects a foreign owner (403).
            f"    allowed = {hook_fields} + (({prefix}_OWNER_FIELD,) if operation == 'create' else ())\n"
            if shape["owner_field"] else f"    allowed = {hook_fields}\n"
        )
        + f"    stripped = sorted(key for key in values if key not in allowed)\n"
        f"    if stripped:\n"
        f"        logging.getLogger(__name__).warning(\n"
        f"            'HOOK_OUTPUT_STRIPPED: entity={shape['entity']} operation=%s keys=%s are code-owned', operation, stripped,\n"
        f"        )\n"
        f"{create_hook_defaults}"
        "    return {field: values[field] for field in allowed if field in values}\n"
        + (f"\n\n{new_id}" if new_id else "")
    )


def render_module_schemas(module_id: str, collections: list[dict[str, Any]]) -> str:
    """Compile the one record representation handler, service and repo share."""
    shapes = [collection_record_shape(module_id, collection) for collection in collections]
    if not shapes:
        raise ValueError(f"data_contract module {module_id!r} requires at least one collection")
    uses_uuid = any(shape["id_field"] != "_id" for shape in shapes)
    uses_datetime = any(str(field["type"]) in DATE_FIELD_TYPES for shape in shapes for field in shape["fields"])
    header = (
        '"""Typed record shapes compiled from data/contract.json.\n\n'
        "Records are plain dicts; the TypedDict classes document their keys. Code\n"
        "renders this file, so module logic imports these names instead of\n"
        "restating field lists.\n"
        '"""\n'
        "from __future__ import annotations\n\n"
        "import copy\n"
        "import logging\n"
        + ("import uuid\n" if uses_uuid else "")
        + "from collections.abc import Mapping\n"
        + ("from datetime import datetime\n" if uses_datetime else "")
        + "from typing import Any, TypedDict\n"
    )
    return header + "\n\n" + "\n\n".join(_render_collection_schema(module_id, shape) for shape in shapes)


def rendered_schema_names(source: str, *, path: str) -> set[str]:
    """Top-level names a code-rendered schemas.py defines."""
    names: set[str] = set()
    for node in parse_rendered_python(path, source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


def materialize_module_schemas(
    files: Mapping[str, str], *, app_build_plan: Any, data_contract: Any = None,
    module_ids: set[str] | None = None,
) -> dict[str, str]:
    """Render schemas.py for every module owning approved collections.

    The file is code-owned: a model-authored copy is replaced and the
    replacement is logged, never rejected.
    """
    plan = detach(app_build_plan)
    contract = detach(data_contract)
    if not isinstance(plan, dict) or not isinstance(contract, dict):
        return {}
    selected = module_ids
    if selected is None:
        selected = {parts[1] for path in files if len(parts := path.split("/")) >= 3 and parts[0] == "modules"}
    result: dict[str, str] = {}
    for module_id in sorted(selected):
        collections = _owned_collections(module_id, plan, contract)
        if not collections:
            continue
        path = f"modules/{module_id}/backend/schemas.py"
        result[path] = render_module_schemas(module_id, collections)
        if path in files and files[path] != result[path]:
            logger.warning(
                "SCHEMAS_OVERWRITTEN: %s is rendered from data_contract; the authored copy was replaced. "
                "Module-specific helpers belong in service.py.",
                path,
            )
    return result


def code_owned_schema_paths(
    owned_paths: list[str] | tuple[str, ...], *, app_build_plan: Any, data_contract: Any = None,
) -> set[str]:
    """Owned schema paths whose content is entirely rendered from the contract."""
    plan = detach(app_build_plan)
    contract = detach(data_contract)
    if not isinstance(plan, dict) or not isinstance(contract, dict):
        return set()
    result: set[str] = set()
    for path in owned_paths:
        parts = str(path).split("/")
        if len(parts) == 4 and parts[0] == "modules" and parts[2:] == ["backend", "schemas.py"]:
            if _owned_collections(parts[1], plan, contract):
                result.add(str(path))
    return result


def materialize_task_module_schemas(
    files: Mapping[str, str], *, task: Mapping[str, Any], app_build_plan: Any, data_contract: Any = None,
) -> dict[str, str]:
    """Render owned schema artifacts before batch output ownership validation."""
    selected = {
        parts[1] for path in [*(task.get("owned_paths") or []), *files]
        if len(parts := str(path).split("/")) == 4
        and parts[0] == "modules" and parts[2:] == ["backend", "schemas.py"]
    }
    if not selected:
        return {}
    return materialize_module_schemas(files, app_build_plan=app_build_plan, data_contract=data_contract, module_ids=selected)


# --------------------------------------------------------------------------- hooks and stale imports


def _hook_signature(kind: str, identifier: str) -> str:
    return f"async def {kind}_{identifier}({', '.join(_HOOK_SIGNATURES[kind])})"


def versioned_service_inputs(
    actions: list[dict[str, Any]], collections: list[dict[str, Any]],
) -> dict[str, list[str]]:
    """Project the admitted wire schema onto the parameters that survive dispatch."""
    result = {}
    for action in actions:
        schema = action.get("input_schema")
        if not isinstance(schema, dict):
            continue
        required = schema.get("required") or []
        if EXPECTED_UPDATED_AT not in required or versioned_record_target(collections, required) is None:
            continue
        fields = schema.get("properties") or {}
        if isinstance(fields, list):
            fields = [f["name"] for f in fields]
        result[action["handler_method"]] = sorted((set(fields) | set(required)) - {EXPECTED_UPDATED_AT})
    return result


def validate_write_hooks(
    path: str, source: str, identifiers: list[str], *, versioned_inputs: dict[str, list[str]] | None = None,
    handlers: Mapping[str, ast.FunctionDef | ast.AsyncFunctionDef] | None = None,
) -> None:
    """Reject service boundaries the rendered module could not call as written."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"{path}:{exc.lineno}: service source must parse before hook validation") from None
    expected = sorted(f"{kind}_{identifier}" for kind in _HOOK_SIGNATURES for identifier in identifiers)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        match = _HOOK_NAME.match(node.name)
        if match is None:
            continue
        kind = f"{match[1]}_{match[2]}"
        if match[3] not in identifiers:
            raise ValueError(
                f"{path}:{node.lineno}: hook {node.name!r} names no canonical entity of this module; "
                f"expected one of {expected!r}"
            )
        signature = _hook_signature(kind, match[3])
        if node not in tree.body:
            raise ValueError(
                f"{path}:{node.lineno}: hook {node.name!r} must be a module-level function, not a method: {signature}"
            )
        if not isinstance(node, ast.AsyncFunctionDef):
            raise ValueError(f"{path}:{node.lineno}: hook {node.name!r} must be async: {signature}")
        positional = [arg.arg for arg in [*node.args.posonlyargs, *node.args.args]]
        required_keyword = [arg.arg for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True) if default is None]
        if (
            len(positional) != len(_HOOK_SIGNATURES[kind]) or node.args.vararg is not None or required_keyword
        ):
            raise ValueError(
                f"{path}:{node.lineno}: hook {node.name!r} has signature ({', '.join(positional)}); "
                f"expected {signature}"
            )
    if versioned_inputs:
        entries = service_entrypoints(tree)
        errors = []
        for name, fields in versioned_inputs.items():
            method = entries.get(name)
            handler = handlers.get(name) if handlers else None
            if method and reads_record_precondition(method, action_input_keys(method, set(fields), handler=handler)):
                errors.append(f"{path}:{method.lineno}: {name} receives only {fields}. {RECORD_PRECONDITION_HINT}")
        if errors:
            raise ValueError("\n".join(errors))


def _docstring_node(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    first = node.body[0] if node.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return [first]
    return []


def _placeholder_body(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A body of only an optional docstring plus ``pass`` or ``...``, with at least one of those."""
    body = node.body[len(_docstring_node(node)):]
    return bool(body) and all(
        isinstance(statement, ast.Pass)
        or (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
            and statement.value.value is Ellipsis)
        for statement in body
    )


def normalize_placeholder_write_hooks(path: str, source: str, identifiers: list[str]) -> str:
    """Give a write hook whose body is only ``pass`` or ``...`` the explicit ``return None`` it already returns.

    A before hook returning None leaves the payload unchanged and an after
    hook's result is ignored, so behaviour is identical. Generated runtime code
    may not contain ``pass`` (live run 28a, 2026-12-05, failed on an
    ``after_create_note`` holding only ``pass``, and its repair was then lost
    to an unrelated rejection). The hook is kept, so any caller (a direct
    await, an import from another module, a lookup) still finds it.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source  # Hook validation and the implementation gate report it.
    lines = source_lines(source)  # The line breaks ast counts; str.splitlines also splits at form feeds.
    rewritten: list[str] = []
    for node in reversed(tree.body):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.decorator_list:
            continue
        match = _HOOK_NAME.match(node.name)
        if match is None or match[3] not in identifiers or not _placeholder_body(node) or node.end_lineno is None:
            continue
        node.body = [*_docstring_node(node), ast.Return(value=ast.Constant(value=None))]
        lines[node.lineno - 1:node.end_lineno] = [ast.unparse(node) + "\n"]
        rewritten.append(node.name)
    if not rewritten:
        return source
    logger.info("[write hooks] %s: hooks holding only a placeholder now return None: %s", path, sorted(rewritten))
    return "".join(lines)


def disabled_update_helpers(collections: list[dict[str, Any]]) -> set[str]:
    """Canonical update filters unavailable under this module's reviewed write policy."""
    return {
        f"{entity_identifier(row['entity'])}_update_changes" for row in collections
        if (policy := canonical_write_fields(row)) is not None and "update" not in policy
    }


def custom_change_failures(path: str, tree: ast.Module, disabled: set[str]) -> list[dict[str, str]]:
    """Reject direct and qualified references, including in previously generated modules."""
    if not disabled:
        return []
    aliases: set[str] = set()
    sites: dict[str, int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level != 1:
            continue
        for item in node.names:
            if node.module == "schemas" and item.name in disabled:
                sites.setdefault(item.name, item.lineno)
            elif node.module is None and item.name == "schemas":
                aliases.add(item.asname or item.name)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr in disabled
                and isinstance(node.value, ast.Name) and node.value.id in aliases):
            sites.setdefault(node.attr, node.lineno)
    return [{
        "test": "module_custom_changes", "path": path,
        "error": f"{path}:{line}: {name} is unavailable because lifecycle.module_writes omits canonical update.",
        "fix_suggestion": "For a custom mutation, explicitly allowlist the supplied editable fields for that action. "
                          "Handle server-derived changes separately. Preserve the reviewed lifecycle, identity, "
                          "scope and managed timestamps.",
    } for name, line in sorted(sites.items())]


def _reject_stale_schema_imports(
    module_id: str, files: Mapping[str, str], rendered_schemas: str, disabled: set[str], allowed: set[str] | None,
) -> None:
    # Ownership limits writes. All three companions must still compile together.
    paths = [f"modules/{module_id}/backend/{name}.py" for name in ("handler", "service", "repo")]
    if allowed is not None and allowed.isdisjoint(paths):
        return
    available = rendered_schema_names(rendered_schemas, path=f"modules/{module_id}/backend/schemas.py")
    for path in paths:
        source = files.get(path)
        if not source:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue  # The module implementation gate reports syntax errors.
        if failures := custom_change_failures(path, tree, disabled):
            raise ValueError("\n".join(f"{issue['error']} {issue['fix_suggestion']}" for issue in failures))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level != 1 or node.module != "schemas":
                continue
            missing = sorted(alias.name for alias in node.names if alias.name != "*" and alias.name not in available)
            if missing:
                raise ValueError(
                    f"{path}:{node.lineno}: imports {missing!r} from .schemas, but the code-rendered schemas.py "
                    f"defines only {sorted(available)!r}. Canonical create/update/delete, list/get and schemas "
                    "are code-owned; author only write hooks, custom mutations and custom reads against them."
                )


# --------------------------------------------------------------------------- implementations


def _hook_call(name: str, arguments: str, *, guard: str | None = None, explicit_inputs: bool = False) -> str:
    """Call an optional hook; a None result leaves the payload unchanged."""
    lines = [
        f"    hook = globals().get({name!r})\n",
        "    if hook is not None:\n",
    ]
    if guard is None:
        lines.append(f"        await hook({arguments})\n")
    else:
        target, helper, operation = guard.split(":")
        lines.append(f"        result = await hook({arguments})\n")
        if explicit_inputs:
            lines.append(f"        {target} = schemas.{helper}({target} if result is None else result, {operation!r})\n")
        else:
            lines.extend(["        if result is not None:\n", f"            {target} = schemas.{helper}(result, {operation!r})\n"])
    return "".join(lines)


def _write_functions(
    module_id: str, shape: dict[str, Any], operation: str, event_type: str | None = None,
    *, versioned: bool = False,
) -> tuple[str, str, str]:
    """Render the handler method, service function and repo function for one write.

    When the action declares its canonical event, the service emits it with the
    stored record's declared fields once the after hook has returned.
    """
    identifier, id_field, prefix = shape["identifier"], shape["id_field"], shape["constant"]
    respond = (
        f"    item = schemas.serialize_{identifier}(record)\n"
        f"    await ctx.emit({event_type!r}, item)\n"
        "    return {'item': item}\n"
        if event_type else f"    return {{'item': schemas.serialize_{identifier}(record)}}\n"
    )
    method = canonical_write_action_id(shape["entity"], operation)
    load_method = f"load_{identifier}"
    lookup = f"{{{id_field!r}: id}}"
    if id_field == "_id":
        lookup = "_id_filter(id)"
    collection = f"    collection = ctx.persistence.collection({module_id!r}, {shape['name']!r})\n"
    not_found = (
        "        from mozaiksai.core.runtime import ModuleRecordNotFoundError\n"
        "        raise ModuleRecordNotFoundError('Record not found')\n"
    )
    stamps = "".join(
        f"    document[{field!r}] = now\n" for field in shape["timestamps"].values()
    )
    if operation == "create":
        handler = (
            f"async def {method}(self, ctx, **values):\n"
            "    from . import service\n"
            f"    return await service.{method}(ctx, values)\n"
        )
        service = (
            f"async def {method}(ctx, values):\n"
            "    from . import repo, schemas\n"
            f"    prepared = schemas.{identifier}_create_values(values)\n"
            f"    missing = [field for field in schemas.{prefix}_REQUIRED_CREATE_FIELDS if field not in prepared]\n"
            "    if missing:\n"
            "        from mozaiksai.core.runtime import ModuleInputValidationError\n"
            "        raise ModuleInputValidationError(f'Missing required fields: {missing}')\n"
            + _hook_call(f"before_{method}", "ctx, prepared", guard=f"prepared:{identifier}_hook_values:create",
                         explicit_inputs=shape["write_policy"] is not None)
            + f"    record = await repo.{method}(ctx, prepared)\n"
            + _hook_call(f"after_{method}", "ctx, record")
            + respond
        )
        repo = (
            f"async def {method}(ctx, values):\n"
            "    import datetime as _dt\n"
            "    from . import schemas\n"
            "    document = dict(values)\n"
            + (
                f"    if not document.get({id_field!r}):\n"
                f"        document[{id_field!r}] = schemas.new_{identifier}_id()\n"
                if id_field != "_id" else ""
            )
            + ("    now = _dt.datetime.now(_dt.timezone.utc)\n" if stamps else "")
            + stamps
            + collection
            + (
                f"    await collection.insert_one(document)\n"
                f"    record = await collection.find_one({{{id_field!r}: document[{id_field!r}]}})\n"
                if id_field != "_id" and not shape["read_grant"] else
                "    result = await collection.insert_one(document)\n"
                "    record = await collection.find_one({'_id': result.inserted_id})\n"
            )
            + "    if record is None:\n"
            + not_found
            + "    return record\n"
        )
    elif operation == "update":
        # A canonical update can race a reviewed custom write on the same row.
        # Reuse the read before the hook, keeping the public CRUD request unchanged.
        updated_at = shape["timestamps"].get("updated_at")
        imports = (
            ("    import datetime as _dt\n" if updated_at else "")
            + "    from mozaiksai.core.runtime import ModuleRecordNotFoundError\n"
        )
        stamp = f"    update[{updated_at!r}] = _dt.datetime.now(_dt.timezone.utc)\n" if updated_at else ""
        miss = "            raise ModuleRecordNotFoundError('Record not found')\n"
        if versioned:
            imports = "    from mozaiksai.core.runtime.persistence.collection_writes import RecordConflictError, next_record_timestamp\n"
            stamp = (
                "    if previous is None:\n"
                f"        previous = (await {load_method}(ctx, id))['updated_at']\n"
                "    filters['updated_at'] = previous\n"
                "    update['updated_at'] = next_record_timestamp(previous)\n"
            )
            miss = "            raise RecordConflictError\n"
        previous_arg = ", previous=previous" if versioned else ""
        handler = (
            f"async def {method}(self, ctx, **values):\n"
            "    from . import service\n"
            f"    return await service.{method}(ctx, values)\n"
        )
        service = (
            f"async def {method}(ctx, values):\n"
            "    from . import repo, schemas\n"
            f"    id = values.get({id_field!r})\n"
            "    if not isinstance(id, str) or not id:\n"
            "        from mozaiksai.core.runtime import ModuleInputValidationError\n"
            f"        raise ModuleInputValidationError('{id_field} is required')\n"
            f"    changes = schemas.{identifier}_update_changes(values)\n"
            f"    record = await repo.{load_method}(ctx, id)\n"
            + ("    previous = record['updated_at']\n" if versioned else "")
            + _hook_call(f"before_{method}", "ctx, record, changes", guard=f"changes:{identifier}_hook_values:update",
                         explicit_inputs=shape["write_policy"] is not None)
            + f"    record = await repo.{method}(ctx, id, changes{previous_arg})\n"
            + _hook_call(f"after_{method}", "ctx, record, changes")
            + respond
        )
        signature = ", *, previous=None" if versioned else ""
        repo = (
            f"async def {method}(ctx, id, changes{signature}):\n"
            + imports
            + f"    filters = {lookup}\n"
            + "    update = dict(changes)\n"
            + stamp
            + collection
            + "    if update:\n"
            "        result = await collection.update_one(filters, {'$set': update})\n"
            "        if result.matched_count == 0:\n"
            + miss
            + f"    return await {load_method}(ctx, id)\n"
        )
    else:
        handler = (
            f"async def {method}(self, ctx, *, {id_field}):\n"
            "    from . import service\n"
            f"    return await service.{method}(ctx, {id_field})\n"
        )
        service = (
            f"async def {method}(ctx, id):\n"
            + ("    from . import repo, schemas\n" if event_type else "    from . import repo\n")
            + f"    record = await repo.{load_method}(ctx, id)\n"
            + _hook_call(f"before_{method}", "ctx, record")
            + f"    await repo.{method}(ctx, id)\n"
            + _hook_call(f"after_{method}", "ctx, record")
            + (f"    await ctx.emit({event_type!r}, schemas.serialize_{identifier}(record))\n" if event_type else "")
            + "    return {'deleted': True}\n"
        )
        repo = (
            f"async def {method}(ctx, id):\n"
            "    from mozaiksai.core.runtime import ModuleRecordNotFoundError\n"
            f"    filters = {lookup}\n"
            + collection
            + "    result = await collection.delete_one(filters)\n"
            "    if result.deleted_count == 0:\n"
            "        raise ModuleRecordNotFoundError('Record not found')\n"
            "    return {'deleted': True}\n"
        )
    return handler, service, repo


def _load_function(module_id: str, shape: dict[str, Any]) -> str:
    """Load an owner's write target before invoking any mutation hook."""
    id_field = shape["id_field"]
    lookup = "_id_filter(id)" if id_field == "_id" else f"{{{id_field!r}: id}}"
    scope_import = ""
    if shape["read_grant"] == "verified_teammate":
        scope_import = "    from .policy import scoped_query\n"
        lookup = f"scoped_query(ctx, {lookup}, entity_name={shape['name']!r})"
    return (
        f"async def load_{shape['identifier']}(ctx, id):\n"
        f"{scope_import}"
        f"    collection = ctx.persistence.collection({module_id!r}, {shape['name']!r})\n"
        f"    record = await collection.find_one({lookup})\n"
        "    if record is None:\n"
        "        from mozaiksai.core.runtime import ModuleRecordNotFoundError\n"
        "        raise ModuleRecordNotFoundError('Record not found')\n"
        "    return record\n"
    )


_ID_FILTER = (
    "def _id_filter(id):\n"
    "    from bson import ObjectId\n"
    "    if ObjectId.is_valid(id):\n"
    "        return {'_id': {'$in': [id, ObjectId(id)]}}\n"
    "    return {'_id': id}\n"
)


def materialize_module_write_implementations(
    files: Mapping[str, str], *, app_build_plan: Any, data_contract: Any = None,
    owned_paths: list[str] | set[str] | None = None, subscription_contract: Any = None,
    access_policy: Any = None, design_surface_map: Any = None,
) -> dict[str, str]:
    """Compile canonical write functions within task-owned handler/service/repo paths.

    Supply admitted module manifests alongside the task's candidate sources.
    Scope ``owned_paths`` before task ownership validation; omit it at assembly.
    Authored hooks and schema imports are validated before any replacement.
    Model-authored code around the rendered functions is then normalized:
    ``ctx.emit`` literals point at declared events and repository code no
    business logic references is removed (see ``module_authored_code``).
    """
    plan = detach(app_build_plan)
    if not isinstance(plan, dict):
        return {}
    contract = detach(data_contract)
    from mozaiksai.core.workflow.generator_support.module_role_grants import (
        approved_module_role_permissions,
    )

    role_grants = approved_module_role_permissions(
        access_policy, data_contract=contract, design_surface_map=design_surface_map,
    )
    aliases = canonical_write_event_aliases(contract)
    changed: dict[str, str] = {}
    allowed = set(owned_paths) if owned_paths is not None else None
    for path, content in files.items():
        match = re.fullmatch(r"modules/([^/]+)/module\.yaml", path)
        if not match:
            continue
        module_id = match[1]
        owned = _owned_collections(module_id, plan, contract)
        if not owned:
            continue
        manifest = yaml.safe_load(content)
        collections = _write_collections(module_id, plan, contract)
        actions = manifest.get("actions") or []
        declared = {action["id"] for action in actions}
        emits = {action["id"]: list(action.get("emits") or []) for action in actions}
        read_ids = _canonical_read_ids(module_id, plan, contract)
        functions: list[dict[str, str]] = [{}, {}, {}]
        grants = reviewed_read_grant_actions(module_id, owned, design_surface_map, manifest)
        for name, grant in grants.items():
            if name not in declared:
                raise ValueError(f"{module_id}: construct {name!r} in module.yaml before its implementation")
            for layer, source in zip(functions, grant.implementations(module_id, emits[name]), strict=True):
                layer[name] = source
        write_events: dict[str, str] = {}
        canonical_events: set[str] = set()
        if collections:
            rendered_schemas = render_module_schemas(module_id, owned)
            _reject_stale_schema_imports(module_id, files, rendered_schemas, disabled_update_helpers(owned), allowed)
        identifiers = [entity_identifier(collection["entity"]) for collection in collections]
        service_path = f"modules/{module_id}/backend/service.py"
        service_source = files.get(service_path)
        if service_source:
            guarded = versioned_service_inputs(actions, owned) if allowed is None or service_path in allowed else {}
            handlers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
            if guarded:
                # The workspace class may override a dispatch inherited from the generated base.
                for filename in ("base_handler.py", "handler.py"):
                    handler_source = files.get(f"modules/{module_id}/backend/{filename}")
                    if handler_source:
                        try:
                            handlers.update(service_entrypoints(ast.parse(handler_source)))
                        except SyntaxError:
                            continue  # The implementation gate owns handler syntax diagnostics.
            if collections or guarded:
                validate_write_hooks(service_path, service_source, identifiers, versioned_inputs=guarded, handlers=handlers)
        for collection in collections:
            if _uses_authored_writes(
                module_id, collection, actions, read_ids,
                subscription_contract=subscription_contract, role_permissions=role_grants.get(module_id, {}),
            ):
                continue  # Explicitly declared protected app-wide writes keep their authored implementation.
            shape = collection_record_shape(module_id, collection)
            versioned = any(
                EXPECTED_UPDATED_AT in required and versioned_record_target([collection], required) is not None
                for action in actions
                if isinstance(schema := action.get("input_schema"), dict)
                and (required := schema.get("required"))
            )
            if shape["id_field"] == "_id":
                functions[2]["_id_filter"] = _ID_FILTER
            functions[2][f"load_{shape['identifier']}"] = _load_function(module_id, shape)
            for operation in shape["operations"]:
                method = canonical_write_action_id(shape["entity"], operation)
                if method not in declared:
                    raise ValueError(f"{module_id}: construct {method!r} in module.yaml before its implementation")
                event_type = canonical_write_event_type(shape["entity"], operation)
                canonical_events.add(event_type)
                if event_type in emits[method]:
                    write_events[method] = event_type
                rendered = _write_functions(module_id, shape, operation, write_events.get(method), versioned=versioned)
                for layer, source in zip(functions, rendered, strict=True):
                    layer[method] = source
        sources = {
            name: files[name] for name in files
            if name.startswith(f"modules/{module_id}/backend/") and name.endswith(".py")
        }
        for index, filename in enumerate(("handler.py", "service.py", "repo.py")):
            target = f"modules/{module_id}/backend/{filename}"
            if not functions[index] or (allowed is not None and target not in allowed):
                continue
            class_name = None
            if filename == "handler.py":
                class_name = canonical_handler_class(module_id, manifest.get("module", {}).get("handler"))
            sources[target] = _replace_functions(
                files.get(target, ""), functions[index], path=target, class_name=class_name,
            )
        if collections and service_path in sources and (allowed is None or service_path in allowed):
            sources[service_path] = normalize_placeholder_write_hooks(service_path, sources[service_path], identifiers)
        events_source = files.get(f"modules/{module_id}/contracts/events.yaml")
        events_document = yaml.safe_load(events_source) if events_source else None
        declared_events = {
            str(event.get("type")) for event in (events_document or {}).get("events") or [] if isinstance(event, dict)
        } | {str(event) for values in emits.values() for event in values}
        for filename in ("handler.py", "service.py"):
            target = f"modules/{module_id}/backend/{filename}"
            if target in sources and (allowed is None or target in allowed):
                sources[target] = reconcile_emit_literals(
                    target, sources[target], declared=declared_events, aliases=aliases, write_events=write_events,
                    canonical_events=canonical_events,
                )
        repo_path = f"modules/{module_id}/backend/repo.py"
        if repo_path in sources and (allowed is None or repo_path in allowed):
            sources[repo_path] = prune_repository(
                repo_path, sources[repo_path], module_id=module_id,
                code_owned=set(functions[2]) | read_ids,
                business_sources={name: text for name, text in sources.items() if name != repo_path},
            )
        for target, source in sources.items():
            if source != files.get(target, "") and (allowed is None or target in allowed):
                changed[target] = source
    return changed


def module_write_implementation_ownership(
    module_id: str, manifest: dict[str, Any], *, app_build_plan: Any, data_contract: Any,
    subscription_contract: Any = None, access_policy: Any = None, design_surface_map: Any = None,
) -> dict[str, list[str]]:
    """Project the compiler's write ownership into ServiceAgent's admitted task context."""
    from mozaiksai.core.workflow.generator_support.module_role_grants import (
        approved_module_role_permissions,
    )

    plan, contract = detach(app_build_plan), detach(data_contract)
    result: dict[str, list[str]] = {"code_owned": [], "authored": []}
    if not isinstance(plan, dict):
        return result
    role_permissions = approved_module_role_permissions(
        access_policy, data_contract=contract, design_surface_map=design_surface_map,
    ).get(module_id, {})
    actions = manifest.get("actions") or []
    read_ids = _canonical_read_ids(module_id, plan, contract)
    result["code_owned"].extend(reviewed_read_grant_actions(
        module_id, _owned_collections(module_id, plan, contract), design_surface_map, manifest,
    ))
    for collection in _write_collections(module_id, plan, contract):
        authored = _uses_authored_writes(
            module_id, collection, actions, read_ids,
            subscription_contract=subscription_contract, role_permissions=role_permissions,
        )
        result["authored" if authored else "code_owned"].extend(
            canonical_write_action_id(collection["entity"], operation) for operation in canonical_write_operations(collection)
        )
    return result


__all__ = [
    "close_module_actions",
    "code_owned_schema_paths",
    "collection_record_shape",
    "custom_change_failures",
    "disabled_update_helpers",
    "auth_contract_scopes",
    "materialize_module_actions",
    "module_write_implementation_ownership",
    "materialize_module_schemas",
    "materialize_module_write_implementations",
    "materialize_task_module_schemas",
    "render_module_schemas",
    "rendered_schema_names",
    "validate_write_hooks",
    "versioned_service_inputs",
]
