"""Compile only the approved launch inputs into replayable workflow state."""

from __future__ import annotations

from typing import Any

import yaml

from factory_app.workflows._shared.workflow_integration import workflow_trigger_event_type
from mozaiksai.core.workflow.context.authority import CALLER_INPUT_WRITER, TRANSITION_ROUTER_WRITER
from mozaiksai.core.workflow.declarative.contracts import (
    ContextVariableDefinitionSpec,
    parse_a2a_config,
    parse_agents_config,
    parse_context_variables_config,
    parse_transition_graph_config,
)
from mozaiksai.core.workflow.outputs.structured import build_models_from_config


def bind_launch_input(context: dict[str, Any], name: str, kind: str, consumers: list[str], *, event: bool) -> None:
    """A declared exposure and permission to replay are independent runtime checks."""
    writer = TRANSITION_ROUTER_WRITER if event else CALLER_INPUT_WRITER
    definition = context.setdefault("definitions", {}).setdefault(name, {
        "source": {"type": "state", "default": {} if event else None},
    })
    spec = ContextVariableDefinitionSpec.model_validate(definition)
    source = spec.source.model_dump(exclude_defaults=True, exclude_none=True, by_alias=True)
    # A bare external placeholder has no provider. Never replace a real lookup,
    # an explicit privacy boundary, or a competing writer.
    types = (None, "object", "dict", "map") if event else (None, kind)
    if (spec.type not in types or spec.source.type not in {"state", "external"}
            or set(source) - {"type", "default", "required", "persist"}
            or spec.source.default is not None and not (event and spec.source.default == {})
            or spec.source.persist is False or spec.persisted is False or spec.authorization or spec.routing
            or spec.authority_class not in (None, "model_visible_information", "mutable_workflow_state")
            or (consumers and spec.model_visible is False) or spec.writer_ids not in ([], [writer])):
        raise ValueError(
            f"{', '.join(consumers)} requires {name} as model-visible {kind} state written only by {writer}. "
            "Remove conflicting source, writer, or visibility declarations."
        )
    # YAML aliases can share definitions and even an empty view between agents.
    # Replace only the approved binding, leaving other readers and writers intact.
    context["definitions"][name] = {
        **definition,
        "source": {**definition["source"], "type": "state"},
        "type": spec.type or kind,
        "writer_ids": [writer],
        "model_visible": bool(consumers),
    }
    for agent in consumers:
        views = context.setdefault("agents", {})
        view = views.get(agent, {})
        variables = view.get("variables", [])
        if name not in variables:
            views[agent] = {**view, "variables": [*variables, name]}


def _reachable(start: str, edges: dict[str, set[str]]) -> set[str]:
    seen: set[str] = set()
    pending = [start]
    while pending:
        current = pending.pop()
        if current not in seen:
            seen.add(current)
            pending.extend(edges.get(current, ()))
    return seen


def _page_answer_agents(files: dict[str, Any], initial: str) -> list[str]:
    """Only local model turns on a path from launch to a successful answer need the originals."""
    agents = parse_agents_config(yaml.safe_load(files["agents.yaml"]["content"]))["agents"]
    graph = parse_transition_graph_config(yaml.safe_load(files["transition_graph.yaml"]["content"]))
    forward: dict[str, set[str]] = {}
    reverse: dict[str, set[str]] = {}
    for rule in graph["transition_rules"]:
        if rule.get("termination_reason") == "workflow_failed":
            continue
        source, target = rule["source_agent"], rule["target_agent"]
        forward.setdefault(source, set()).add(target)
        reverse.setdefault(target, set()).add(source)
    path = _reachable(initial, forward) & _reachable("terminate", reverse)
    if initial not in path:
        raise ValueError("Page requests require a successful terminal answer reachable from the initial agent")
    if "a2a.yaml" in files:
        remote = parse_a2a_config(yaml.safe_load(files["a2a.yaml"]["content"]))
        path.difference_update(item["name"] for item in remote["agents"] if item.get("enabled", True))
    return [name for name, agent in agents.items() if name in path and not agent.get("reply_tool")]


