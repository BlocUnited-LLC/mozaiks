"""Construct secure canonical reads from approved entity ownership declarations."""
from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import Any

import yaml

from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import (
    _materialize_schema_contract,
    _unwrap_output_envelope,
    extract_code_file_map_from_payload,
)
from mozaiksai.core.workflow.generator_support.data_contract_fields import (
    CANONICAL_FIELD_TYPES,
    DATE_FIELD_TYPES,
    read_lookup_field,
    record_id_field,
)
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    all_module_actions,
    canonical_read_action_id,
    unapproved_module_actions_error,
)
from mozaiksai.core.workflow.generator_support.module_authored_code import (
    base_handler_class,
    canonical_handler_class,
    parse_rendered_python,
    source_lines,
    syntax_error_diagnostic,
)
from mozaiksai.core.workflow.generator_support.module_policy import render_module_policy
from mozaiksai.core.workflow.generator_support.module_role_grants import (
    apply_module_role_permissions,
    approved_module_role_permissions,
)

# Every canonical type except the logical date types is also a JSON Schema type.
_JSON_RECORD_TYPES = frozenset(CANONICAL_FIELD_TYPES) - DATE_FIELD_TYPES


def _property(name: str, kind: str, *, required: bool = False) -> dict[str, Any]:
    return {
        "name": name, "type": kind, "required": required,
        "description": None, "enum_values": None,
        "items_type": "object" if kind == "array" else None,
    }


def _schema(properties: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "description": None, "items_type": None}


