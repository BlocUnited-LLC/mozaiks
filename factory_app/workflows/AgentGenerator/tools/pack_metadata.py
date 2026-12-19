"""Compile reviewed workflow topology into the runtime's canonical registry."""

from __future__ import annotations

import hashlib
import json
from graphlib import TopologicalSorter
from typing import Any

import yaml

from mozaiksai.core.session.workflow_inputs import validate_workflow_input_contracts
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from mozaiksai.core.workflow.pack.schema import normalize_step_groups, parse_global_pack_graph

from .workflow_quality_gate import (
    expected_workflows_from_context,
    materialize_bundle_entries,
    prepare_workflow_bundle_repair,
    run_workflow_bundle_quality_gate,
)

REGISTRY_PATH = "extended_orchestration/extension_registry.json"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key {key!r} in pack metadata")
        result[key] = value
    return result


def _invalid_constant(value: str) -> Any:
    raise ValueError(f"Non-JSON constant {value!r} in pack metadata")


def _decode_object(value: Any, field: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a JSON-encoded object or null")
    decoded = json.loads(value, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if not isinstance(decoded, dict):
        raise ValueError(f"{field} must encode an object")
    return decoded


def registry_content(registry: dict[str, Any]) -> str:
    """The same canonical bytes are archived and identified in artifact metadata."""
    return json.dumps(registry, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def registry_sha256(registry: dict[str, Any]) -> str:
    return hashlib.sha256(registry_content(registry).encode("utf-8")).hexdigest()


def validate_workflow_registry(
    registry: Any, *, bundle_entries: list[dict[str, Any]], workflows_spec: Any, pack_name: str,
) -> dict[str, Any]:
    """Validate references against runtime schemas and the exact approved worker plan."""
    if not isinstance(registry, dict):
        raise ValueError("Validated pack metadata is missing; run PackMetadataAgent before export")
    raw = detach(registry)
    graph = parse_global_pack_graph(raw)
    if graph.pack_name != pack_name:
        raise ValueError("Pack metadata pack_name differs from the approved workflow plan")
    if not isinstance(workflows_spec, list) or not workflows_spec:
        raise ValueError("Pack metadata requires the approved workflows_spec")
    expected = {item["name"]: item for item in workflows_spec if isinstance(item, dict) and item.get("name")}
    entries = {item.get("workflow_name"): item for item in bundle_entries}
    registered = {entry.id: entry for entry in graph.workflows}
    configs = {}
    if (len(expected) != len(workflows_spec) or len(entries) != len(bundle_entries)
            or set(registered) != set(expected) or set(entries) != set(expected)):
        raise ValueError("Pack metadata must name exactly the approved generated workflows")
    for name, entry in registered.items():
        declared_dependencies = expected[name].get("depends_on") or []
        dependencies = [dependency if isinstance(dependency, str) else dependency.id for dependency in entry.dependencies]
        if (len(dependencies) != len(set(dependencies)) or set(dependencies) != set(declared_dependencies)
                or any(not isinstance(dep, str) and dep.gating != "required" for dep in entry.dependencies)):
            raise ValueError(f"Pack metadata dependencies for {name!r} differ from approved depends_on")
        files = entries[name].get("files") or []
        configs[name] = {item["filename"][:-5]: yaml.safe_load(item["content"])
                         for item in files if item.get("filename") in {"context_variables.yaml", "transition_graph.yaml"}}
        approved_inputs = expected[name].get("inputs") or []
        actual_inputs = [value.model_dump(mode="json") for value in entry.inputs]
        from mozaiksai.core.workflow.pack.schema import WorkflowInputBinding

        if actual_inputs != [WorkflowInputBinding.model_validate(value).model_dump(mode="json") for value in approved_inputs]:
            raise ValueError(f"Pack metadata inputs for {name!r} differ from the approved workflow plan")
        orchestrators = [item for item in files if item.get("filename") == "orchestrator.yaml"]
        if len(orchestrators) != 1:
            raise ValueError(f"Pack metadata requires one orchestrator.yaml for {name!r}")
        orchestrator = yaml.safe_load(orchestrators[0]["content"])
        if not isinstance(orchestrator, dict) or entry.startup_mode != orchestrator.get("workflow_startup_mode"):
            raise ValueError(f"Pack metadata startup_mode for {name!r} differs from its generated orchestrator")
        if entries[name].get("page_input") and entry.launch_behavior != "auto_start":
            raise ValueError(f"Pack metadata for page request {name!r} requires launch_behavior auto_start")
    TopologicalSorter({name: expected[name].get("depends_on") or [] for name in expected}).prepare()
    validate_workflow_input_contracts(graph, configs)
    TopologicalSorter(graph.artifact_dependency_graph).prepare()
    for sequence in graph.journeys:
        first_workflow_phase = next((group for group in normalize_step_groups(sequence.steps, pack=graph) if group), [])
        if len(first_workflow_phase) > 1:
            raise ValueError(f"Sequence {sequence.id!r} requires a serial seed workflow before parallel phases")
        if set(sequence.affected_declarative_families) - set(graph.artifact_dependency_graph):
            raise ValueError(f"Sequence {sequence.id!r} affects an undeclared artifact family")
    normalized = graph.model_dump(mode="json", exclude_none=True)
    normalized["workflow_sequences"] = normalized.pop("journeys")
    for transition, parsed in zip(normalized["transitions"], graph.transitions, strict=True):
        transition.pop("route_type", None)  # The loader derives target kinds from references.
        for option in transition["options"]:
            option.pop("route_type", None)
        for route, parsed_route in zip(transition["routes"], parsed.routes, strict=True):
            route.pop("route_type", None)
            route["match"] = parsed_route.match  # null is a valid exact-match value.
    # Serialization also rejects non-JSON values in nested presentation/context data.
    registry_content(normalized)
    return normalized


def compile_pack_metadata(
    output: Any, *, bundle_entries: list[dict[str, Any]], workflows_spec: Any, pack_name: str,
) -> dict[str, Any]:
    models, _ = load_workflow_structured_outputs("AgentGenerator")
    payload = models["PackMetadataOutput"].model_validate(detach(output)).model_dump(mode="json", exclude_none=True)
    raw = payload["PackMetadata"]["workflow_graph"]
    page_requests = {item["workflow_name"] for item in bundle_entries if item.get("page_input")}
    for workflow in raw["workflows"]:
        if workflow["id"] in page_requests:
            workflow.setdefault("launch_behavior", "auto_start")
    raw["artifact_dependency_graph"] = _decode_object(raw.get("artifact_dependency_graph"), "artifact_dependency_graph")
    for entrypoint in raw["entrypoints"]:
        entrypoint["meta"] = _decode_object(entrypoint.get("meta"), "entrypoint.meta")
    for transition in raw["transitions"]:
        if ui := transition.get("ui"):
            ui["props"] = _decode_object(ui.get("props"), "transition.ui.props")
        for option in transition["options"]:
            option["context_variables"] = _decode_object(option.get("context_variables"), "transition.option.context_variables")
        for route in transition["routes"]:
            route.setdefault("match", None)
    return validate_workflow_registry(raw, bundle_entries=bundle_entries, workflows_spec=workflows_spec, pack_name=pack_name)


def record_pack_metadata(context_variables: Any = None) -> dict[str, str]:
    """Capture this turn's typed output through the declared deterministic auto tool."""
    if context_variables is None:
        raise ValueError("Pack metadata requires runtime context")
    results = detach(context_variables.get("workflow_bundle_results")) or {}
    entries = [value for key, value in results.items() if not key.startswith("_") and isinstance(value, dict)]
    quality_gate = run_workflow_bundle_quality_gate(bundle_entries=entries, context_variables=context_variables)
    if not quality_gate["passed"]:
        repair = prepare_workflow_bundle_repair(
            quality_gate=quality_gate, bundle_entries=entries, context_variables=context_variables,
        )
        context_variables.set("workflow_registry", None)
        context_variables.set("workflow_registry_feedback", "")
        return {"outcome": "needs_revision" if repair["status"] == "needs_revision" else "blocked"}
    entries = materialize_bundle_entries(
        entries, expected_workflows_from_context(context_variables), context_variables=context_variables,
    )
    try:
        registry = compile_pack_metadata(
            context_variables.get("structured_output"), bundle_entries=entries,
            workflows_spec=detach(context_variables.get("workflows_spec")),
            pack_name=context_variables.get("pack_name"),
        )
    except (ValueError, TypeError, KeyError) as exc:
        context_variables.set("workflow_registry", None)
        context_variables.set("workflow_registry_feedback", str(exc))
        return {"outcome": "invalid", "error": str(exc)}
    context_variables.set("workflow_registry", registry)
    context_variables.set("workflow_registry_feedback", "")
    return {"outcome": "ready"}
