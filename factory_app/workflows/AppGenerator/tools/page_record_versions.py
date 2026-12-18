"""Catch missing preconditions in direct custom-page calls before export."""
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


def check_versioned_calls(files: dict[str, str], actions: set[tuple[str, str]]) -> list[dict[str, str]]:
    """Check statically identified moduleAction calls. Runtime owns the atomic check."""
    failures: list[dict[str, str]] = []
    if not actions:
        return failures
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
            if (module, action) not in actions or _exposes_version(args[2] if len(args) > 2 else None):
                continue
            failures.append({
                "test": "page_record_version", "path": path,
                "error": f"{path}:{call.start_point[0]+1} {module}.{action} needs the reviewed record's {EXPECTED_UPDATED_AT}.",
                "fix_suggestion": "Send the displayed updated_at with its ID. Freeze both at edit start. "
                                  "On conflict keep the draft and require review before retry.",
            })
    return failures