def _record_response_schema(collection: dict[str, Any], *, revision_optional_updated_at: bool) -> dict[str, Any]:
    """Declare exactly the fields projected by the canonical read service."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    for field in collection.get("fields") or []:
        name = field["name"]
        kind = "string" if name == "_id" else field.get("type")
        declaration: dict[str, Any] = {}
        if kind in _JSON_RECORD_TYPES:
            declaration["type"] = [kind, "null"] if field.get("nullable") else kind
        # Logical storage types outside JSON Schema keep their declared names;
        # the page compiler needs field identity, not an invented wire encoding.
        if field.get("enum"):
            declaration["enum"] = [*field["enum"], *([None] if field.get("nullable") else [])]
        properties[name] = declaration
        optional_timestamp = revision_optional_updated_at and name == "updated_at" and kind in DATE_FIELD_TYPES
        if field.get("required") and not optional_timestamp:
            required.append(name)
    if "_id" in {record_id_field(collection, list(properties)), read_lookup_field(collection)}:
        properties["_id"] = {"type": "string"}
        if "_id" not in required:
            required.append("_id")
    result: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        result["required"] = required
    return result


def _read_action(collection: dict[str, Any], operation: str, revision_timestamp_reads: set[str]) -> dict[str, Any]:
    collection_name = collection["name"]
    action_id = canonical_read_action_id(collection_name, operation)
    is_list = operation == "list"
    record = _record_response_schema(collection, revision_optional_updated_at=action_id in revision_timestamp_reads)
    return {
        "id": action_id,
        "description": (
            f"List {collection_name} within the requesting principal's declared data scope. "
            "Return items and total; apply page and page_size after counting scoped records."
            if is_list else
            f"Get one {collection_name} record by id within the requesting principal's declared data scope."
        ),
        "handler_method": action_id,
        "api_surface": None,
        "input_schema": _schema(
            [_property("page", "integer"), _property("page_size", "integer"), _property("search", "string")]
            if is_list else [_property("id", "string", required=True)]
        ),
        "output_schema": {
            "type": "object",
            "properties": {"items": {"type": "array", "items": record}, "total": {"type": "integer"}}
            if is_list else {"item": record},
            "required": ["items", "total"] if is_list else ["item"],
        },
        "permissions": [],
        "emits": [],
        "entitlement_gate": None,
        "ask_context_safe": False,
    }


def _owned_collections(module_id: str, plan: dict[str, Any], data_contract: Any) -> list[dict[str, Any]]:
    packs = [
        pack for pack in plan.get("capability_packs") or []
        if isinstance(pack, dict) and pack.get("capability_pack_id") == module_id
        and pack.get("capability_source") == "generated_module"
    ]
    if not packs:
        return []
    if len(packs) != 1:
        raise ValueError(f"{module_id}: read action closure requires one owning capability pack")
    collections = [
        collection for owner, kind, collection in iter_data_contract_collections(data_contract or {})
        if owner == module_id and kind == "module"
    ]
    if not collections:
        return []  # Nonpersistent modules and managed facades have no canonical entity reads.
    # Validate owner fields and tenancy using the same compiler that renders policy.py.
    render_module_policy(module_id, collections)
    approved_entities = set(packs[0].get("primary_entities") or [])
    for collection in collections:
        canonical_read_action_id(collection.get("name") or "", "list")
        entity = collection.get("entity")
        if not isinstance(entity, str) or entity not in approved_entities:
            raise ValueError(
                f"{module_id}: collection {collection.get('name')!r} must declare entity as one of "
                f"primary_entities: {sorted(approved_entities)!r}; collection names are not entity mappings"
            )
    return list(collections)


def _protected_writes(
    actions: list[dict[str, Any]], canonical_ids: set[str], *, module_id: str, subscription_contract: Any,
) -> bool:
    approved = detach(subscription_contract) or {}
    if any(
        update.get("module_id") == module_id and update.get("action_id") not in canonical_ids
        and update.get("entitlement_gate")
        for update in approved.get("module_contract_updates") or []
    ):
        return True
    return any(
        action.get("id") not in canonical_ids
        and (action.get("permissions") or action.get("entitlement_gate")
             or action.get("api_surface") in {"internal", "admin_internal"})
        for action in actions
    )


def _authored_app_wide_access(action: dict[str, Any]) -> bool:
    """Keep explicit app-wide access choices outside canonical read construction."""
    return bool(
        action.get("permissions") or action.get("api_surface") is not None
        or action.get("handler_method") != action.get("id")
    )


def _uses_authored_read(
    collection: Mapping[str, Any], action: dict[str, Any] | None, *, protected_writes: bool,
) -> bool:
    return collection["tenancy"] == "app_wide" and (
        protected_writes or (action is not None and _authored_app_wide_access(action))
    )


def module_read_implementation_ownership(
    module_id: str, manifest: dict[str, Any], *, app_build_plan: Any, data_contract: Any,
    subscription_contract: Any = None,
) -> dict[str, list[str]]:
    """Project the read compiler's ownership into the admitted service task."""
    plan, contract = detach(app_build_plan), detach(data_contract)
    result: dict[str, list[str]] = {"code_owned": [], "authored": []}
    if not isinstance(plan, dict):
        return result
    collections = _owned_collections(module_id, plan, contract)
    actions = manifest.get("actions") or []
    action_map = {action["id"]: action for action in actions}
    canonical_ids = {
        canonical_read_action_id(collection["name"], operation)
        for collection in collections for operation in ("get", "list")
    }
    protected = _protected_writes(
        actions, canonical_ids, module_id=module_id, subscription_contract=subscription_contract,
    )
    for collection in collections:
        for operation in ("get", "list"):
            action_id = canonical_read_action_id(collection["name"], operation)
            authored = _uses_authored_read(collection, action_map.get(action_id), protected_writes=protected)
            result["authored" if authored else "code_owned"].append(action_id)
    return result


