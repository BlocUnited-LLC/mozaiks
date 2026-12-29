"""Bounded test inputs for the existing contained app observer, never app policy."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, NamedTuple, Self

import yaml
from jsonschema import Draft7Validator
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from mozaiksai.core.runtime.app.auth_contract import AppAuthContract
from mozaiksai.core.runtime.composition.schema_validation import validate_json_schema
from mozaiksai.core.runtime.persistence.collection_writes import (
    EXPECTED_UPDATED_AT,
    generated_lookup_id,
    versioned_record_target,
)
from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.semantics.closed_contract_schema import import_closed_contract_schema
from mozaiksai.core.semantics.closed_contracts import ObjectContract, ScalarContract
from mozaiksai.core.workflow.path_ownership import normalize_owned_paths

from .data_contract_fields import read_lookup_field, record_id_field
from .module_action_inventory import (
    _selected_packs,
    canonical_read_action_id,
    canonical_write_action_id,
    pack_module_templates,
)

SCHEMA_VERSION = "mozaiks.module_smoke_fixtures.v1"
MAX_FIXTURE_BYTES = 131072
_FIXTURE_PATH = re.compile(r"modules/[A-Za-z_][A-Za-z0-9_]*/contracts/fixtures\.yaml")
_Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
_Role = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9_]*$")]
_Roles = Annotated[list[_Role], Field(max_length=16)]


class _FixtureModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _unique(values: list[str], label: str) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"smoke fixture repeats {label}")


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    _unique([key for key, _ in pairs], "literal object property")
    return dict(pairs)


def _literal(value: str) -> Any:
    def reject_constant(_value: str) -> Any:
        raise ValueError("smoke fixture literals require finite JSON values")

    try:
        result = json.loads(value, object_pairs_hook=_json_object, parse_constant=reject_constant)
    except RecursionError as exc:
        raise ValueError("smoke fixture literal exceeds the JSON nesting bound") from exc
    stack = [(result, 0)]
    nodes = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > 256 or depth > 8:
            raise ValueError("smoke fixture literal exceeds depth or node bounds")
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("smoke fixture literals require finite JSON values")
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return result


class SmokeFixtureParam(_FixtureModel):
    field: _Name
    source: Literal["literal", "response", "actor_subject", "relative_date", "relative_datetime", "record"]
    value_json: Annotated[str, Field(max_length=4096)] | None = None
    step_id: _Name | None = None
    response_path: Annotated[list[_Name], Field(min_length=1, max_length=8)] | None = None
    offset_days: Annotated[int, Field(ge=-3650, le=3650)] | None = None
    record_field: _Name | None = None

    @model_validator(mode="after")
    def source_fields(self) -> Self:
        fields = {"value_json", "step_id", "response_path", "offset_days", "record_field"}
        required = {
            "literal": {"value_json"}, "response": {"step_id", "response_path"},
            "actor_subject": set(), "relative_date": {"offset_days"},
            "relative_datetime": {"offset_days"}, "record": {"record_field"},
        }[self.source]
        supplied = {name for name in fields if getattr(self, name) is not None}
        if supplied != required:
            raise ValueError(f"smoke fixture source {self.source!r} requires exactly {sorted(required)}")
        if self.value_json is not None:
            _literal(self.value_json)
        return self


_Params = Annotated[list[SmokeFixtureParam], Field(max_length=64)]


class SmokeFixtureSetup(_FixtureModel):
    id: _Name
    module: _Name
    action: _Name
    roles: _Roles
    params: _Params

    @model_validator(mode="after")
    def unique_inputs(self) -> Self:
        _unique(self.roles, "setup role")
        _unique([param.field for param in self.params], "setup input field")
        return self


class ModuleSmokeFixture(_FixtureModel):
    action: _Name
    roles: _Roles
    setup: Annotated[list[SmokeFixtureSetup], Field(max_length=24)]
    params: _Params

    @model_validator(mode="after")
    def unique_inputs(self) -> Self:
        _unique(self.roles, "target role")
        _unique([step.id for step in self.setup], "setup id")
        _unique([param.field for param in self.params], "target input field")
        return self


class ModuleSmokeFixtures(_FixtureModel):
    schema_version: Literal["mozaiks.module_smoke_fixtures.v1"]
    fixtures: Annotated[list[ModuleSmokeFixture], Field(min_length=1, max_length=64)]

    @model_validator(mode="after")
    def unique_targets(self) -> Self:
        _unique([fixture.action for fixture in self.fixtures], "target action")
        if sum(len(fixture.setup) for fixture in self.fixtures) > 128:
            raise ValueError("module smoke fixtures exceed the total setup bound")
        return self


def parse_module_smoke_fixtures(payload: Any) -> ModuleSmokeFixtures:
    """Validate the finite document before deterministic YAML materialization."""
    stack = [(payload, 0)]
    nodes = 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if depth > 16 or nodes > 16384:
            raise ValueError("module smoke fixtures exceed document depth or node bounds")
        if isinstance(value, dict):
            stack.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)
    try:
        size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except TypeError as exc:
        raise ValueError("module smoke fixtures require JSON-compatible values") from exc
    if size > MAX_FIXTURE_BYTES:
        raise ValueError("module smoke fixtures exceed the byte bound")
    return ModuleSmokeFixtures.model_validate(payload)


def _generated_fixture_rows(payload: Any) -> list[ModuleSmokeFixture]:
    """Bind local setup labels only when every reference has one exact earlier producer."""
    if payload is None:
        return []
    try:
        return parse_module_smoke_fixtures(payload).fixtures
    except ValidationError as exc:
        if not all(error["type"] == "string_pattern_mismatch" and error["loc"][-1] in {"id", "step_id"}
                   for error in exc.errors()):
            raise
    document = deepcopy(payload)
    for fixture in document["fixtures"]:
        earlier: dict[str, str] = {}
        for step in [*fixture["setup"], fixture]:
            for param in step["params"]:
                if param["source"] == "response":
                    source = param.get("step_id")
                    if source not in earlier:
                        raise ValueError("smoke fixture response requires an exact earlier setup id")
                    param["step_id"] = earlier[source]
            if step is fixture:
                continue
            label = step["id"]
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*", label):
                raise ValueError("smoke fixture setup id must be an identifier with optional internal hyphens")
            canonical = label.replace("-", "_")
            if canonical in earlier.values():
                raise ValueError("smoke fixture setup ids collide after normalization")
            earlier[label] = step["id"] = canonical
    return parse_module_smoke_fixtures(document).fixtures


def _first_page_inputs(
    module: str, action: Mapping[str, Any], fixture: ModuleSmokeFixture,
) -> list[SmokeFixtureParam]:
    """Complete only a standard first-page request, never infer a filter or access grant."""
    from .code_files import _materialize_schema_contract
    from .page_data_bindings import _server_table_contract_error
    from .page_plan_utils import DATA_TABLE_DEFAULT_PAGE_SIZE

    if (fixture.roles or fixture.setup or action.get("permissions") != [] or action.get("entitlement_gate")
            or action.get("api_surface") not in {None, "public_readonly"}):
        return []
    owner = f"{module}/{fixture.action}"
    schema = _materialize_schema_contract(action["input_schema"], closed_request=True, where=f"{owner}.input_schema")
    query = {"page": 1, "page_size": DATA_TABLE_DEFAULT_PAGE_SIZE, "search": ""}
    required = set(schema.get("required") or [])
    supplied = {param.field for param in fixture.params}
    if (set(schema.get("properties") or {}) != query.keys() or not required - supplied
            or not supplied <= query.keys()):
        return []
    for param in fixture.params:
        if param.source != "literal" or param.value_json is None:
            return []
        query[param.field] = _literal(param.value_json)
    size = query["page_size"]
    if (type(size) is not int or not 1 <= size <= 100 or type(query["page"]) is not int
            or query["page"] != 1 or query["search"] != ""):
        return []
    config = {"data_key": "items", "total_key": "total", "page_size": size}
    output = _materialize_schema_contract(action["output_schema"], where=f"{owner}.output_schema")
    contract = {"input_schema": schema, "output_schema": output}
    if _server_table_contract_error(config, contract):
        return []
    request = {key: value for key, value in query.items() if key in required | supplied}
    if validate_json_schema(request, schema) is not None:
        return []
    return [
        SmokeFixtureParam(field=field, source="literal", value_json=json.dumps(value))
        for field, value in request.items() if field not in supplied
    ]


def complete_generated_fixtures(
    bundle: dict[str, Any], collections: list[dict[str, Any]], gates: Mapping[str, str],
) -> None:
    """Complete the detached initial module candidate before version binding and strict admission."""
    fixtures = _generated_fixture_rows(bundle.get("fixtures_yaml"))
    targets = {fixture.action: fixture for fixture in fixtures}
    actions = {action["id"]: action for action in bundle["module_yaml"]["actions"]}
    for collection in collections:
        name = canonical_read_action_id(collection["name"], "list")
        create = canonical_write_action_id(collection["entity"], "create")
        if name in gates or name not in actions or create not in actions:
            continue
        fixture = targets.get(name) or ModuleSmokeFixture(action=name, roles=[], setup=[], params=[])
        extra = _first_page_inputs(bundle["module_id"], actions[name], fixture)
        if extra:
            fixture.params.extend(extra)
            if name not in targets:
                fixtures.append(fixture)
    if fixtures:
        bundle["fixtures_yaml"] = {
            "schema_version": SCHEMA_VERSION,
            "fixtures": [fixture.model_dump(mode="json", exclude_unset=True) for fixture in fixtures],
        }


def bind_record_versions(
    module: str, payload: Any, selectors: Mapping[str, str], item_actions: Mapping[str, str],
) -> dict[str, Any]:
    """Take the precondition from exactly the response or record that supplied the id."""
    document = parse_module_smoke_fixtures(payload)
    for fixture in document.fixtures:
        earlier: dict[str, SmokeFixtureSetup] = {}
        steps: list[SmokeFixtureSetup | ModuleSmokeFixture] = [*fixture.setup, fixture]
        for step in steps:
            key = selectors.get(step.action)
            if key and (isinstance(step, ModuleSmokeFixture) or step.module == module):
                params = {param.field: param for param in step.params}
                identity = params.get(key)
                field = EXPECTED_UPDATED_AT
                if (identity and identity.source == "response" and identity.step_id and identity.step_id in earlier
                        and identity.response_path and identity.response_path[-1] == key):
                    producer = earlier[identity.step_id]
                    if (producer.module == module and item_actions.get(producer.action) == key
                            and identity.response_path in ([key], ["item", key])):
                        # A saved task may already contain the flat version derived
                        # from this exact ID. Move only the matching pair together.
                        identity.response_path = ["item", key]
                        version = params.get(field)
                        if (version and version.source == "response" and version.step_id == identity.step_id
                                and version.response_path == ["updated_at"]):
                            version.response_path = ["item", "updated_at"]
                    binding = SmokeFixtureParam(
                        field=field, source="response", step_id=identity.step_id,
                        response_path=[*identity.response_path[:-1], "updated_at"],
                    )
                elif (isinstance(step, SmokeFixtureSetup) and identity
                      and identity.source == "record" and identity.record_field == key):
                    binding = SmokeFixtureParam(field=field, source="record", record_field="updated_at")
                else:
                    raise ValueError(f"{module}/{step.action}: bind {key} to an earlier record with its updated_at")
                if field not in params:
                    step.params.append(binding)
                elif params[field] != binding:
                    raise ValueError(f"{module}/{step.action}: bind {field} to the same record as {key}")
            if isinstance(step, SmokeFixtureSetup):
                earlier[step.id] = step
    return document.model_dump(mode="json", exclude_unset=True)


def _schema_at(schema: Mapping[str, Any], path: list[str], version_key: str | None = None) -> Mapping[str, Any]:
    current = schema
    for part in path:
        properties = current.get("properties")
        if current.get("type") != "object" or not isinstance(properties, dict) or part not in properties:
            raise ValueError(f"smoke fixture response path {path!r} is not a declared object field")
        # Canonical item schemas leave dates untyped until BSON normalization.
        # Project only the managed precondition on this exact row to its wire type.
        if (version_key and path == ["item", "updated_at"] and part == "updated_at"
                and properties[part] == {} and {version_key, part} <= set(current.get("required", []))):
            return {"type": "string"}
        current = properties[part]
        if not isinstance(current, dict):
            raise ValueError("smoke fixture response path has no declared schema")
    kind = current.get("type")
    if type(kind) is not str or kind not in {"string", "integer", "number", "boolean", "null", "object", "array"}:
        raise ValueError("smoke fixture response field requires one declared type")
    return current


def _compatible(source: Mapping[str, Any], destination: Mapping[str, Any]) -> None:
    source_type, target_type = source.get("type"), destination.get("type")
    if source_type != target_type and (source_type, target_type) != ("integer", "number"):
        raise ValueError("smoke fixture reference type does not match its input field")
    if target_type in {"array", "object"} and source != destination:
        raise ValueError("smoke fixture structured references require the exact input schema")
    if destination.get("enum") and (
        not source.get("enum") or not all(value in destination["enum"] for value in source["enum"])
    ):
        raise ValueError("smoke fixture reference enum does not fit its input field")


class _VersionSource(NamedTuple):
    module: str
    collection: str
    key: str


_Response = tuple[Mapping[str, Any], _VersionSource | None]
_Mutation = tuple[_VersionSource, tuple[str, ...]]


def _validate_params(
    params: list[SmokeFixtureParam], schema: Mapping[str, Any],
    responses: Mapping[str, _Response], record_fields: Mapping[str, Mapping[str, Any]],
    mutation: _Mutation | None,
) -> None:
    import_closed_contract_schema(dict(schema))
    if schema.get("type") != "object":
        raise ValueError("smoke fixture action input must be a closed object")
    properties = schema.get("properties", {})
    supplied = {param.field for param in params}
    if not supplied <= properties.keys() or not set(schema.get("required", [])) <= supplied:
        raise ValueError("smoke fixture params must cover required and only declared input fields")
    for param in params:
        destination = properties[param.field]
        if param.source == "literal":
            if not Draft7Validator(destination).is_valid(_literal(param.value_json or "")):
                raise ValueError(f"smoke fixture literal does not satisfy input field {param.field!r}")
        elif param.source == "response":
            if param.step_id is None or param.step_id not in responses:
                raise ValueError("smoke fixture response must reference an earlier setup step; forward references and cycles are forbidden")
            response, source = responses[param.step_id]
            timestamp_key = None
            if source and mutation and param.field in mutation[1]:
                if source != mutation[0]:
                    raise ValueError("smoke fixture timestamp must reference the same collection")
                timestamp_key = source.key
            _compatible(_schema_at(response, param.response_path or [], timestamp_key), destination)
        elif param.source == "record":
            if param.record_field is None or param.record_field not in record_fields:
                raise ValueError("smoke fixture record source requires a declared field of the canonical get/update/delete target")
            _compatible(record_fields[param.record_field], destination)
        else:
            _compatible({"type": "string"}, destination)


def _validate_roles(roles: list[str], action: Mapping[str, Any], grants: Mapping[str, set[str]], scopes: set[str]) -> None:
    if any(role not in grants for role in roles):
        raise ValueError("smoke fixture names an unknown role")
    required = set(action.get("permissions") or []) - scopes
    held = set().union(*(grants[role] for role in roles)) if roles else set()
    if not required <= held:
        raise ValueError("smoke fixture roles do not grant every required action permission")
    for role in roles:
        other = set().union(*(grants[item] for item in roles if item != role))
        if not (required & grants[role]) - other:
            raise ValueError("smoke fixture role is unrelated or redundant for the action")


def _action(modules: Mapping[str, Mapping[str, Any]], module: str, action: str) -> Mapping[str, Any]:
    matches = [item for item in modules.get(module, {}).get("actions", []) if item.get("id") == action]
    if len(matches) != 1:
        raise ValueError(f"smoke fixture action {module}.{action} must resolve exactly once")
    result: Mapping[str, Any] = matches[0]
    if result.get("api_surface") in {"internal", "admin_internal"}:
        raise ValueError("smoke fixtures cannot invoke internal actions")
    return result


def fixture_record_identity(
    fixture: ModuleSmokeFixture | None, *, collection: Mapping[str, Any],
    operation: Literal["get", "update", "delete"],
) -> tuple[str, str]:
    """Return the declared input and stored field that identify the observed row."""
    if operation not in {"get", "update", "delete"}:
        raise ValueError("smoke fixture record identity requires get, update, or delete")
    stored_field = (read_lookup_field(collection) if operation == "get" else
                    record_id_field(collection, [field["name"] for field in collection.get("fields") or []]))
    input_field = "id" if operation == "get" else stored_field
    if fixture is None:
        return input_field, stored_field
    if operation == "get":
        matches = [binding for binding in fixture.params
                   if binding.source == "record" and binding.record_field == stored_field]
        if len(matches) != 1:
            raise ValueError(
                f"smoke fixture {fixture.action!r} requires exactly one declared input bound with "
                f"source=record and record_field={stored_field!r}; setup results cannot replace the tested row"
            )
        return matches[0].field, stored_field
    binding = next((binding for binding in fixture.params if binding.field == input_field), None)
    if binding is None or binding.source != "record" or binding.record_field != stored_field:
        raise ValueError(
            f"smoke fixture {fixture.action!r} input {input_field!r} requires source=record and "
            f"record_field={stored_field!r}; setup results cannot replace the tested row"
        )
    return input_field, stored_field


_RecordTarget = tuple[dict[str, dict[str, Any]], Mapping[str, Any], Literal["get", "update", "delete"]]


def _record_targets(data_contract: Any) -> dict[tuple[str, str], _RecordTarget]:
    result: dict[tuple[str, str], _RecordTarget] = {}
    for module, kind, collection in iter_data_contract_collections(data_contract, require_complete_ownership=False):
        if kind != "module":
            continue
        fields = {}
        for field in collection.get("fields") or []:
            schema: dict[str, Any] = {"type": {"date": "string", "datetime": "string"}.get(field["type"], field["type"])}
            if field.get("enum"):
                schema["enum"] = field["enum"]
            fields[field["name"]] = schema
        if "_id" in {record_id_field(collection, list(fields)), read_lookup_field(collection)}:
            fields["_id"] = {"type": "string"}
        actions: list[tuple[str, Literal["get", "update", "delete"]]] = [
            (canonical_read_action_id(collection["name"], "get"), "get"),
        ]
        if collection.get("entity"):
            actions.extend([
                (canonical_write_action_id(collection["entity"], "update"), "update"),
                (canonical_write_action_id(collection["entity"], "delete"), "delete"),
            ])
        for action, operation in actions:
            key = module, action
            if key in result:
                raise ValueError("smoke fixture canonical record action has ambiguous collection ownership")
            result[key] = fields, collection, operation
    return result


def _default_read_inputs_compatible(schema: dict[str, Any], operation: str) -> bool:
    """Prove finite defaults without treating descriptive annotations as assertions."""
    if operation == "list":
        # This one concrete input can use the runtime's native schema semantics.
        # Keep references conservative: early input proof must not fetch schemas.
        pending: list[Any] = [schema]
        seen: set[int] = set()
        while pending:
            node = pending.pop()
            if not isinstance(node, (dict, list)) or id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, dict):
                if "$ref" in node:
                    return False
                pending.extend(node.values())
            else:
                pending.extend(node)
        return validate_json_schema({}, schema) is None
    projection = deepcopy(schema)
    stack = [projection]
    visited: set[int] = set()
    while stack:
        node = stack.pop()
        if not isinstance(node, dict) or id(node) in visited:
            continue
        visited.add(id(node))
        node.pop("description", None)
        properties = node.get("properties")
        if isinstance(properties, dict):
            stack.extend(properties.values())
        if "items" in node:
            stack.append(node["items"])
    try:
        contract = import_closed_contract_schema(projection)
    except (TypeError, ValueError):
        return False
    if not isinstance(contract, ObjectContract):
        return False
    required = {prop.name for prop in contract.properties if prop.required}
    identifier = next((prop.contract for prop in contract.properties if prop.name == "id"), None)
    return (isinstance(identifier, ScalarContract) and identifier.kind == "string"
            and identifier.enum is None and not identifier.nullable and required <= {"id"})


def validate_module_fixture_record_identities(
    module_id: str, payload: Any, *, data_contract: Any, manifest: Mapping[str, Any] | None = None,
) -> None:
    """Close observed-row identity and finite read inputs before service work."""
    fixtures = parse_module_smoke_fixtures(payload).fixtures if payload is not None else []
    records = _record_targets(data_contract)
    failures = []
    for fixture in fixtures:
        target = records.get((module_id, fixture.action))
        for step in fixture.setup:
            for setup_binding in step.params:
                if setup_binding.source == "record" and (
                    target is None or target[2] not in {"update", "delete"}
                    or setup_binding.record_field not in target[0]
                ):
                    failures.append(
                        f"{module_id}: setup record source requires a declared field of "
                        "the canonical update/delete target; get/create/list/custom setup has no target row"
                    )
        if target is not None:
            try:
                fixture_record_identity(fixture, collection=target[1], operation=target[2])
            except ValueError as error:
                failures.append(f"{module_id}: {error}")
    if manifest is not None:
        from .code_files import _materialize_schema_contract

        actions = {action["id"]: action for action in manifest.get("actions") or [] if action.get("id")}
        supplied = {fixture.action for fixture in fixtures}
        for (owner, _), (_, collection, operation) in records.items():
            if owner != module_id or operation != "get" or not collection.get("entity"):
                continue
            # The ordinary CRUD observer only owns records whose create action exists.
            create = canonical_write_action_id(collection["entity"], "create")
            if create not in actions:
                continue
            for read in ("get", "list"):
                action_id = canonical_read_action_id(collection["name"], read)
                action = actions.get(action_id)
                if action is None or action.get("api_surface") in {"internal", "admin_internal"}:
                    continue
                if action_id in supplied:
                    continue
                schema = _materialize_schema_contract(
                    action["input_schema"], closed_request=True, where=f"{module_id}/{action_id}.input_schema",
                )
                if _default_read_inputs_compatible(schema, read):
                    continue
                binding = (
                    "Bind exactly one actual declared input with source=record and "
                    f"record_field={read_lookup_field(collection)!r}. " if read == "get" else ""
                )
                default = "{id: string}" if read == "get" else "{}"
                failures.append(
                    f"{module_id}: read {action_id!r} does not admit the observer default {default}; "
                    "declare its exact input bindings in module_contract.fixtures_yaml. "
                    f"{binding}Keep the admitted input schema, permissions and API surface; "
                    "do not rename inputs or invent prerequisite records to satisfy the observer."
                )
    if failures:
        raise ValueError("\n".join(failures))


def _validate_version_source(
    params: list[SmokeFixtureParam], owner: str, action: Mapping[str, Any],
    keys: Mapping[tuple[str, str], _Mutation] | None,
) -> None:
    mutation = (keys or {}).get((owner, action["id"]))
    if mutation is None:
        return
    source, versions = mutation
    key = source.key
    fields = {p.field: p for p in params}
    identity = fields.get(key)
    for version in versions:
        stamp = fields.get(version)
        if identity and stamp and identity.source == stamp.source:
            if identity.source == "record" and identity.record_field == key and stamp.record_field == "updated_at":
                continue
            path = identity.response_path
            if (identity.source == "response" and identity.step_id == stamp.step_id and path and path[-1] == key
                    and stamp.response_path == [*path[:-1], "updated_at"]):
                continue
        raise ValueError(f"{owner}/{action['id']}: bind {version} to the same record as {key}")


def _validate_fixture(
    module: str, fixture: ModuleSmokeFixture, modules: Mapping[str, Mapping[str, Any]],
    grants: Mapping[str, set[str]], scopes: set[str], record_target: _RecordTarget | None,
    version_keys: Mapping[tuple[str, str], _VersionSource] | None = None,
    mutation_keys: Mapping[tuple[str, str], _Mutation] | None = None,
) -> None:
    target = _action(modules, module, fixture.action)
    _validate_roles(fixture.roles, target, grants, scopes)
    responses: dict[str, _Response] = {}
    setup_fields = record_target[0] if record_target and record_target[2] in {"update", "delete"} else {}
    for step in fixture.setup:
        action = _action(modules, step.module, step.action)
        _validate_roles(step.roles, action, grants, scopes)
        _validate_params(step.params, action.get("input_schema", {}), responses, setup_fields,
                         (mutation_keys or {}).get((step.module, step.action)))
        _validate_version_source(step.params, step.module, action, mutation_keys)
        output = action.get("output_schema", {})
        Draft7Validator.check_schema(output)
        responses[step.id] = output, (version_keys or {}).get((step.module, step.action))
    _validate_params(fixture.params, target.get("input_schema", {}), responses, record_target[0] if record_target else {},
                     (mutation_keys or {}).get((module, fixture.action)))
    _validate_version_source(fixture.params, module, target, mutation_keys)
    if record_target:
        fixture_record_identity(fixture, collection=record_target[1], operation=record_target[2])


def parse_pack_smoke_recipe(output: Mapping[str, Any]) -> ModuleSmokeFixtures:
    """A pack supplies canonical probe inputs; the app supplies all role identities."""
    path = output.get("path")
    if output.get("owner") != "generator" or not isinstance(path, str) or not _FIXTURE_PATH.fullmatch(path):
        raise ValueError("smoke_fixtures requires a generator-owned module fixture path")
    document = parse_module_smoke_fixtures(output["smoke_fixtures"])
    if any(fixture.roles or any(step.roles for step in fixture.setup) for fixture in document.fixtures):
        raise ValueError("pack smoke fixtures must leave role selection to the reviewed app")
    return document


class MissingPackSmokeRole(ValueError):
    """A pack's mandatory check cannot run under the app's proposed grants."""


def _pack_smoke_recipes(context: Any) -> Iterator[tuple[str, Mapping[str, Any]]]:
    for pack in _selected_packs(context):
        for contract in pack.contracts:
            for output in contract.get("required_outputs") or []:
                if isinstance(output, Mapping) and output.get("owner") == "generator" and "smoke_fixtures" in output:
                    yield pack.pack_id, output


def _pack_actor_roles(
    module: str, action: str, required: set[str], grants: Mapping[str, set[str]],
) -> list[str]:
    if not required:
        return []
    eligible = [role for role, permissions in grants.items() if required <= permissions]
    if not eligible:
        raise MissingPackSmokeRole(f"no reviewed app role grants the permissions for {module}.{action}")
    return [min(eligible, key=lambda role: (len(grants[role]), role))]


def validate_pack_smoke_roles(
    context: Any, *, module_packs: Mapping[str, str], actions: Mapping[str, Mapping[str, tuple[str, ...]]],
    grants: Mapping[str, set[str]],
) -> None:
    """Check proposed actors before owner review without granting or rendering anything."""
    for pack_id, output in _pack_smoke_recipes(context):
        document = parse_pack_smoke_recipe(output)
        module = output["path"].split("/")[1]
        if module_packs.get(module) != pack_id:
            raise ValueError(f"{output['path']} requires a recipe from the verified module owner")
        for fixture in document.fixtures:
            actors = [(module, fixture.action), *((step.module, step.action) for step in fixture.setup)]
            for owner, action in actors:
                if owner != module or action not in actions[module]:
                    raise ValueError(f"Unknown pack smoke action {owner}.{action} for {module}")
                _pack_actor_roles(owner, action, set(actions[module][action]), grants)


def _bind_pack_smoke_fixtures(
    output: Mapping[str, Any], *, module: str, manifest: Mapping[str, Any], grants: Mapping[str, set[str]], data_contract: Any,
) -> dict[str, Any]:
    """Bind test actors to reviewed roles and validate the same references as the observer."""
    document = parse_pack_smoke_recipe(output)
    modules = {module: manifest}
    records = _record_targets(data_contract)

    def bind(actor: SmokeFixtureSetup | ModuleSmokeFixture, owner: str) -> None:
        required = set(_action(modules, owner, actor.action).get("permissions") or [])
        actor.roles = _pack_actor_roles(owner, actor.action, required, grants)

    for fixture in document.fixtures:
        bind(fixture, module)
        for step in fixture.setup:
            bind(step, step.module)
        _validate_fixture(module, fixture, modules, grants, set(), records.get((module, fixture.action)))
    return document.model_dump(mode="json", exclude_none=True)


def pack_smoke_fixture_task_output(task: Mapping[str, Any], context: Mapping[str, Any]) -> dict[str, Any] | None:
    """Render a new, generator-owned fixture from the selected module owner's recipe."""
    module = task.get("capability_pack_id")
    if not isinstance(module, str) or not module:
        return None
    path = f"modules/{module}/contracts/fixtures.yaml"
    if normalize_owned_paths(task.get("owned_paths")) != (path,) or path in (context.get("generated_files") or {}):
        return None

    recipes = [
        (pack_id, output) for pack_id, output in _pack_smoke_recipes(context) if output.get("path") == path
    ]
    if not recipes:
        return None
    from .design_access_policy import resolve_design_role_projection
    from .module_role_grants import verified_pack_authorization

    owner = verified_pack_authorization(context).module_packs.get(module)
    if len(recipes) != 1 or recipes[0][0] != owner:
        raise ValueError(f"{path} requires a single recipe from the verified module owner")
    manifest = pack_module_templates(context).get(f"modules/{module}/module.yaml")
    if manifest is None or manifest.action_source != "template":
        raise ValueError(f"{path} requires a complete template-owned module action contract")
    _, roles = resolve_design_role_projection(context)
    fixture = _bind_pack_smoke_fixtures(
        recipes[0][1], module=module, manifest=yaml.safe_load(manifest.source),
        grants={role["id"]: set(role["permissions"]) for role in roles}, data_contract=context.get("data_contract"),
    )
    return {"module_contract": {"module_id": module, "fixtures_yaml": fixture}}


