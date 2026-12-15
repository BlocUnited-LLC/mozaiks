"""Static workflow-plane validation for explicit, untrusted source snapshots."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

import yaml

from .acceptance import ValidationIssue

_REGISTRY_PATH = "workflows/extended_orchestration/extension_registry.json"


@dataclass(frozen=True)
class GeneratedWorkflowValidationRequest:
    """Canonical workspace-relative text files in the workflow plane."""

    files: dict[str, str]


@dataclass(frozen=True)
class GeneratedWorkflowValidationResult:
    passed: bool
    diagnostics: list[ValidationIssue]


def _issue(code: str, message: str, path: str | None = None) -> ValidationIssue:
    return ValidationIssue(gate_id="generated_workflow", code=code, message=message, path=path)


class _WorkflowFileError(ValueError):
    def __init__(self, filename: str, message: str):
        self.filename = filename
        super().__init__(message)


def _parse_file(files: dict[str, str], filename: str, parser: Callable) -> Any:
    try:
        raw = yaml.safe_load(files[filename])
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ValueError(f"{filename} must contain a mapping at root")
        return parser(raw)
    except (ValueError, TypeError, KeyError, yaml.YAMLError, RecursionError) as exc:
        raise _WorkflowFileError(filename, str(exc)) from exc


def _parse_workflow(name: str, files: dict[str, str]) -> dict[str, Any]:
    """Use the runtime's section parsers and merge rules without its import loader."""
    from mozaiksai.core.workflow.declarative.contracts import (
        parse_a2a_config,
        parse_agents_config,
        parse_context_variables_config,
        parse_middleware_config,
        parse_orchestrator_config,
        parse_structured_outputs_config,
        parse_tools_config,
        parse_transition_graph_config,
        parse_ui_config,
    )

    if "orchestrator.yaml" not in files:
        raise ValueError(f"Workflow {name!r} is missing required file: orchestrator.yaml")
    config: dict[str, Any] = _parse_file(files, "orchestrator.yaml", parse_orchestrator_config)
    if config["workflow_name"].lower() != name.lower():
        raise ValueError(f"Workflow {name!r} has mismatched workflow_name {config['workflow_name']!r}")
    for section, parser in {
        "agents": parse_agents_config,
        "transition_graph": parse_transition_graph_config,
        "context_variables": parse_context_variables_config,
        "structured_outputs": parse_structured_outputs_config,
        "middleware": parse_middleware_config,
        "a2a": parse_a2a_config,
    }.items():
        if (filename := f"{section}.yaml") in files:
            config[section] = _parse_file(files, filename, parser)
    if "tools.yaml" in files:
        config.update(_parse_file(files, "tools.yaml", parse_tools_config))
    if "ui_config.yaml" in files:
        config.update(_parse_file(files, "ui_config.yaml", parse_ui_config))
    return config


