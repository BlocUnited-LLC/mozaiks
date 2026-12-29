"""Bind direct custom-page calls to the approved HTTP inventory at authoring time."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from factory_app.workflows._shared.generated_ui_contract import jsx_nodes
from mozaiksai.core.workflow.generator_support.module_action_inventory import ModuleActionIndex
from mozaiksai.core.workflow.generator_support.page_plan_utils import (
    module_action_index_from_context,
)

from .page_record_versions import PageBindings, check_record_calls, named_imports

EDITOR_PATH = "ui/lib/recordEditor.js"


def materialize_record_editor(files: dict[str, str]) -> None:
    """Only ship the shared hook when a custom page imports it."""
    if any(
        any(named_imports(node, b"../../lib/recordEditor.js", b"useRecordEditor"))
        for path, source in files.items()
        if path.startswith("ui/pages/custom/") and "recordEditor.js" in source
        for node in jsx_nodes(source, tsx=path.endswith((".ts", ".tsx")), kinds=("import_statement",))
    ):
        asset = Path(__file__).with_name("record_editor.js").read_text(encoding="utf-8")
        if files.setdefault(EDITOR_PATH, asset) != asset:
            raise ValueError(f"{EDITOR_PATH} is supplied by the Factory. Remove the conflicting implementation.")


def _options_only(arg) -> bool:
    if arg.type != "object":
        return False
    fields = [f for f in arg.named_children if f.type != "comment"]
    return bool(fields) and all(
        field.type in {"pair", "shorthand_property_identifier"}
        and (key := field.child_by_field_name("key") or field).type in {
            "property_identifier", "shorthand_property_identifier", "string",
        }
        and key.text.strip(b"'\"") in {b"upgradePrompt", b"signal"}
        for field in fields
    )


def bind_module_actions(path: str, source: str, modules: ModuleActionIndex) -> str:
    """Lower literal module/action references without moving or evaluating payload expressions."""
    if "moduleAction" not in source:
        return source
    edits: list[tuple[int, int, bytes]] = []
    for call, args, imported, target, action, compact in PageBindings(path, source).module_calls():
        if compact:
            if not imported or not target:
                raise ValueError(f"{path}: use the direct named moduleAction import and a literal module/action reference.")
            module, _, action = target.partition("/")
            if (len(args) not in (2, 3) or any(arg.type == "spread_element" for arg in args)
                    or len(args) == 3 and not _options_only(args[2])):
                raise ValueError(f"{path}: use moduleAction('module/action', input[, {{signal, upgradePrompt}}]).")
            args_offset = 1
        elif imported and target and action:
            module = target
            args_offset = 2
        else:
            continue
        contract = modules.get(module, {}).get(action)
        if contract is None or contract.get("api_surface") in {"internal", "admin_internal"}:
            raise ValueError(f"{path}:{call.start_point[0]+1} {module}/{action} is not an approved HTTP action.")
        if args_offset == 1:
            reference = f"{json.dumps(module)}, {json.dumps(action)}".encode()
            edits.append((args[0].start_byte, args[0].end_byte, reference))
        if len(args) == args_offset + 2 and args[args_offset].type != "spread_element" and _options_only(args[-1]):
            # An unscoped request always has an empty fourth argument before its options.
            edits.append((args[-1].start_byte, args[-1].start_byte, b"{}, "))
    raw = source.encode()
    for start, end, replacement in sorted(edits, reverse=True):
        raw = raw[:start] + replacement + raw[end:]
    return raw.decode()


def bind_custom_pages(
    payload: dict, context: Any, *, modules: ModuleActionIndex | None = None, failures: list[str] | None = None,
) -> None:
    """Keep typed page content and its extracted bytes identical on assembly and replay."""
    bundle = payload.get("custom_route_bundle") or {}
    baseline = (context.get("generated_files") or {}) if context is not None else {}
    errors = [] if failures is None else failures
    changed: dict[str, str] = {}
    for entries in (bundle.get("page_files"), payload.get("js_files"), payload.get("code_files")):
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path") or entry.get("filename") or ""
            if isinstance(path, str):
                path = path.replace("\\", "/")
            source = entry.get("content")
            if (not isinstance(path, str) or not path.startswith("ui/pages/custom/") or not isinstance(source, str)
                    or ("moduleAction" not in source and "Button" not in source) or baseline.get(path) == source):
                continue
            if "moduleAction" not in source:
                changed[path] = source
                continue
            if modules is None:
                modules = module_action_index_from_context(context)
            try:
                entry["content"] = bind_module_actions(path, source, modules)
            except ValueError as exc:
                errors.append(str(exc))
                continue
            changed[path] = entry["content"]
    errors.extend(f"{issue['error']} {issue['fix_suggestion']}" for issue in check_record_calls(changed, modules or {}))
    if failures is None and errors:
        raise ValueError("\n".join(sorted(errors)))
