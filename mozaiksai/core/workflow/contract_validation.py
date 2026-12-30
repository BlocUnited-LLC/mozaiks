"""Cross-file validation for workflow declarative contracts."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from .task_batches import TaskBatchesConfig

_CONTEXT_VARIABLE_REF = re.compile(r"\$\{([^}]+)\}")

# orchestrator.yaml entry_outcome is reserved for Factory workflows.
ENTRY_OUTCOME_FACTORY_ONLY = "ENTRY_OUTCOME_FACTORY_ONLY"


def _task_batches_at_path(workflow_path: Path) -> TaskBatchesConfig | None:
    from .task_batches import parse_task_batches_config

    path = workflow_path / "extended_orchestration" / "task_batches.yaml"
    if not path.exists():
        return None
    return parse_task_batches_config(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def validate_workflow_context_contract(
    *,
    workflow_name: str,
    workflow_config: dict[str, Any],
    workflow_path: Path | None = None,
    task_batches: TaskBatchesConfig | None = None,
) -> None:
    """Validate context references, including on-disk task batches when supplied."""

    roster = workflow_config.get("agents") or {}
    if isinstance(roster, dict) and isinstance(roster.get("agents"), dict):
        nested = roster["agents"]
        if not isinstance(nested.get("name"), str):
            roster = nested
    agent_names = set(roster) if isinstance(roster, dict) else {agent["name"] for agent in roster}
    remote_names = {agent["name"] for agent in (workflow_config.get("a2a") or {}).get("agents", [])
                    if agent.get("enabled", True)}
    if remote_names - agent_names:
        raise ValueError(f"{workflow_name} a2a.yaml enabled agents require declared roster entries: {sorted(remote_names - agent_names)}")

    context_config = workflow_config.get("context_variables")
    definitions = (context_config or {}).get("definitions") or {}
    declared = set(definitions)
    missing: list[str] = []

    failure_message_key = str(workflow_config.get("failure_message_key") or "").strip()
    if failure_message_key and (definitions.get(failure_message_key) or {}).get("type") != "string":
        missing.append(
            f"orchestrator failure_message_key {failure_message_key!r} must name a declared string context variable"
        )

    for agent_name, view in ((context_config or {}).get("agents") or {}).items():
        if not isinstance(view, dict):
            continue
        exposed = view.get("variables") or []
        for variable in sorted(str(item).strip() for item in exposed if str(item or "").strip()):
            if variable not in declared:
                missing.append(
                    f"context_variables agents.{agent_name}.variables references undeclared context variable {variable!r}"
                )

    transition_rules = (workflow_config.get("transition_graph") or {}).get("transition_rules") or []
    for rule in transition_rules:
        if not isinstance(rule, dict):
            continue
        condition_type = str(rule.get("condition_type") or "").strip()
        if condition_type not in {"context_equals", "context_expression"}:
            continue
        source = str(rule.get("source_agent") or "").strip() or "unknown"
        target = str(rule.get("target_agent") or "").strip() or "unknown"
        if condition_type == "context_equals":
            variable = str(rule.get("condition_key") or "").strip()
            if variable and variable not in declared:
                missing.append(
                    f"transition_graph {source}->{target} references undeclared context variable {variable!r}"
                )
            continue
        expression = str(rule.get("context_expression") or "").strip()
        for variable in sorted(_context_expression_refs(expression)):
            if variable not in declared:
                missing.append(
                    f"transition_graph {source}->{target} references undeclared context variable {variable!r}"
                )

    if task_batches is None and workflow_path is not None:
        task_batches = _task_batches_at_path(workflow_path)
    if task_batches is not None:
        from .task_batches import validate_task_batch_progress

        validate_task_batch_progress(task_batches, workflow_config)
        for batch in task_batches.batches:
            written_keys = [batch.result.context_key, batch.result.status_key]
            read_keys = []
            if batch.recovery:
                written_keys.extend([batch.recovery.outcome_key, batch.recovery.status_key])
                read_keys.extend([batch.recovery.request_key, *batch.recovery.input_keys])
            for key in [*written_keys, *read_keys]:
                if key not in declared:
                    action = "writes" if key in written_keys else "reads"
                    missing.append(
                        f"task_batches {batch.id!r} {action} undeclared context variable {key!r}"
                    )

    if missing:
        joined = "; ".join(missing)
        raise ValueError(f"{workflow_name} context_variables.yaml contract mismatch: {joined}")

    validate_workflow_reply_tools(workflow_config)
    validate_workflow_tool_outcomes(workflow_config, task_batches=task_batches)
    validate_workflow_entry_outcome(workflow_config, workflow_path=workflow_path)
    validate_workflow_statusbar_contract(
        workflow_name=workflow_name, workflow_config=workflow_config, task_batches=task_batches,
    )


def validate_workflow_reply_tools(workflow_config: dict[str, Any]) -> None:
    roster = workflow_config.get("agents") or {}
    if isinstance(roster, dict):
        roster = roster.get("agents", roster)
    agents = roster.values() if isinstance(roster, dict) else roster
    registry = (workflow_config.get("structured_outputs") or {}).get("registry") or {}
    remote = {item["name"] for item in (workflow_config.get("a2a") or {}).get("agents", []) if item.get("enabled", True)}
    for agent in agents:
        if not isinstance(agent, dict) or not (function := agent.get("reply_tool")):
            continue
        name = agent["name"]
        if name in remote or registry.get(name) is not None:
            raise ValueError(f"{name}: reply_tool requires a local agent with an unstructured text response")
        bindings = [tool for tool in workflow_config.get("tools", [])
                    if name in ([tool["agent"]] if isinstance(tool["agent"], str) else tool["agent"])]
        if (len(bindings) != 1 or bindings[0]["function"] != function or bindings[0]["tool_type"] != "Agent_Tool"
                or bindings[0].get("auto_tool_call") or bindings[0].get("bind_to_agent") is False):
            raise ValueError(f"{name}: reply_tool {function!r} must be its only bound, non-auto Agent_Tool")


def validate_workflow_statusbar_contract(
    *, workflow_name: str, workflow_config: dict[str, Any],
    workflow_path: Path | None = None, task_batches: TaskBatchesConfig | None = None,
) -> None:
    """Close statusbar references against the existing agent visibility contract."""
    from .context.authority import build_context_authority_policy, task_batch_written_context_keys
    from .declarative.contracts import MiddlewareConfig

    entries = MiddlewareConfig.model_validate(workflow_config.get("middleware") or {}).statusbar_middleware
    if not entries:
        return
    if task_batches is None and workflow_path is not None:
        task_batches = _task_batches_at_path(workflow_path)
    roster = workflow_config.get("agents") or {}
    if isinstance(roster, dict):
        roster = roster.get("agents", roster)
    agent_names = set(roster) if isinstance(roster, dict) else {item["name"] for item in roster}
    remote_names = {
        item["name"] for item in (workflow_config.get("a2a") or {}).get("agents", [])
        if item.get("enabled", True)
    }
    context_config = workflow_config.get("context_variables") or {}
    definitions = context_config.get("definitions") or {}
    views = context_config.get("agents") or {}
    policy = build_context_authority_policy(
        workflow_name=workflow_name, definitions=definitions,
        transition_rules=(workflow_config.get("transition_graph") or {}).get("transition_rules", []),
        task_batch_context_keys=task_batch_written_context_keys(task_batches),
    )
    errors: list[str] = []
    for entry in entries:
        if entry.agent not in agent_names or entry.agent in remote_names:
            errors.append(f"{entry.agent!r} must name a declared local agent")
        exposed = set((views.get(entry.agent) or {}).get("variables") or [])
        for key in entry.variables:
            if key not in definitions:
                errors.append(f"{entry.agent}.{key} is undeclared")
            elif key not in exposed:
                errors.append(f"{entry.agent}.{key} is absent from the agent's declared variables")
            elif not policy.variables[key].model_visible:
                errors.append(f"{entry.agent}.{key} is not model-visible")
    if errors:
        raise ValueError(f"{workflow_name} middleware.yaml statusbar contract mismatch: {'; '.join(errors)}")


def validate_workflow_tool_outcomes(
    workflow_config: dict[str, Any], *, task_batches: TaskBatchesConfig | None = None,
) -> None:
    """Check outcome producers, protected state, and complete source-scoped routes."""
    from .declarative.contracts import ToolSpec

    raw_tools = workflow_config.get("tools") or []
    definitions = (workflow_config.get("context_variables") or {}).get("definitions") or {}
    rules = (workflow_config.get("transition_graph") or {}).get("transition_rules") or []
    registry = (workflow_config.get("structured_outputs") or {}).get("registry") or {}
    task_agents: set[str] = set()
    if task_batches is not None:
        task_agents.add(str(workflow_config.get("initial_agent") or ""))
        for batch in task_batches.batches:
            task_agents.add(batch.trigger_agent)
            if batch.recovery:
                task_agents.add(batch.recovery.trigger_agent)
            task_agents.update(batch.allowed_execution_agents)
    errors: list[str] = []
    owned_keys: set[str] = set()
    for raw_tool in raw_tools:
        if not isinstance(raw_tool, dict) or raw_tool.get("outcome") is None:
            continue
        tool = ToolSpec.model_validate(raw_tool)
        outcome = tool.outcome
        assert outcome is not None
        owners = [tool.agent] if isinstance(tool.agent, str) else tool.agent
        if len(owners) != 1:
            errors.append(f"{tool.function}: an outcome operation must have exactly one agent")
            continue
        owner = owners[0]
        if owner in task_agents:
            errors.append(f"{owner}: graph outcome operations cannot be task-batch triggers or workers; use a separate network agent")
        if not registry.get(owner):
            errors.append(f"{owner}: outcome producer requires a registered structured output model")
        auto_tools = [
            candidate for candidate in raw_tools
            if candidate.get("auto_tool_call") is True
            and owner in ([candidate.get("agent")] if isinstance(candidate.get("agent"), str) else candidate.get("agent", []))
        ]
        if len(auto_tools) != 1:
            errors.append(f"{owner}: outcome producer must be the agent's only auto-invoked tool")
        for key, expected_type, default, authority in (
            (outcome.context_key, "string", outcome.error_value, "closed_writer_routing_state"),
            (outcome.attempts_key, "integer", 0, "closed_writer_quality_state"),
        ):
            if key in owned_keys:
                errors.append(f"outcome state {key!r} must belong to one operation")
            owned_keys.add(key)
            definition = definitions.get(key) or {}
            source = definition.get("source") or {}
            if (
                definition.get("type") != expected_type
                or definition.get("authority_class") != authority
                or definition.get("writer_ids") != ["deterministic_tool"]
                or definition.get("persisted") is not True
                or source.get("type") != "state"
                or source.get("triggers")
                or type(source.get("default")) is not type(default)
                or source.get("default") != default
            ):
                errors.append(f"{key!r}: outcome state requires a persisted {expected_type} state with default {default!r}, {authority}, and only deterministic_tool writes")
        source_rules = [rule for rule in rules if rule.get("source_agent") == owner]
        seen: set[str] = set()
        fallbacks = 0
        for rule in source_rules:
            if rule.get("transition_type") == "after_turn":
                fallbacks += 1
                if not _failure_destination(rule):
                    errors.append(f"{owner}: outcome fallback must route to user or terminate as workflow_failed")
                continue
            value = rule.get("condition_value")
            if (
                rule.get("condition_type") != "context_equals"
                or rule.get("condition_key") != outcome.context_key
                or not isinstance(value, str)
                or value not in outcome.values
            ):
                errors.append(f"{owner}: routes must test declared outcomes on {outcome.context_key!r}")
                continue
            if value in seen:
                errors.append(f"{owner}: ambiguous route for outcome {value!r}")
            seen.add(value)
            if value == outcome.error_value and not _failure_destination(rule):
                errors.append(f"{owner}: error_value must route to user or terminate as workflow_failed")
        if fallbacks > 1:
            errors.append(f"{owner}: duplicate outcome fallback")
        for value in sorted(set(outcome.values) - seen):
            errors.append(f"{owner}: missing route for outcome {value!r}")
    if errors:
        raise ValueError("tools.yaml outcome contract mismatch: " + "; ".join(errors))


def resolve_entry_outcome_file(workflow_path: Path, file: str) -> Path:
    """Find an entry_outcome module the way tools are found, inside its own workflow only."""
    root = workflow_path.resolve()
    candidate = next(
        (path for path in (workflow_path / file, workflow_path / "tools" / file) if path.exists()), None,
    )
    if candidate is None:
        raise ValueError(f"entry_outcome file {file!r} was not found in the workflow or its tools/ directory")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"entry_outcome file {file!r} must stay inside its workflow directory")
    if not resolved.is_file() or resolved.suffix != ".py":
        raise ValueError(f"entry_outcome file {file!r} must be a Python file")
    return resolved


def validate_workflow_entry_outcome(
    workflow_config: dict[str, Any], *, workflow_path: Path | None = None,
) -> None:
    """Check the entry outcome's state and, when the workflow is on disk, its module."""
    spec = workflow_config.get("entry_outcome")
    if not spec:
        return
    key = spec["context_key"]
    definitions = (workflow_config.get("context_variables") or {}).get("definitions") or {}
    definition = definitions.get(key) or {}
    source = definition.get("source") or {}
    errors: list[str] = []
    if (
        definition.get("type") != "string"
        or definition.get("authority_class") != "closed_writer_routing_state"
        or definition.get("writer_ids") != ["deterministic_tool"]
        or definition.get("persisted") is not True
        or source.get("type") != "state"
        or source.get("triggers")
        or source.get("default") is not None
    ):
        errors.append(
            f"{key!r} requires a declared persisted string state with default null, "
            "closed_writer_routing_state, and only deterministic_tool writes"
        )
    for tool in workflow_config.get("tools") or []:
        outcome = tool.get("outcome") if isinstance(tool, dict) else None
        if isinstance(outcome, dict) and key in {outcome.get("context_key"), outcome.get("attempts_key")}:
            errors.append(f"{key!r} is already owned by the tools.yaml outcome of {tool.get('function')!r}")
    if workflow_path is not None:
        try:
            resolve_entry_outcome_file(workflow_path, spec["file"])
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        name = workflow_config.get("workflow_name") or "workflow"
        raise ValueError(f"{name} orchestrator.yaml entry_outcome contract mismatch: " + "; ".join(errors))


def _failure_destination(rule: dict[str, Any]) -> bool:
    return rule.get("target_agent") == "user" or (
        rule.get("target_agent") == "terminate" and rule.get("termination_reason") == "workflow_failed"
    )


def _context_expression_refs(expression: str) -> set[str]:
    return {
        match.group(1).strip()
        for match in _CONTEXT_VARIABLE_REF.finditer(expression)
        if match.group(1).strip()
    }


__all__ = [
    "ENTRY_OUTCOME_FACTORY_ONLY",
    "resolve_entry_outcome_file",
    "validate_workflow_context_contract",
    "validate_workflow_entry_outcome",
    "validate_workflow_statusbar_contract",
    "validate_workflow_tool_outcomes",
]
