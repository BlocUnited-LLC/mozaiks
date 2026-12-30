"""Resolve a local change in a schema Form to one declared submit action."""

from __future__ import annotations

import json
from typing import Any, NamedTuple

import yaml

from mozaiksai.core.runtime.app.page_schema import PageSchemaValidationError, validate_page_schema
from mozaiksai.core.runtime.app.paths import page_schema_name

from .context_graph import context_graph_file_node_id
from .indexer import AppContextIndex
from .models import GraphEdgeType, GraphNodeType


class FormImpact(NamedTuple):
    section_id: str
    endpoint: str
    action_node_id: str
    page_actions: set[str]
    page_forms: set[str]


def _split_form_values(source: str, name: str) -> tuple[str, dict[str, dict[str, str]]]:
    """Separate static form copy and literal defaults from the rest of the page."""
    page = validate_page_schema(yaml.safe_load(source), expected_name=name).model_dump(mode="json", exclude_none=True)
    values: dict[str, dict[str, str]] = {}
    form_ids: set[str] = set()

    def visit(section: dict[str, Any], location: str) -> None:
        config = section["config"]
        if section["primitive"] in {"Modal", "Grid"}:
            for i, child in enumerate(config.get("children", [])):
                visit(child, f"{location}.config.children[{i}]")
        if section["primitive"] != "Form":
            return
        section_id = section.get("id")
        if not section_id or section_id in form_ids:
            raise ValueError("Form identity is ambiguous")
        form_ids.add(section_id)
        submit = config.get("submit_action") or {}
        if submit.get("action_type") != "submit" or not submit.get("href"):
            return
        local = {"href": f"{location}.config.submit_action.href"}
        if "title" in section:
            local["title"] = section.pop("title")
        if "submit_label" in config:
            local["submit_label"] = config.pop("submit_label")
        local["submit_action.label"] = submit.pop("label")
        for i, field in enumerate(config["fields"]):
            for key in ("label", "placeholder"):
                if key in field:
                    local[f"fields[{i}].{key}"] = field.pop(key)
        payload = submit.get("payload") or {}
        for key, value in list(payload.items()):
            # References to form values or selected rows are structural bindings.
            if isinstance(value, str) and "{" not in value and "}" not in value:
                local[f"payload.{key}"] = payload.pop(key)
        values[section_id] = local

    for i, section in enumerate(page["sections"]):
        visit(section, f"$.sections[{i}]")
    # Preserve types (e.g. true vs 1), identity, section order and all other bindings.
    return json.dumps(page, sort_keys=True), values


def _changed_submit(before: str, after: str, name: str) -> tuple[str, str, set[str]] | None:
    try:
        old_page, old = _split_form_values(before, name)
        new_page, new = _split_form_values(after, name)
    except (yaml.YAMLError, PageSchemaValidationError, TypeError, ValueError, RecursionError):
        return None
    if old_page != new_page or old.keys() != new.keys():
        return None
    changed = [key for key in old if old[key] != new[key]]
    if len(changed) != 1 or old[changed[0]].keys() != new[changed[0]].keys():
        return None
    section = changed[0]
    return section, new[section]["href"], set(new)


def resolved_page_calls(index: AppContextIndex, path: str) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Join page dispatch to file-level manifest resolution. A page can name an undeclared action."""
    graph = index.app_context_graph
    root = "app/" if path.startswith("app/") else ""
    file_id = context_graph_file_node_id(path)
    nodes = {node.node_id: node for node in graph.nodes}
    manifests = {}
    for edge in graph.edges:
        if edge.edge_type != GraphEdgeType.CALLS or edge.source_node_id != file_id:
            continue
        target = nodes.get(edge.target_node_id)
        locations = edge.metadata.get("action_locations")
        if (not target or target.node_type != GraphNodeType.FILE or not isinstance(locations, dict)
                or edge.metadata.get("resolved") is not True or not isinstance(target.metadata.get("path"), str)):
            return {}
        manifests[target.metadata["path"]] = locations
    calls = {}
    for edge in graph.edges:
        data = edge.metadata
        if (edge.edge_type != GraphEdgeType.CALLS or data.get("relationship") != "page_dispatches_action"
                or data.get("source_path") != path):
            continue
        module, action = data.get("module_id"), data.get("action_id")
        if not isinstance(module, str) or not isinstance(action, str):
            return {}
        manifest = f"{root}modules/{module}/module.yaml"
        slots = manifests.get(manifest, {}).get(action)
        node = nodes.get(edge.target_node_id)
        if (node and node.node_type == GraphNodeType.API_ENDPOINT
                and isinstance(slots, list) and slots and all(isinstance(slot, str) and slot for slot in slots)
                and node.metadata.get("source_path") == manifest
                and node.metadata.get("module_id") == module and node.metadata.get("action_id") == action):
            calls[f"/api/modules/{module}/{action}"] = (node.node_id, tuple(slots))
    return calls


def form_impact(
    baseline: AppContextIndex, candidate: AppContextIndex, path: str,
) -> FormImpact | None:
    """Resolve one changed form through the same unique action in both snapshots."""
    name = page_schema_name(path.removeprefix("app/"))
    before = baseline.scan_result.file_map.get(path)
    if not name or not before:
        return None
    change = _changed_submit(before, candidate.scan_result.file_map[path], name)
    if not change:
        return None
    section, location, forms = change
    calls = resolved_page_calls(candidate, path)
    if not calls or calls != resolved_page_calls(baseline, path):
        return None
    for endpoint, (node_id, slots) in calls.items():
        if slots == (location,):
            return FormImpact(section, endpoint, node_id, set(calls), forms)
    return None
