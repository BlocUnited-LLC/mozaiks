"""Build the consumer side of a reviewed journey without inventing producer outputs."""

from __future__ import annotations

from typing import Any

import yaml

from mozaiksai.core.session.workflow_inputs import INPUT_ROOT, key_is_secret
from mozaiksai.core.workflow.context.authority import TRANSITION_ROUTER_WRITER
from mozaiksai.core.workflow.declarative.contracts import parse_context_variables_config
from mozaiksai.core.workflow.pack.schema import WorkflowInputBinding


class ProducerContractError(ValueError):
    """Route a broken source declaration back to its owner during bundle repair."""

    def __init__(self, binding: WorkflowInputBinding) -> None:
        self.workflow = binding.workflow
        super().__init__(f"context_variables.yaml requires a typed, persisted output {binding.source.context_key!r}")


def _projection(name: str) -> dict[str, Any]:
    return {
        "type": "data_reference",
        "required": True,
        "snapshot": {"context_key": INPUT_ROOT, "path": f"inputs.{name}.value"},
    }


def _source_type(binding: WorkflowInputBinding, producers: dict[str, dict[str, Any]]) -> str:
    if binding.source.kind == "artifact":
        return "object"  # The router unwraps the verified summary, not the record ID.
    try:
        document = _context_document(producers[binding.workflow])
    except (KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        raise ProducerContractError(binding) from exc
    source = document.get("definitions", {}).get(binding.source.context_key, {})
    source_type = source.get("type")
    if not isinstance(source_type, str) or not source_type:
        raise ProducerContractError(binding)
    return source_type


def _context_document(entry: dict[str, Any]) -> dict[str, Any]:
    files = [f for f in entry["files"] if f["filename"] == "context_variables.yaml"]
    if len(files) != 1 or not isinstance(files[0].get("content"), str):
        raise ValueError(f"{entry['workflow_name']} requires one context_variables.yaml")
    document = yaml.safe_load(files[0]["content"])
    if not isinstance(document, dict):
        raise ValueError(f"{entry['workflow_name']} requires a mapping in context_variables.yaml")
    parse_context_variables_config(document)
    return document


def materialize_journey_inputs(
    entry: dict[str, Any], spec: dict[str, Any], producers: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Supply a hidden, router-owned snapshot and one view per unprojected input."""
    if not spec.get("inputs"):
        return entry
    bindings = [WorkflowInputBinding.model_validate(item) for item in spec["inputs"]]
    if any(b.workflow not in spec.get("depends_on", []) or b.workflow not in producers for b in bindings):
        raise ValueError("Every journey input must reference a required producer")
    if len(bindings) > 16 or len({b.name for b in bindings}) != len(bindings):
        raise ValueError("Journey input names must be unique and bounded to 16")

    document = _context_document(entry)
    definitions = document.setdefault("definitions", {})
    root = definitions.get(INPUT_ROOT, {})
    source = root.get("source", {"type": "state"})
    # Workers sometimes put the projection on the snapshot itself. Only split an
    # exact full-value reference. An unknown source must never select a binding.
    misplaced = next((b.name for b in bindings if source == _projection(b.name)), None)
    required = {
        "type": "object", "persisted": True, "model_visible": False,
        "authority_class": "closed_writer_routing_state", "writer_ids": [TRANSITION_ROUTER_WRITER],
    }
    if (any(key in root and root[key] != value for key, value in required.items())
            or root.get("authorization") or root.get("routing") is False
            or (not misplaced and (source.get("type") != "state"
                                   or set(source) - {"type", "default"} or source.get("default") not in (None, {})))):
        raise ValueError("Leave workflow_inputs to the Factory. Only transition_router can supply the hidden snapshot.")
    definitions[INPUT_ROOT] = {**root, **required, "source": {"type": "state"} if misplaced else source}

    exposed = set()
    for view in document.get("agents", {}).values():
        variables = view.get("variables", [])
        if INPUT_ROOT in variables:
            if not misplaced:
                raise ValueError("Expose only named journey inputs to agents, never workflow_inputs")
            variables = list(dict.fromkeys(misplaced if k == INPUT_ROOT else k for k in variables))
            view["variables"] = variables
        exposed.update(variables)

    projected = set()
    for definition in definitions.values():
        snapshot = definition["source"].get("snapshot") or {}
        if snapshot.get("context_key") == INPUT_ROOT:
            # Keep explicit aliases and narrower field views. Runtime validation
            # still checks their paths, required flag, types and authority.
            prefix, _, path = snapshot["path"].partition(".")
            if prefix == "inputs":
                projected.add(path.partition(".")[0])
    if misplaced and misplaced in projected:
        raise ValueError("Remove the duplicate projection on workflow_inputs and use the named view")
    for binding in bindings:
        if binding.name in projected:
            continue
        if binding.name in definitions or key_is_secret(binding.name):
            raise ValueError(f"Journey input {binding.name!r} conflicts with a context variable. Declare a distinct view.")
        definitions[binding.name] = {
            "type": _source_type(binding, producers), "source": _projection(binding.name),
            "model_visible": binding.name in exposed,
        }

    parse_context_variables_config(document)
    content = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    return {**entry, "files": [
        {**file, "content": content} if file["filename"] == "context_variables.yaml" else file
        for file in entry["files"]
    ]}
