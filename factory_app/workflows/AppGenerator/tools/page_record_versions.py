"""Check request scope, record preconditions and returned identity in direct custom-page calls."""
from __future__ import annotations

from factory_app.workflows._shared.generated_ui_contract import jsx_nodes
from mozaiksai.core.runtime.persistence.collection_writes import EXPECTED_UPDATED_AT
from mozaiksai.core.workflow.generator_support.module_action_inventory import ModuleActionIndex


def versioned_actions(modules: ModuleActionIndex) -> set[tuple[str, str]]:
    return {
        (module, name) for module, actions in modules.items() for name, action in actions.items()
        if isinstance(schema := action.get("input_schema"), dict)
        and EXPECTED_UPDATED_AT in (schema.get("required") or ())
    }


def _exposes_version(payload) -> bool:
    # Indirect payloads are checked by the executor. Do not guess through a spread.
    if payload is None or payload.type in {"null", "undefined"}:
        return False
    if payload.type != "object":
        return True
    # JavaScript uses the final assignment, including explicit overrides of a spread.
    for field in reversed(payload.named_children):
        if field.type == "spread_element":
            return True
        key = field.child_by_field_name("key") or field
        if key.text.decode().strip("'\"") == EXPECTED_UPDATED_AT:
            value = field.child_by_field_name("value")
            return value is None or (
                value.type not in {"null", "undefined", "string", "number", "true", "false"}
                and value.text != b"undefined"
            )
    return False


def _member_path(node) -> tuple[bytes, ...]:
    """Resolve literal dot access, including optional chaining."""
    parts = []
    while node and node.type == "member_expression":
        key = node.child_by_field_name("property")
        if not key:
            return ()
        parts.append(key.text)
        node = node.child_by_field_name("object")
    return (node.text, *reversed(parts)) if node and node.type == "identifier" else ()


def _required_item_id(call) -> str | None:
    """Only a direct, unconditional rejection of the response proves an ID requirement."""
    awaited = call.parent
    if awaited.type != "await_expression" or awaited.parent.type != "variable_declarator":
        return None
    statement = awaited.parent.parent
    name = awaited.parent.child_by_field_name("name")
    if (not name or name.type != "identifier" or statement.type != "lexical_declaration"
            or statement.child(0).text != b"const"):
        return None
    items: set[tuple[bytes, ...]] = {(name.text, b"item")}
    # Follow immediate local item aliases, never transformed rows or different scopes.
    node = statement.next_named_sibling
    while node and node.type in {"comment", "lexical_declaration"}:
        if node.type == "lexical_declaration" and node.child(0).text == b"const":
            for binding in node.named_children:
                alias = binding.child_by_field_name("name")
                if alias and alias.type == "identifier" and _member_path(binding.child_by_field_name("value")) in items:
                    items.add((alias.text,))
        node = node.next_named_sibling
    if not node or node.type != "if_statement":
        return None
    condition = node.child_by_field_name("condition")
    test = condition.named_child(0) if condition else None
    failure = node.child_by_field_name("consequence")
    if failure and failure.type == "statement_block":
        failure = next((child for child in failure.named_children if child.type != "comment"), None)
    if (not failure or failure.type != "throw_statement" or not test or test.type != "unary_expression"
            or test.child_by_field_name("operator").text != b"!"):
        return None
    path = _member_path(test.child_by_field_name("argument"))
    if path[:-1] in items and (path[-1] == b"id" or path[-1].endswith(b"_id")):
        return path[-1].decode()
    return None


def _invalid_scope_key(scope) -> str | None:
    """Match moduleApi.js for explicit keys. Only the runtime can inspect dynamic values."""
    while scope and scope.type in {"parenthesized_expression", "as_expression", "satisfies_expression"}:
        scope = next((child for child in scope.named_children if child.type != "comment"), None)
    if not scope or scope.type != "object":
        return None
    for field in scope.named_children:
        key = field.child_by_field_name("key") or field
        computed = key.type == "computed_property_name"
        if computed:
            key = next((child for child in key.named_children if child.type != "comment"), None)
            if not key or key.type != "string":
                continue
        if key.type not in {"property_identifier", "shorthand_property_identifier", "string"}:
            continue
        name: str = key.text.decode()
        if "\\" in name:
            continue
        if key.type == "string":
            name = name[1:-1]
        # A literal prototype setter creates no own entry for Object.entries.
        if name == "__proto__" and field.type == "pair" and not computed:
            continue
        if name not in {"tenant_id", "workspace_id"}:
            return name
    return None


def helper_imports(node, filename: bytes, member: bytes):
    source = node.child_by_field_name("source")
    if not source or source.text[1:-1] != b"../../lib/" + filename:
        return
    for clause in node.named_children:
        for names in clause.named_children:
            if names.type != "named_imports":
                continue
            for item in names.named_children:
                name = item.child_by_field_name("name")
                if name and name.text == member:
                    yield (item.child_by_field_name("alias") or name).text