def _close_manifest(
    module_id: str, manifest: dict[str, Any], plan: dict[str, Any], contract: Any, subscription_contract: Any,
    design_surface_map: Any, role_permissions: dict[str, str],
) -> None:
    collections = _owned_collections(module_id, plan, contract)
    if not collections:
        return
    actions = manifest.setdefault("actions", [])
    existing = {action["id"]: action for action in actions if action.get("id")}
    canonical_ids = {
        canonical_read_action_id(collection["name"], operation)
        for collection in collections for operation in ("get", "list")
    }
    protected = _protected_writes(
        actions, canonical_ids, module_id=module_id, subscription_contract=subscription_contract,
    )
    diagnostics = []
    for collection in sorted(collections, key=lambda item: item["name"]):
        reviewed_reads = any(canonical_read_action_id(collection["name"], operation) in role_permissions
                             for operation in ("get", "list"))
        if collection["tenancy"] != "app_wide" or not (protected or reviewed_reads):
            continue
        for operation in ("get", "list"):
            action_id = canonical_read_action_id(collection["name"], operation)
            prior = existing.get(action_id)
            if prior is None or not {
                "handler_method", "input_schema", "output_schema", "permissions", "api_surface",
            }.issubset(prior):
                diagnostics.append(
                    f"{module_id}: app_wide collection {collection['name']!r} has "
                    f"{'protected writes' if protected else 'approved read grants'}; "
                    f"explicitly declare {action_id!r} in module.yaml.actions with handler_method, "
                    "input_schema, output_schema, permissions (use [] only for deliberate unrestricted "
                    "role access), and api_surface (null, public, public_readonly, internal, or admin_internal)."
                )
    if diagnostics:
        surface_map = detach(design_surface_map) or {}
        approved = all_module_actions({
            "design_surface_map": {"surfaces": [surface for surface in surface_map.get("surfaces") or []
                                                 if surface.get("surface_id") == module_id]},
            "data_contract": contract,
        })
        if unapproved := unapproved_module_actions_error(module_id, existing, approved):
            diagnostics.append(unapproved)
        diagnostics.append("Canonical reads remain free of paid gates; declare paid behavior as a separate custom read.")
        raise ValueError(" ".join(diagnostics))
    revision_timestamp_reads = set((plan.get("revision_optional_updated_at_reads") or {}).get(module_id, []))
    for collection in collections:
        for operation in ("get", "list"):
            action = _read_action(collection, operation, revision_timestamp_reads)
            prior = existing.get(action["id"])
            if _uses_authored_read(collection, prior, protected_writes=protected):
                continue
            # Canonical owner-scoped reads never inherit roles from sibling writes.
            # Preserve authored gates so the gate compiler can reject forbidden read gates.
            if prior is not None:
                action["entitlement_gate"] = prior.get("entitlement_gate")
                prior.clear()
                prior.update(action)
            else:
                actions.append(action)
                existing[action["id"]] = action


def close_module_read_actions(
    payload: Any, *, app_build_plan: Any, data_contract: Any = None, design_surface_map: Any = None,
    subscription_contract: Any = None, access_policy: Any = None,
) -> Any:
    """Return detached output with every owned entity's canonical list/get declared."""
    output = _unwrap_output_envelope(detach(payload))
    plan = detach(app_build_plan)
    if not isinstance(output, dict) or not isinstance(plan, dict):
        return output
    contract = detach(data_contract)
    if contract is not None and not isinstance(contract, dict):
        raise ValueError("Read action closure requires a structured data_contract")
    bundle = output.get("module_contract")
    if not isinstance(bundle, dict):
        files = extract_code_file_map_from_payload(output)
        changes = materialize_module_read_actions(
            files, app_build_plan=plan, data_contract=contract, design_surface_map=design_surface_map,
            subscription_contract=subscription_contract,
            access_policy=access_policy,
        )
        if changes:
            files.update(changes)
            output["code_files"] = [{"filename": path, "content": content} for path, content in sorted(files.items())]
        return output
    manifest = bundle.get("module_yaml")
    if not isinstance(manifest, dict):
        return output
    module_id = str(bundle.get("module_id") or "")
    if manifest.get("module", {}).get("id") != module_id:
        raise ValueError("Read action closure requires matching module_contract and module.yaml identities")
    role_permissions = approved_module_role_permissions(
        access_policy, data_contract=contract, design_surface_map=design_surface_map,
    ).get(module_id, {})
    apply_module_role_permissions(manifest, role_permissions)
    _close_manifest(module_id, manifest, plan, contract, subscription_contract, design_surface_map, role_permissions)
    # Canonical owner reads replace authored declarations. Restore only their
    # explicitly reviewed grants; sibling write grants never authorize reads.
    apply_module_role_permissions(manifest, role_permissions)
    # Approved custom actions are checked once both canonical families are closed
    # (module_write_actions.close_module_actions), so DesignDocs may omit code-owned writes.
    return output