def load_module_smoke_fixtures(files: Mapping[str, str | bytes]) -> dict[tuple[str, str], ModuleSmokeFixture]:
    """Close all fixture references against exact bundle contracts before any request."""
    paths = [path for path in files if path.endswith("/contracts/fixtures.yaml")]
    if not paths:
        return {}
    if any(not _FIXTURE_PATH.fullmatch(path) for path in paths):
        raise ValueError("module smoke fixtures require a canonical module companion path")
    modules = {}
    for path, content in files.items():
        match = re.fullmatch(r"modules/([A-Za-z_][A-Za-z0-9_]*)/module\.yaml", path)
        if match:
            manifest = yaml.safe_load(content)
            if not isinstance(manifest, dict) or manifest.get("module", {}).get("id") != match[1]:
                raise ValueError("smoke fixture module identity must match its bundle path")
            modules[match[1]] = manifest
    grants: dict[str, set[str]] = {}
    scopes: set[str] = set()
    if "config/auth.yaml" in files:
        auth = AppAuthContract.model_validate(yaml.safe_load(files["config/auth.yaml"]))
        grants = {role.id: set(role.permissions) for role in auth.authorization.roles}
        scopes = set(auth.frontend.default_scopes)
    records = _record_targets(json.loads(files["data/contract.json"])) if "data/contract.json" in files else {}
    mutation_keys: dict[tuple[str, str], _Mutation] = {}
    version_keys: dict[tuple[str, str], _VersionSource] = {}
    for (module, read), (_, collection, operation) in records.items():
        if operation != "get" or not collection.get("entity"):
            continue
        target = versioned_record_target([collection], [f["name"] for f in collection.get("fields") or []])
        if target is None:
            continue
        source = _VersionSource(module, *target)
        key = source.key
        version_keys[module, read] = source
        for op in ("create", "update"):
            version_keys[module, canonical_write_action_id(collection["entity"], op)] = source
        for action in modules.get(module, {}).get("actions", []):
            required = action.get("input_schema", {}).get("required") or ()
            if key not in required:
                continue
            # A service can require the reviewed date in addition to the
            # precondition consumed by the runtime before handler dispatch.
            versions: tuple[str, ...] = (EXPECTED_UPDATED_AT,) if EXPECTED_UPDATED_AT in required else ()
            if "updated_at" in required and (versions or key == generated_lookup_id(collection)):
                versions += ("updated_at",)
            if not versions:
                continue
            identity = module, action["id"]
            if identity in mutation_keys and mutation_keys[identity] != (source, versions):
                raise ValueError(f"{module}/{action['id']}: ambiguous record version target")
            mutation_keys[identity] = (source, versions)
    result = {}
    for path in sorted(paths):
        content = files[path]
        raw = content.encode("utf-8") if isinstance(content, str) else content
        if not isinstance(raw, bytes) or len(raw) > MAX_FIXTURE_BYTES:
            raise ValueError("module smoke fixtures require bounded UTF-8 text")
        content = raw.decode("utf-8", errors="strict")
        document = parse_module_smoke_fixtures(yaml.safe_load(content))
        module = path.split("/")[1]
        for fixture in document.fixtures:
            _validate_fixture(
                module, fixture, modules, grants, scopes, records.get((module, fixture.action)), version_keys, mutation_keys,
            )
            result[module, fixture.action] = fixture
    if len(result) > 256 or sum(len(fixture.setup) for fixture in result.values()) > 512:
        raise ValueError("app smoke fixtures exceed the total execution bound")
    return result