def _validate_workflow(name: str, files: dict[str, str], config: dict[str, Any]) -> list[str]:
    # This owner parses/compiles ASTs; it never imports or executes candidate modules.
    from factory_app.workflows.AgentGenerator.tools.workflow_quality_gate import (
        _validate_bundle_implementations,
    )
    from mozaiksai.core.workflow.context.authority import build_context_authority_policy
    from mozaiksai.core.workflow.contract_validation import validate_workflow_context_contract
    from mozaiksai.core.workflow.execution.network_graph import compile_transition_rules_to_graph
    from mozaiksai.core.workflow.outputs.structured import build_models_from_config
    from mozaiksai.core.workflow.task_batches import parse_task_batches_config

    batches = None
    if (batch_path := "extended_orchestration/task_batches.yaml") in files:
        batches = _parse_file(files, batch_path, parse_task_batches_config)
    validate_workflow_context_contract(workflow_name=name, workflow_config=config, task_batches=batches)
    agents = (config.get("agents") or {}).get("agents") or {}
    names = set(agents)
    rules = (config.get("transition_graph") or {}).get("transition_rules") or []
    initial = config.get("initial_agent") or next(iter(agents), "user")
    if config.get("initial_agent") is not None or rules:
        if initial not in names and initial.lower() != "user":
            raise ValueError(f"initial_agent {initial!r} must name a declared agent")
        for rule in rules:
            if rule["source_agent"] not in names and rule["source_agent"].lower() != "user":
                raise ValueError(f"Transition source {rule['source_agent']!r} is not a declared agent")
            if rule["target_agent"] not in names and rule["target_agent"].lower() not in {"user", "terminate"}:
                raise ValueError(f"Transition target {rule['target_agent']!r} is not a declared agent")
        policy = build_context_authority_policy(
            workflow_name=name, definitions=(config.get("context_variables") or {}).get("definitions") or {},
            transition_rules=rules,
        )
        compile_transition_rules_to_graph(
            rules, initial_agent_name=initial, agent_id_by_name={agent: agent for agent in names},
            max_turns=config["max_turns"], context_authority_policy=policy,
        )
    structured = config.get("structured_outputs") or {}
    models = build_models_from_config(structured.get("models") or {}, exact_model_ids=frozenset(structured.get("models") or {}))
    for agent, model in (structured.get("registry") or {}).items():
        if agent not in names or (model is not None and model not in models):
            raise ValueError(f"structured_outputs registry has unresolved agent/model binding {agent!r}: {model!r}")
    tools = {"tools": config.get("tools") or [], "lifecycle_tools": config.get("lifecycle_tools") or []}
    for binding in [*tools["tools"], *tools["lifecycle_tools"]]:
        owners = binding.get("agent")
        if owners is not None and any(agent not in names and agent != "all" for agent in ([owners] if isinstance(owners, str) else owners)):
            raise ValueError(f"Tool {binding['function']!r} references an undeclared agent")
    if any(agent not in names for agent in config.get("visual_agents") or []):
        raise ValueError("ui_config.yaml visual_agents references an undeclared agent")
    if batches is not None:
        for batch in batches.batches:
            batch_agents = [batch.trigger_agent, *batch.allowed_execution_agents]
            if batch.recovery:
                batch_agents.append(batch.recovery.trigger_agent)
            if any(agent not in names for agent in batch_agents):
                raise ValueError(f"Task batch {batch.id!r} references an undeclared agent")
    reply_agents = {agent for agent, spec in agents.items() if spec.get("reply_tool")}
    reply_tools = {(tool["file"], tool["function"]) for tool in tools["tools"]
                   if reply_agents.intersection([tool["agent"]] if isinstance(tool["agent"], str) else tool["agent"])}
    return _validate_bundle_implementations(files, tools, config, reply_tools)


def _validate_registry(content: str, configs: dict[str, dict[str, Any]]) -> None:
    from mozaiksai.core.session.workflow_inputs import validate_workflow_input_contracts
    from mozaiksai.core.workflow.pack.config import (
        DEFAULT_WORKFLOW_REGISTRY_EXTENDS,
        load_global_pack_graph,
    )
    from mozaiksai.resources import resolve_factory_workflows_root

    raw = json.loads(content)
    inherited = set()
    if isinstance(raw, dict) and str(raw.get("extends") or "").strip() == DEFAULT_WORKFLOW_REGISTRY_EXTENDS:
        trusted_root = resolve_factory_workflows_root()
        if trusted_root is None:
            raise ValueError("Default workflow registry is unavailable")
        base = load_global_pack_graph(workflows_root=trusted_root)
        if base is None:
            raise ValueError("Default workflow registry is unavailable")
        inherited = {entry.id for entry in base.workflows}
        for name in inherited - configs.keys():
            # Only packaged default data is read; candidate __init__.py is never loaded.
            source = trusted_root / name
            context_files = {path.name: path.read_text(encoding="utf-8") for path in (
                source / "orchestrator.yaml", source / "context_variables.yaml", source / "transition_graph.yaml",
            ) if path.is_file()}
            configs[name] = _parse_workflow(name, context_files)
    # The canonical loader owns overlay/tombstone semantics. Only registry JSON
    # reaches this temporary directory, never any candidate executable source.
    with TemporaryDirectory(prefix="mozaiks-workflow-validation-") as directory:
        root = Path(directory)
        path = root / "extended_orchestration" / "extension_registry.json"
        path.parent.mkdir()
        path.write_text(content, encoding="utf-8")
        pack = load_global_pack_graph(workflows_root=root)
    if pack is None:
        raise ValueError("Workflow registry is unavailable")
    for entry in pack.workflows:
        if entry.id not in configs:
            raise ValueError(f"Registry workflow {entry.id!r} has no source in this workflow snapshot")
        actual_mode = configs[entry.id]["workflow_startup_mode"]
        if entry.startup_mode is not None and entry.startup_mode != actual_mode:
            raise ValueError(f"Registry workflow {entry.id!r} startup_mode differs from orchestrator.yaml")
    validate_workflow_input_contracts(pack, configs)


