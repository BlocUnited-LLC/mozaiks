"""Resolve selected-record workflow inputs against the approved design."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from mozaiksai.core.runtime.persistence.collection_writes import version_identity
from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.workflow.context.authority import (
    CALLER_INPUT_WRITER,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.context.frozen import detach

PAGE_ANSWER_GUIDANCE = (
    "The workflow leaves the record unchanged. You can reopen the last answer for this revision in this tab."
)


def page_input_types(surface: Mapping[str, Any], data_contract: Mapping[str, Any]) -> dict[str, str]:
    """Return only the named fields, using the same caller authority as a workflow launch."""
    binding = detach(surface.get("page_input"))
    if binding is None:
        return {}
    name = surface.get("surface_id")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("page_input requires a workflow surface_id")
    path = f"{name}.page_input"
    if surface.get("surface_kind") != "workflow" or surface.get("owner") != "app":
        raise ValueError(f"{path} belongs only to an app-owned workflow surface")
    if any(surface.get(key) for key in ("workflow_triggers", "events_emitted", "owned_mutations", "primary_entities")):
        raise ValueError(
            f"{path} returns a visible answer only. Leave triggers, events, mutations and entities empty. "
            "Use a separate approved workflow for automatic processing or durable results."
        )
    if not isinstance(binding, dict) or set(binding) != {"route", "module_id", "collection", "fields"}:
        raise ValueError(f"{path} requires exactly route, module_id, collection and fields")
    for key in ("route", "module_id", "collection"):
        if not isinstance(binding[key], str) or not binding[key].strip():
            raise ValueError(f"{path}.{key} must be a nonempty string")
    fields = binding["fields"]
    if (not isinstance(fields, list) or not fields
            or any(not isinstance(field, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", field) for field in fields)
            or len(set(fields)) != len(fields)):
        raise ValueError(f"{path}.fields requires distinct scalar field names from the selected record")
    _, inputs = _resolve_page_input(name, binding, data_contract)
    return inputs


def page_record_key(workflow: Mapping[str, Any], data_contract: Mapping[str, Any] | None) -> str:
    """Verify the pinned caller projection before exposing a UI-only key to the page."""
    key, inputs = _resolve_page_input(workflow["workflow_name"], workflow["page_input"], data_contract)
    if inputs != workflow["launch_context_variables"]:
        raise ValueError("page_input scalar types differ from the approved workflow launch inputs")
    return key


def _resolve_page_input(
    name: str, binding: Mapping[str, Any], data_contract: Mapping[str, Any] | None,
) -> tuple[str, dict[str, str]]:
    path = f"{name}.page_input"
    if not isinstance(data_contract, Mapping):
        raise ValueError(f"{path} requires the approved data contract")
    matches = [
        collection for owner, kind, collection in iter_data_contract_collections(detach(data_contract))
        if kind == "module" and owner == binding["module_id"] and collection["name"] == binding["collection"]
    ]
    if len(matches) != 1 or matches[0].get("scope") != "app":
        raise ValueError(f"{path} requires one declared app collection {binding['module_id']}.{binding['collection']}")
    record = matches[0]
    columns = record.get("fields")
    if not isinstance(columns, list) or not columns or any(
        not isinstance(f, dict) or not isinstance(f.get("name"), str) or not isinstance(f.get("type"), str)
        for f in columns
    ):
        raise ValueError(f"{path} requires the approved collection fields")
    declared = {field["name"]: field["type"] for field in columns}
    # Select by the same public key a successful mutation returns. The GET selector may still be Mongo _id.
    key = version_identity(record)
    excluded = {record.get("owner_field"), "_id", key}
    inputs = {}
    for field in binding["fields"]:
        kind = declared.get(field)
        if field in excluded or kind not in {"string", "date", "datetime", "boolean", "integer", "number"}:
            raise ValueError(f"{path}.fields: {field!r} must name a scalar business field on the selected collection")
        inputs[field] = "string" if kind in {"date", "datetime"} else kind
    policy = build_context_authority_policy(
        workflow_name=name,
        definitions={field: {"type": kind, "source": {"type": "state"}} for field, kind in inputs.items()},
    )
    for field in inputs:
        if not policy.can_write(field, writer_id=CALLER_INPUT_WRITER):
            raise ValueError(f"{path}.fields: {field!r} cannot be supplied by a workflow caller")
    return key, inputs


def validate_page_inputs(surface_map: dict, experience_spec: dict, data_contract: dict) -> None:
    """Bind a read-only answer to one reviewed page and one declared source."""
    surfaces = surface_map["surfaces"]
    for surface in surfaces:
        if not page_input_types(surface, data_contract):
            continue
        binding = surface["page_input"]
        name = surface["surface_id"]
        if sum(s["surface_id"] == name for s in surfaces) != 1:
            raise ValueError(f"{name}.page_input requires a unique workflow surface_id")
        pages = [p for p in experience_spec["pages"] if p["route"] == binding["route"]]
        if len(pages) != 1 or pages[0]["ui_surface"] != "custom_react_page":
            raise ValueError(f"{name}.page_input.route must name one custom_react_page displaying the answer")
        owners = [s for s in surfaces if s["surface_id"] == binding["module_id"]]
        if len(owners) != 1 or owners[0]["owner"] != "app" or owners[0]["surface_kind"] != "module":
            raise ValueError(f"{name}.page_input.module_id must identify the app module owning the record")
        if any(name in (s.get("workflow_triggers") or []) for s in surfaces):
            raise ValueError(f"{name}.page_input launches directly. Remove its module workflow trigger.")