def resolve_fixture_params(
    bindings: list[SmokeFixtureParam], *, responses: Mapping[str, Any], actor_subject: str,
    record: Mapping[str, Any] | None, now: datetime,
) -> dict[str, Any]:
    """Resolve declared inputs only; the observer validates and executes the request."""
    if not actor_subject or now.tzinfo is None:
        raise ValueError("smoke fixture resolution requires a trusted subject and aware run clock")
    result = {}
    for binding in bindings:
        if binding.source == "literal":
            value = _literal(binding.value_json or "")
        elif binding.source == "response":
            if binding.step_id is None or binding.step_id not in responses:
                raise ValueError("smoke fixture setup response is unavailable")
            value = responses[binding.step_id]
            for part in binding.response_path or []:
                if not isinstance(value, Mapping) or part not in value:
                    raise ValueError("smoke fixture setup response field is unavailable")
                value = value[part]
        elif binding.source == "record":
            if record is None or binding.record_field is None or binding.record_field not in record:
                raise ValueError("smoke fixture target record field is unavailable")
            value = record[binding.record_field]
        elif binding.source == "actor_subject":
            value = actor_subject
        else:
            moment = now.astimezone(UTC) + timedelta(days=binding.offset_days or 0)
            value = moment.date().isoformat() if binding.source == "relative_date" else moment.isoformat()
        result[binding.field] = deepcopy(value)
    return result