def validate_generated_workflow_bundle(request: GeneratedWorkflowValidationRequest) -> GeneratedWorkflowValidationResult:
    """Validate the workflow plane without importing candidate code or running agents.

    This is a static contract check, not execution, approval, artifact provenance,
    a sandbox, or a promotion decision. Optional sections use runtime defaults;
    generator-only completeness and prose-quality rules are not applied.
    """
    from factory_app.workflows._shared.artifact_bundle import (
        APP_BUNDLE_MAX_FILE_BYTES,
        APP_BUNDLE_MAX_FILES,
        APP_BUNDLE_MAX_TOTAL_BYTES,
    )
    from mozaiksai.core.artifacts.models import validate_canonical_bundle_name
    from mozaiksai.core.runtime.app.layout_registry import PathScope, validate_registered_path
    from mozaiksai.core.semantics.portable_path import detect_collisions, validate_portable_path
    from mozaiksai.core.workflow.contract_validation import ENTRY_OUTCOME_FACTORY_ONLY

    diagnostics: list[ValidationIssue] = []
    if not isinstance(request.files, dict) or len(request.files) > APP_BUNDLE_MAX_FILES:
        return GeneratedWorkflowValidationResult(False, [_issue("workflow_source_invalid", "Workflow files must be a bounded text file map")])
    grouped: dict[str, dict[str, str]] = {}
    total = 0
    path = None
    try:
        detect_collisions(request.files)
        for path, content in request.files.items():
            portable = validate_portable_path(path)
            if portable.text != path or not isinstance(content, str):
                raise ValueError(f"{path!r} must be a canonical path with text content")
            size = len(content.encode("utf-8"))
            total += size
            if size > APP_BUNDLE_MAX_FILE_BYTES or total > APP_BUNDLE_MAX_TOTAL_BYTES:
                raise ValueError("Workflow source exceeds the existing bundle byte bounds")
            if path == _REGISTRY_PATH:
                continue
            parts = PurePosixPath(path).parts
            if len(parts) < 3 or parts[0] != "workflows" or parts[1].casefold() in {"_shared", "extended_orchestration"}:
                raise ValueError(f"Unknown workflow source path {path!r}")
            validate_canonical_bundle_name(parts[1])
            relative = "/".join(parts[2:])
            validate_registered_path(relative, None, PathScope.WORKFLOW_RELATIVE)
            grouped.setdefault(parts[1], {})[relative] = content
    except (ValueError, TypeError, UnicodeError) as exc:
        return GeneratedWorkflowValidationResult(False, [_issue("workflow_source_invalid", str(exc), getattr(exc, "path", path))])
    configs = {}
    for name, files in sorted(grouped.items()):
        try:
            config = _parse_workflow(name, files)
            if config.get("entry_outcome") is not None:
                # Inherited default workflows are parsed in _validate_registry, not here.
                diagnostics.append(_issue(
                    ENTRY_OUTCOME_FACTORY_ONLY,
                    "entry_outcome is reserved for Factory workflows; generated workflows cannot "
                    "finish a run from code before their agents run",
                    f"workflows/{name}/orchestrator.yaml",
                ))
            for error in _validate_workflow(name, files, config):
                diagnostics.append(_issue("workflow_implementation_invalid", error, f"workflows/{name}"))
            configs[name] = config
        except (ValueError, TypeError, KeyError, yaml.YAMLError, RecursionError) as exc:
            path = f"workflows/{name}"
            if isinstance(exc, _WorkflowFileError):
                path += f"/{exc.filename}"
            diagnostics.append(_issue("workflow_contract_invalid", str(exc), path))
    if _REGISTRY_PATH in request.files:
        try:
            _validate_registry(request.files[_REGISTRY_PATH], configs)
        except (ValueError, TypeError, KeyError, OSError, yaml.YAMLError, RecursionError) as exc:
            diagnostics.append(_issue("workflow_registry_invalid", str(exc), _REGISTRY_PATH))
    return GeneratedWorkflowValidationResult(not diagnostics, diagnostics)