def _binding_names(node):
    """Walk JS/TS binding patterns without mistaking keys, types or defaults for names."""
    if node.type in {"identifier", "shorthand_property_identifier_pattern"}:
        yield node.text
    elif node.type in {"array_pattern", "object_pattern", "formal_parameters", "rest_pattern"}:
        for item in node.named_children:
            yield from _binding_names(item)
    elif child := (node.child_by_field_name("pattern") or node.child_by_field_name("left")
                   or node.child_by_field_name("value")):
        yield from _binding_names(child)


def _literal_target(node):
    while node and node.type in {"parenthesized_expression", "as_expression", "satisfies_expression"}:
        node = next((child for child in node.named_children if child.type != "comment"), None)
    if not node:
        return None
    if node.type == "string" or (node.type == "template_string" and not any(
        child.type == "template_substitution" for child in node.named_children
    )):
        return node.text.decode()[1:-1]
    return None


def module_calls(path: str, source: str):
    """Share literal resolution between admission and the final assembled-file check."""
    imports: set[bytes] = set()
    literals: dict[bytes, str | None] = {}
    calls = []
    for node in jsx_nodes(source, tsx=path.endswith((".ts", ".tsx")), kinds=(
        "import_statement", "variable_declarator", "call_expression", "formal_parameters",
        "function_declaration", "arrow_function", "catch_clause", "function_expression",
        "class_declaration", "generator_function_declaration",
    )):
        if node.type == "import_statement":
            imports.update(helper_imports(node, b"moduleApi.js", b"moduleAction"))
        elif node.type == "call_expression":
            calls.append(node)
        else:
            pattern = (node if node.type == "formal_parameters" else
                       node.child_by_field_name("parameter") or node.child_by_field_name("name"))
            if not pattern:
                continue
            value = node.child_by_field_name("value")
            constant = None
            if (node.type == "variable_declarator" and pattern.type == "identifier" and value
                    and node.parent.type == "lexical_declaration"
                    and node.parent.child(0).text == b"const"):
                constant = _literal_target(value)
            for name in _binding_names(pattern):
                # A second binding anywhere makes a file-wide static substitution unsafe.
                literals[name] = constant if name not in literals else None

    def literal(node):
        return literals.get(node.text) if node.type == "identifier" else _literal_target(node)

    for call in calls:
        callee = call.child_by_field_name("function")
        if not callee or (callee.text != b"moduleAction" and callee.text not in imports):
            continue
        args = [arg for arg in call.child_by_field_name("arguments").named_children if arg.type != "comment"]
        if args:
            yield (call, args, callee.text in imports and callee.text not in literals, literal(args[0]),
                   literal(args[1]) if len(args) >= 2 else None)


def check_record_calls(
    files: dict[str, str], modules: ModuleActionIndex, *, guarded: set[tuple[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Check statically identified moduleAction calls. Runtime owns the atomic check."""
    failures: list[dict[str, str]] = []
    if guarded is None:
        guarded = versioned_actions(modules)
    for path, source in sorted(files.items()):
        if not path.startswith("ui/pages/custom/") or "moduleAction" not in source:
            continue
        for call, args, imported, module, action in module_calls(path, source):
            if module and "/" in module:
                failures.append({
                    "test": "page_module_binding", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} contains an uncompiled module/action reference.",
                    "fix_suggestion": "Readmit the custom page with its approved HTTP inventory and named moduleAction import.",
                })
                continue
            if not module or not action:
                continue
            contract = modules.get(module, {}).get(action)
            if imported and (contract is None or contract.get("api_surface") in {"internal", "admin_internal"}):
                failures.append({
                    "test": "page_module_binding", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} {module}/{action} is not an approved HTTP action.",
                    "fix_suggestion": "Use a declared HTTP action from the approved inventory.",
                })
                continue
            if (len(args) >= 4 and action in modules.get(module, {})
                    and not any(arg.type == "spread_element" for arg in args[:3])
                    and (invalid := _invalid_scope_key(args[3])) is not None):
                failures.append({
                    "test": "page_module_scope", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} {module}.{action} has invalid request scope key {invalid!r}.",
                    "fix_suggestion": "Use moduleAction(moduleId, actionId, input, {}, options) for unscoped calls. "
                                      "Only tenant_id and workspace_id belong in argument four. Keep upgradePrompt "
                                      "and signal in argument five.",
                })
            schema = modules.get(module, {}).get(action, {}).get("output_schema")
            props = schema.get("properties") if isinstance(schema, dict) else None
            item = props.get("item") if isinstance(props, dict) else None
            fields = item.get("properties") if isinstance(item, dict) else None
            if isinstance(fields, dict) and fields and (key := _required_item_id(call)) and key not in fields:
                failures.append({
                    "test": "page_record_response", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} {module}.{action} does not declare item.{key}.",
                    "fix_suggestion": "Use the saved record key declared in this action's item response, "
                                      "or refresh the list instead of rejecting a successful write.",
                })
            if (module, action) not in guarded or _exposes_version(args[2] if len(args) > 2 else None):
                continue
            failures.append({
                "test": "page_record_version", "path": path,
                "error": f"{path}:{call.start_point[0]+1} {module}.{action} needs the reviewed record's {EXPECTED_UPDATED_AT}.",
                "fix_suggestion": "Send the displayed updated_at with its ID. Freeze both at edit start. "
                                  "On conflict keep the draft and require review before retry.",
            })
    return failures