def materialize_launch_inputs(entry: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Handle transient requests independently of the reviewed result-write path."""
    if entry.get("page_input") is not None and entry["page_input"] != spec.get("page_input"):
        raise ValueError("Only the approved design may specify a page input")
    files = {file["filename"]: file for file in entry["files"]}
    if not {"context_variables.yaml", "orchestrator.yaml"} <= files.keys():
        return entry  # The structural gate reports missing files.
    orchestrator = yaml.safe_load(files["orchestrator.yaml"]["content"])
    if not isinstance(orchestrator, dict):
        return entry
    binding = spec.get("page_input")
    if not binding and not any(workflow_trigger_event_type(t) for t in orchestrator.get("triggers") or []):
        return entry
    context = yaml.safe_load(files["context_variables.yaml"]["content"])
    parsed = parse_context_variables_config(context)
    if binding:
        actor = orchestrator.get("initial_agent")
        if not isinstance(actor, str) or not actor or set(spec["page_input_types"]) != set(binding["fields"]):
            raise ValueError("Page input requires the exact approved fields and an initial agent")
        consumers = _page_answer_agents(files, actor)
        if not consumers:
            raise ValueError("Page inputs require a local model on the answer path")
        for name, view in parsed.get("agents", {}).items():
            if name not in consumers and set(binding["fields"]).intersection(view["variables"]):
                raise ValueError(f"{name} cannot read page inputs outside the local answer path")
        for field in binding["fields"]:
            bind_launch_input(context, field, spec["page_input_types"][field], consumers, event=False)
        entry = {**entry, "page_input": binding, "design_surface_id": spec["design_surface_id"]}
    else:
        consumers = [agent for agent, view in parsed.get("agents", {}).items()
                     if "event_payload" in view.get("variables", [])]
        declared = parsed.get("definitions", {}).get("event_payload")
        if not consumers and not declared:
            return entry
        if not consumers and declared.get("model_visible"):
            raise ValueError("Bind event_payload to the agent that reads it in context_variables.yaml")
        bind_launch_input(context, "event_payload", "object", consumers, event=True)
    return {
        **entry,
        "files": [
            {**file, "content": yaml.safe_dump(context, sort_keys=False, allow_unicode=True)}
            if file["filename"] == "context_variables.yaml" else file for file in entry["files"]
        ],
    }


def validate_page_answer(documents: dict[str, Any]) -> None:
    """Direct requests may take multiple steps, but must end in a visible typed answer."""
    orchestrator = documents["orchestrator.yaml"]
    rules = documents["transition_graph.yaml"]["transition_rules"]
    agents = documents["agents.yaml"]["agents"]
    if (orchestrator.get("workflow_startup_mode") != "UserDriven" or orchestrator.get("human_in_the_loop")
            or any(trigger.get("type") != "chat" or trigger.get("event") or trigger.get("endpoint")
                   for trigger in orchestrator.get("triggers", [])) or not orchestrator.get("initial_message")
            or orchestrator.get("initial_agent") not in agents
            or any(rule["target_agent"] == "user" for rule in rules)):
        raise ValueError("Page requests require UserDriven with initial_message, no backend triggers and no second user turn")
    outputs = documents["structured_outputs.yaml"]
    definitions = outputs.get("models", {})
    models = build_models_from_config(definitions, exact_model_ids=frozenset(definitions))
    finals = {rule["source_agent"] for rule in rules if rule["target_agent"] == "terminate"
              and rule.get("termination_reason") != "workflow_failed"}
    if not finals:
        raise ValueError("Page requests require a successful terminal answer")
    for name in sorted(finals):
        model = models.get(outputs.get("registry", {}).get(name))
        answer = model.model_fields.get("agent_message") if model else None
        if (name not in documents["ui_config.yaml"]["visual_agents"]
                or not agents.get(name, {}).get("structured_outputs_required")
                or not answer or not answer.is_required() or answer.annotation is not str):
            raise ValueError(f"{name} must be a visible structured terminal agent with required agent_message: str")