def materialize_module_read_actions(
    files_map: Mapping[str, str], *, app_build_plan: Any, data_contract: Any = None,
    design_surface_map: Any = None,
    subscription_contract: Any = None, access_policy: Any = None,
) -> dict[str, str]:
    """Render closed module manifests when assembling an admitted app bundle."""
    changed: dict[str, str] = {}
    if app_build_plan is None:
        return changed
    for path, content in files_map.items():
        match = re.fullmatch(r"modules/([^/]+)/module\.yaml", path)
        if not match:
            continue
        manifest = yaml.safe_load(content)
        if not isinstance(manifest, dict):
            raise ValueError(f"{path}: module manifest must be an object")
        payload = {"module_contract": {"module_id": match[1], "module_yaml": manifest}}
        closed = close_module_read_actions(
            payload, app_build_plan=app_build_plan, data_contract=data_contract,
            design_surface_map=design_surface_map,
            subscription_contract=subscription_contract,
            access_policy=access_policy,
        )
        expanded = closed["module_contract"]["module_yaml"]
        for action in expanded.get("actions") or []:
            for key in ("input_schema", "output_schema"):
                if isinstance(action.get(key), dict):
                    action[key] = _materialize_schema_contract(
                        action[key], closed_request=key == "input_schema",
                        where=f"{match[1]}/{action.get('id', '<unnamed>')}.{key}",
                    )
        if expanded != manifest:
            changed[path] = yaml.safe_dump(expanded, sort_keys=False, allow_unicode=True)
    return changed


def _replace_functions(
    source: str, functions: dict[str, str], *, path: str, class_name: str | None = None,
) -> str:
    """Replace only compiler-owned functions, preserving authored code and comments.

    Rendered functions take the indentation the authored class body uses
    (tabs, two spaces, ...); a one-line class body is moved onto its own line
    first. Authored ``source`` that does not parse is rejected with its path and
    line; a rendered result that does not parse is a builder defect
    (``RenderedPythonError``) naming the path, line and rendered snippet.
    """
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as exc:
        raise ValueError(syntax_error_diagnostic(path, source, exc)) from exc
    class_node = None
    if class_name is not None:
        class_node = _class_named(tree, class_name, path)
        if class_node is None:
            if source.strip():
                raise ValueError(
                    f"{path}: define class {class_name} in this file; an import or re-export "
                    "does not define the required workspace handler. If base_handler.py is owned, "
                    "import its distinct base class and declare the workspace subclass here, "
                    "preserving custom action dispatch in the base. Code adds canonical methods "
                    "to the declared workspace class."
                )
            constructed = f"class {class_name}:\n" + "\n".join(
                "\n".join("    " + line if line else "" for line in function.splitlines()) + "\n"
                for function in functions.values()
            )
            parse_rendered_python(path, constructed)
            return constructed
        if _shares_line_with_header(source, class_node):
            source = _body_on_its_own_line(source, class_node)
            class_node = _class_named(parse_rendered_python(path, source), class_name, path)
            assert class_node is not None
    body = class_node.body if class_node else tree.body
    lines = source_lines(source)

    def indentation(lineno: int) -> str:
        match = re.match(r"[ \t]*", lines[lineno - 1])
        return match.group() if match else ""

    edits: list[tuple[int, int, list[str]]] = []
    remaining = dict(functions)
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in functions:
            if node.name not in remaining:
                raise ValueError(f"{path}:{node.lineno}: duplicate definition of compiler-owned method {node.name!r}")
            rendered = remaining.pop(node.name)
            indent = indentation(node.lineno)
            start = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)]) - 1
            edits.append((start, node.end_lineno or node.lineno, [
                indent + line + "\n" if line else "\n" for line in rendered.splitlines()
            ]))
    if remaining:
        indent = indentation(body[0].lineno) if class_node else ""
        insertion = class_node.end_lineno if class_node else len(lines)
        assert insertion is not None
        rendered_lines = ["\n"]
        for rendered in remaining.values():
            rendered_lines.extend(indent + line + "\n" if line else "\n" for line in rendered.splitlines())
            rendered_lines.append("\n")
        edits.append((insertion, insertion, rendered_lines))
        if class_node:
            for node in body:
                # A placeholder `pass` alone on its line goes once the class has methods.
                if isinstance(node, ast.Pass) and lines[node.lineno - 1].split("#", 1)[0].strip() == "pass":
                    edits.append((node.lineno - 1, node.end_lineno or node.lineno, []))
    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = replacement
    rendered_source = "".join(lines)
    parse_rendered_python(path, rendered_source)
    return rendered_source


