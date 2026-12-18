"""Check selected-record workflow launches on their actual registered page."""

from __future__ import annotations

import json
from pathlib import PurePosixPath

from factory_app.workflows._shared.generated_ui_contract import (
    jsx_nodes,
    resolve_registered_component_files,
)
from factory_app.workflows.DesignDocs.tools.page_input import page_record_key


def _page_files(files: dict[str, str]) -> dict[str, str]:
    try:
        manifest = json.loads(files.get("ui/route_manifest.json", "{}"))
    except (TypeError, ValueError):
        return {}
    pages = manifest.get("pages") if isinstance(manifest, dict) else None
    if not isinstance(pages, list):
        return {}
    registered, _ = resolve_registered_component_files(
        files, source_label="Workflow page", registry_paths={"ui/index.js"},
    )
    routes = {}
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("component"), str):
            continue
        paths = registered.get(page["component"], set())
        if len(paths) != 1 or not isinstance(page.get("path"), str):
            continue
        path = next(iter(paths))
        if path not in files:
            path = next((path + ext for ext in (".jsx", ".js", ".tsx", ".ts") if path + ext in files), "")
        if path:
            routes[page["path"]] = path
    return routes


def _literal(node):
    if node is not None and node.type == "string":
        return node.text.decode()[1:-1]
    return None


def _matches_action(node, workflow: str, fields: list[str], row_key: str) -> bool:
    props = {}
    for attr in node.children_by_field_name("attribute"):
        if attr.type != "jsx_attribute" or not attr.named_child_count:
            return False
        key = attr.named_children[0].text
        if key in props:
            return False
        value = attr.named_child(1)
        if value and value.type == "jsx_expression":
            value = value.named_child(0) if value.named_child_count == 1 else None
        props[key] = value
    record = props.get(b"record")
    names = props.get(b"fields")
    if (record is None or record.type not in {"identifier", "member_expression", "subscript_expression"}
            or _literal(props.get(b"recordKeyField")) != row_key
            or names is None or names.type != "array" or _literal(props.get(b"workflow")) != workflow):
        return False
    actual = [_literal(child) for child in names.named_children]
    return len(actual) == len(fields) and set(actual) == set(fields)


def _renders_action(source: str, path: str, workflow: str, fields: list[str], row_key: str) -> bool:
    imported = rendered = False
    for node in jsx_nodes(source, tsx=PurePosixPath(path).suffix == ".tsx"):
        if node.type == "import_statement":
            if _literal(node.child_by_field_name("source")) != "@mozaiks/chat-ui":
                continue
            for clause in node.named_children:
                for names in clause.named_children:
                    if names.type == "named_imports":
                        imported |= any(item.text == b"RecordWorkflowAction" for item in names.named_children)
        elif (name := node.child_by_field_name("name")) and name.text == b"RecordWorkflowAction":
            rendered |= _matches_action(node, workflow, fields, row_key)
    return imported and rendered


def validate_page_workflows(files: dict[str, str], workflows: list[dict]) -> list[dict]:
    bound = [w for w in workflows if w.get("page_input")]
    if not bound:
        return []
    routes = _page_files(files)
    failures = []
    try:
        data = json.loads(files.get("data/contract.json", "{}"))
    except (TypeError, ValueError):
        data = {}
    for workflow in bound:
        name = workflow["workflow_name"]
        binding = workflow["page_input"]
        route, fields = binding["route"], binding["fields"]
        path = routes.get(route)
        try:
            row_key = page_record_key(workflow, data)
        except (TypeError, ValueError) as error:
            failures.append({
                "test": "workflow_page_input", "path": "data/contract.json",
                "error": str(error), "fix_suggestion": "Restore the approved source collection, fields and record key.",
            })
            continue
        if path and _renders_action(files[path], path, name, fields, row_key):
            continue
        failures.append({
            "test": "workflow_page_input",
            "path": path or "ui/route_manifest.json",
            "error": f"{route} must show the answer to {name} for the selected {binding['collection']} record.",
            "fix_suggestion": (
                f"Register the page for {route}, import {{ RecordWorkflowAction }} from '@mozaiks/chat-ui' "
                f"and render <RecordWorkflowAction workflow={json.dumps(name)} fields={{{json.dumps(fields)}}} "
                f"record={{selectedRecord}} recordKeyField={json.dumps(row_key)} /> with the saved row. "
                "Keep the key local. A start receipt is not an answer."
            ),
        })
    return failures
