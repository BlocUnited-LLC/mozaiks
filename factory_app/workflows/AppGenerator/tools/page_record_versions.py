"""Check record preconditions and returned identity in direct custom-page calls."""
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


def check_record_calls(
    files: dict[str, str], modules: ModuleActionIndex, *, guarded: set[tuple[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Check statically identified moduleAction calls. Runtime owns the atomic check."""
    failures: list[dict[str, str]] = []
    if not modules:
        return failures
    if guarded is None:
        guarded = versioned_actions(modules)
    for path, source in sorted(files.items()):
        if not path.startswith("ui/pages/custom/") or "moduleAction" not in source:
            continue
        literals: dict[bytes, str | None] = {}
        calls = []
        for node in jsx_nodes(source, tsx=path.endswith((".ts", ".tsx")), kinds=("variable_declarator", "call_expression")):
            if node.type == "variable_declarator":
                name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
                if name and value and value.type == "string" and node.parent.type == "lexical_declaration":
                    literals[name.text] = value.text.decode()[1:-1] if name.text not in literals else None
            elif (callee := node.child_by_field_name("function")) and callee.text == b"moduleAction":
                calls.append(node)
        for call in calls:
            args = [arg for arg in call.child_by_field_name("arguments").named_children if arg.type != "comment"]
            if len(args) < 2:
                continue
            module, action = (arg.text.decode()[1:-1] if arg.type == "string" else literals.get(arg.text) for arg in args[:2])
            if not module or not action:
                continue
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