def _class_named(tree: ast.Module, class_name: str, path: str) -> ast.ClassDef | None:
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name]
    if len(classes) > 1:
        raise ValueError(f"{path}:{classes[1].lineno}: duplicate definition of handler class {class_name!r}")
    return classes[0] if classes else None


def _shares_line_with_header(source: str, class_node: ast.ClassDef) -> bool:
    """True for ``class Handler: pass``: the body starts on the line its header ends."""
    first = class_node.body[0]
    line = source_lines(source)[first.lineno - 1].encode("utf-8")
    return bool(line[:first.col_offset].strip())


def _body_on_its_own_line(source: str, class_node: ast.ClassDef) -> str:
    """Move a one-line class body below its header, one level in from the class."""
    lines = source_lines(source)
    first = class_node.body[0]
    line = lines[first.lineno - 1].encode("utf-8")
    header, body = line[:first.col_offset].decode("utf-8").rstrip(), line[first.col_offset:].decode("utf-8")
    match = re.match(r"[ \t]*", lines[class_node.lineno - 1])
    class_indent = match.group() if match else ""
    lines[first.lineno - 1] = f"{header}\n{class_indent}    {body}"
    return "".join(lines)


def _read_functions(module_id: str, collection: dict[str, Any], operation: str) -> tuple[str, str, str]:
    name = collection["name"]
    method = canonical_read_action_id(name, operation)
    params = "page=1, page_size=20, search=None" if operation == "list" else "id"
    arguments = "page=page, page_size=page_size, search=search" if operation == "list" else "id=id"
    handler = (
        f"async def {method}(self, ctx, *, {params}):\n"
        "    from . import service\n"
        f"    return await service.{method}(ctx, {arguments})\n"
    )
    response_fields = [field["name"] for field in collection.get("fields") or []]
    if "_id" in {record_id_field(collection, response_fields), read_lookup_field(collection)} and "_id" not in response_fields:
        response_fields.append("_id")
    service = (
        f"async def {method}(ctx, *, {params}):\n"
        "    from . import repo\n"
        f"    result = await repo.{method}(ctx, {arguments})\n"
        f"    fields = {response_fields!r}\n"
    )
    if operation == "list":
        service += (
            "    items = [{field: str(record[field]) if field == '_id' else record[field] "
            "for field in fields if field in record} for record in result['items']]\n"
            "    return {'items': items, 'total': result['total']}\n"
        )
    else:
        service += (
            "    record = result['item']\n"
            "    item = {field: str(record[field]) if field == '_id' else record[field] "
            "for field in fields if field in record}\n"
            "    return {'item': item}\n"
        )
    repo = f"async def {method}(ctx, *, {params}):\n"
    if operation == "list":
        # The contract's search_fields, else every string field.
        searchable = list(collection.get("search_fields") or [
            field["name"] for field in collection.get("fields") or [] if field.get("type") == "string"
        ])
        repo += (
            "    import re\n"
            "    page = max(1, int(page))\n"
            "    page_size = max(1, min(100, int(page_size)))\n"
            "    filters = {}\n"
            f"    search_fields = {searchable!r}\n"
            "    if search and search_fields:\n"
            "        filters['$or'] = [{field: {'$regex': re.escape(str(search)), '$options': 'i'}} "
            "for field in search_fields]\n"
            f"    collection = ctx.persistence.collection({module_id!r}, {name!r})\n"
            "    total = await collection.count(filters)\n"
            "    records = await collection.aggregate([{'$match': filters}, {'$sort': {'_id': 1}}, "
            "{'$skip': (page - 1) * page_size}, {'$limit': page_size}])\n"
            "    return {'items': records, 'total': total}\n"
        )
    else:
        lookup = read_lookup_field(collection)
        repo += f"    filters = {{{lookup!r}: id}}\n"
        if lookup == "_id":
            repo += (
                "    from bson import ObjectId\n"
                "    if ObjectId.is_valid(id):\n"
                "        filters = {'_id': {'$in': [id, ObjectId(id)]}}\n"
            )
        repo += (
            f"    collection = ctx.persistence.collection({module_id!r}, {name!r})\n"
            "    record = await collection.find_one(filters)\n"
            "    if record is None:\n"
            "        from mozaiksai.core.runtime import ModuleRecordNotFoundError\n"
            "        raise ModuleRecordNotFoundError('Record not found')\n"
            "    return {'item': record}\n"
        )
    return handler, service, repo


def _initial_handler(module_id: str, manifest: dict[str, Any], files: Mapping[str, str]) -> str:
    """Bind the empty workspace subclass to the admitted manifest and actual authored base."""
    name = canonical_handler_class(module_id, manifest["module"].get("handler"))
    base = base_handler_class(name)
    path = f"modules/{module_id}/backend/base_handler.py"
    source = files.get(path, "")
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as exc:
        raise ValueError(syntax_error_diagnostic(path, source, exc)) from exc
    if _class_named(tree, base, path) is None:
        raise ValueError(f"{path}: define class {base} for the generated {name} workspace handler")
    return (
        f"from .base_handler import {base}\n\n\n"
        f"class {name}({base}):\n"
        '    """Workspace extensions."""\n'
    )


def materialize_module_read_implementations(
    files: Mapping[str, str], *, app_build_plan: Any, data_contract: Any = None,
    owned_paths: list[str] | set[str] | None = None,
    subscription_contract: Any = None,
) -> dict[str, str]:
    """Compile canonical handler/service/repo functions within task-owned paths.

    Supply admitted module manifests alongside the task's candidate sources.
    Scope ``owned_paths`` before task ownership validation; omit it at assembly.
    """
    plan = detach(app_build_plan)
    if not isinstance(plan, dict):
        return {}
    contract = detach(data_contract)
    changed: dict[str, str] = {}
    allowed = set(owned_paths) if owned_paths is not None else None
    for path, content in files.items():
        match = re.fullmatch(r"modules/([^/]+)/module\.yaml", path)
        if not match:
            continue
        module_id = match[1]
        manifest = yaml.safe_load(content)
        collections = _owned_collections(module_id, plan, contract)
        if not collections:
            continue
        handler = f"modules/{module_id}/backend/handler.py"
        if (
            allowed is not None and handler in allowed
            and f"modules/{module_id}/backend/base_handler.py" in allowed
            and module_id in (plan.get("initial_workspace_handlers") or [])
        ):
            if handler not in files:
                changed[handler] = _initial_handler(module_id, manifest, files)
            elif not files[handler].strip():
                raise ValueError(f"{handler}: omit an empty file or supply a workspace subclass")
        actions = manifest.get("actions") or []
        action_map = {action["id"]: action for action in actions}
        canonical_ids = {
            canonical_read_action_id(collection["name"], operation)
            for collection in collections for operation in ("get", "list")
        }
        protected = _protected_writes(
            actions, canonical_ids, module_id=module_id, subscription_contract=subscription_contract,
        )
        functions: list[dict[str, str]] = [{}, {}, {}]
        for collection in collections:
            if _uses_authored_read(collection, None, protected_writes=protected):
                continue  # Explicit protected reads keep their authored access implementation.
            for operation in ("get", "list"):
                method = canonical_read_action_id(collection["name"], operation)
                if method not in action_map:
                    raise ValueError(f"{module_id}: construct {method!r} in module.yaml before its implementation")
                if _uses_authored_read(collection, action_map[method], protected_writes=protected):
                    continue
                for layer, source in zip(functions, _read_functions(module_id, collection, operation), strict=True):
                    layer[method] = source
        if not functions[0]:
            continue
        for index, filename in enumerate(("handler.py", "service.py", "repo.py")):
            target = f"modules/{module_id}/backend/{filename}"
            if allowed is not None and target not in allowed:
                continue
            class_name = None
            if filename == "handler.py":
                class_name = canonical_handler_class(module_id, manifest.get("module", {}).get("handler"))
            source = changed.get(target, files.get(target, ""))
            rendered = _replace_functions(source, functions[index], path=target, class_name=class_name)
            if rendered != source:
                changed[target] = rendered
    return changed
