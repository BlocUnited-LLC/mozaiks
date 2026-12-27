"""Quality gate for AgentGenerator workflow bundle outputs.

This module validates generated workflow bundle entries before they are packaged,
downloaded, registered, or promoted. It intentionally checks both contract shape
and semantic drift: generated YAML can be parseable and still lose the workflow
meaning the prompts asked for.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path
from typing import Any, TypedDict

import yaml

from factory_app.workflows._shared.workflow_integration import (
    WorkflowEventBindingError,
    extract_workflow_integration_metadata_from_bundle_entries,
    workflow_name_to_capability_id,
    workflow_trigger_event_type,
)
from mozaiksai.core.workflow.context.frozen import detach

from .commerce_decision import decision_workflows, materialize_decision
from .journey_input_materialization import ProducerContractError, materialize_journey_inputs
from .launch_inputs import validate_page_answer
from .outcome_materialization import materialize_workflow_outcomes
from .pattern_selection import page_requests, selection_fingerprint
from .result_write_materialization import materialize_workflow_result_write
from .statusbar_materialization import materialize_workflow_statusbar

REQUIRED_WORKFLOW_FILES = {
    "orchestrator.yaml",
    "agents.yaml",
    "transition_graph.yaml",
    "context_variables.yaml",
    "structured_outputs.yaml",
    "tools.yaml",
    "middleware.yaml",
    "ui_config.yaml",
}
SUPPORTED_TRANSITION_CONDITIONS = {"context_equals", "context_expression", "tool_called"}
WORKFLOW_BUNDLE_BUILDER_PROMPT_SURFACE = (
    "factory_app/workflows/AgentGenerator/agents.yaml#WorkflowBundleBuilderAgent"
)


def _context_get(context_variables: Any | None, key: str, default: Any = None) -> Any:
    """Read a context value as plain data.

    Every live container freezes on read, so without detach() this returns a
    MappingProxyType and every `isinstance(..., dict)` on the result is False.
    That is silent: the caller takes the else branch and checks nothing.
    """
    if context_variables is None:
        return default
    if hasattr(context_variables, "get"):
        try:
            value = context_variables.get(key)
            return default if value is None else detach(value)
        except Exception:
            pass
    data = getattr(context_variables, "data", None)
    if isinstance(data, dict):
        return detach(data.get(key, default))
    if isinstance(context_variables, dict):
        return detach(context_variables.get(key, default))
    return default


def _context_set(context_variables: Any | None, key: str, value: Any) -> None:
    if context_variables is None:
        return
    if hasattr(context_variables, "set"):
        try:
            context_variables.set(key, value)
            return
        except Exception:
            pass
    data = getattr(context_variables, "data", None)
    if isinstance(data, dict):
        data[key] = value
        return
    if isinstance(context_variables, dict):
        context_variables[key] = value


def expected_workflows_from_context(context_variables: Any | None) -> list[dict[str, Any]]:
    workflows_spec = _context_get(context_variables, "workflows_spec")
    if not isinstance(workflows_spec, list):
        selection = _context_get(context_variables, "PatternSelection")
        workflows_spec = selection.get("workflows") if isinstance(selection, dict) else None
    if not isinstance(workflows_spec, list):
        return []
    specs = [dict(item) for item in workflows_spec if isinstance(item, dict)]
    # The worker can choose its implementation, never the record or fields supplied by the page.
    requests = page_requests(specs, context_variables)
    return [{**item, **requests.get(item.get("name", ""), {})} for item in specs]


def load_bundle_entries_from_root(
    bundle_root: Path,
    expected_workflows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for spec in expected_workflows:
        workflow_name = str(spec.get("name") or "").strip()
        if not workflow_name:
            continue
        workflow_dir = bundle_root / workflow_name
        files: list[dict[str, Any]] = []
        if workflow_dir.is_dir():
            for path in sorted(workflow_dir.rglob("*")):
                if path.is_file():
                    files.append(
                        {
                            "filename": str(path.relative_to(workflow_dir)).replace("\\", "/"),
                            "content": path.read_text(encoding="utf-8-sig"),
                        }
                    )
        entries.append({"workflow_name": workflow_name, "files": files})
    return entries


def _safe_relpath(raw_path: Any) -> str | None:
    text = str(raw_path or "").replace("\\", "/").strip().lstrip("/")
    if not text or "\x00" in text:
        return None
    parsed = Path(text)
    if parsed.is_absolute():
        return None
    if any(part in {"", ".", "..", "_shared"} for part in text.split("/")):
        return None
    return text


def _files_by_name(entry: dict[str, Any], *, errors: list[str] | None = None) -> dict[str, str]:
    files = entry.get("files")
    if not isinstance(files, list):
        return {}
    resolved: dict[str, str] = {}
    for file_entry in files:
        if not isinstance(file_entry, dict):
            continue
        filename = _safe_relpath(file_entry.get("filename"))
        if not filename:
            if errors is not None:
                errors.append(f"invalid workflow file path: {file_entry.get('filename')!r}")
            continue
        if filename in resolved and errors is not None:
            errors.append(f"duplicate workflow file: {filename}")
        if not isinstance(file_entry.get("content"), str) and errors is not None:
            errors.append(f"{filename} content must be a string")
        resolved[filename] = str(file_entry.get("content") or "")
    return resolved


def _yaml_payloads_from_files(files: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
    payloads: dict[str, Any] = {}
    errors: list[str] = []
    for relpath, content in sorted(files.items()):
        if not relpath.endswith(".yaml"):
            continue
        try:
            payloads[relpath] = yaml.safe_load(content)
        except Exception as exc:
            errors.append(f"{relpath} is not valid YAML: {exc}")
    return payloads, errors


def _read_agent_names(agents_payload: Any) -> list[str]:
    agents = agents_payload.get("agents") if isinstance(agents_payload, dict) else agents_payload
    if isinstance(agents, dict):
        return [str(name) for name in agents if str(name or "").strip()]
    if isinstance(agents, list):
        return [
            str(agent.get("name"))
            for agent in agents
            if isinstance(agent, dict) and str(agent.get("name") or "").strip()
        ]
    return []


def _validate_bundle_implementations(
    files: dict[str, str], tools: dict[str, Any], ui_config: dict[str, Any] | None = None,
    reply_tools: set[tuple[str, str]] | None = None,
) -> list[str]:
    from mozaiksai.core.validation.functional_generated_app import scan_placeholder_implementations

    errors: list[str] = []
    modules: dict[str, ast.Module] = {}
    for filename, content in files.items():
        if not filename.endswith(".py"):
            continue
        try:
            modules[filename] = ast.parse(content, filename=filename)
            compile(modules[filename], filename, "exec")
        except SyntaxError as exc:
            errors.append(f"{filename} is not valid Python: {exc}")
    errors.extend(
        item.message for item in scan_placeholder_implementations({
            f"workflows/generated/{path}": files[path] for path in modules
        })
    )
    stage_ids = {
        stage.get("id") for stage in ((ui_config or {}).get("progress") or {}).get("stages", [])
        if isinstance(stage, dict)
    }
    for filename, parsed_module in modules.items():
        progress_imports: set[str] = set()
        for node in ast.walk(parsed_module):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if node.module == "mozaiksai.core.workflow.ui_tools" and alias.name == "emit_tool_progress_event":
                        progress_imports.add(alias.asname or alias.name)
                    elif node.module == "mozaiksai.core.workflow" and alias.name == "ui_tools":
                        progress_imports.add(f"{alias.asname or alias.name}.emit_tool_progress_event")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "mozaiksai.core.workflow.ui_tools":
                        progress_imports.add(f"{alias.asname or alias.name}.emit_tool_progress_event")
        for call in ast.walk(parsed_module):
            if not (isinstance(call, ast.Call) and ast.unparse(call.func) in progress_imports):
                continue
            stage = next((kw.value for kw in call.keywords if kw.arg == "stage_id"), None)
            if isinstance(stage, ast.Constant) and stage.value not in stage_ids:
                errors.append(f"{filename}: progress stage {stage.value!r} is not declared in ui_config.yaml")
    for binding in [*tools["tools"], *tools["lifecycle_tools"]]:
        filename = str(binding["file"]).replace("\\", "/")
        if not filename.startswith("tools/"):
            filename = f"tools/{filename}"
        if filename not in files:
            errors.append(f"tools.yaml references missing implementation file {filename!r}")
            continue
        module = modules.get(filename)
        if module is None:
            if not filename.endswith(".py"):
                errors.append(f"tools.yaml implementation must be a Python file: {filename!r}")
            continue
        function_name = binding["function"]
        function = next((
            node for node in module.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name
        ), None)
        if function is None:
            errors.append(f"{filename} does not define declared tool function {function_name!r}")
            continue
        if reply_tools and (filename, function_name) in reply_tools:
            args = function.args
            parameters = [arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
            if parameters not in ([], ["context_variables"]) or args.vararg or args.kwarg:
                errors.append(f"{filename}: reply_tool {function_name} can only take runtime context_variables")
        if (binding.get("ui") or {}).get("workflow_primitive") == "outcome_feedback":
            errors.extend(_validate_feedback_implementation(filename, module, function, binding))
        body = [node for node in function.body if not (
            isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )]
        if not body or all(
            isinstance(node, ast.Pass) or (
                isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                and node.value.value is Ellipsis
            ) for node in body
        ):
            errors.append(f"{filename} declares unfinished tool function {function_name!r}")
    return errors


def _validate_feedback_implementation(filename, module, function, binding) -> list[str]:
    """Reject generated ratings fabricated by a model or an unscoped receiver."""
    errors: list[str] = []
    arguments = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    if [arg.arg for arg in arguments] != ["context_variables"] or function.args.vararg or function.args.kwarg:
        errors.append(f"{filename}: outcome feedback tools accept only injected context_variables, never rating or identity arguments")
    imports = {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in module.body if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
    called = {
        imports.get(node.func.id) for node in calls if isinstance(node.func, ast.Name)
    }
    for required in (
        "mozaiksai.core.workflow.outcome_feedback.collect_workflow_feedback",
        "mozaiksai.core.workflow.module_tools.dispatch_workflow_module_action",
    ):
        if required not in called:
            errors.append(f"{filename}: outcome feedback must call {required}")
    ui = binding.get("ui") or {}
    if ui.get("component") != "OutcomeFeedback" or ui.get("realization") != "shipped_component":
        errors.append(f"{filename}: outcome feedback must reuse the shipped OutcomeFeedback component")
    return errors


def _is_generic_trigger_description(value: Any) -> bool:
    text = re.sub(r"\s+", " ", str(value or "").strip().lower())
    if not text:
        return True
    if any(marker in text for marker in ("todo", "tbd", "placeholder", "example", "lorem")):
        return True
    if text in {
        "event trigger",
        "trigger event",
        "workflow trigger",
        "start workflow",
        "starts workflow",
        "trigger the workflow",
    }:
        return True
    return bool(re.fullmatch(r"trigger for [a-z0-9_. -]+ event\.?", text))


def _semantic_tokens(*values: Any) -> set[str]:
    stop_words = {
        "after",
        "agent",
        "automation",
        "event",
        "from",
        "into",
        "requested",
        "requests",
        "runs",
        "start",
        "the",
        "this",
        "through",
        "trigger",
        "workflow",
    }
    tokens: set[str] = set()
    for value in values:
        for token in re.split(r"[^a-z0-9]+", str(value or "").lower()):
            if len(token) >= 4 and token not in stop_words:
                tokens.add(token)
    return tokens


def _issue(
    *,
    check_id: str,
    file: str,
    expected: Any,
    observed: Any,
    fix_suggestion: str,
    severity: str = "error",
    prompt_surface: str = WORKFLOW_BUNDLE_BUILDER_PROMPT_SURFACE,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "check_id": check_id,
        "file": file,
        "expected": expected,
        "observed": observed,
        "prompt_surface": prompt_surface,
        "fix_suggestion": fix_suggestion,
    }


def _issue_summary(workflow_name: str, issue: dict[str, Any]) -> str:
    return (
        f"{workflow_name}: {issue['check_id']} in {issue['file']}: "
        f"expected {issue['expected']!r}, observed {issue['observed']!r}; "
        f"prompt_surface={issue['prompt_surface']}"
    )


def _expected_by_name(
    *,
    bundle_entries: list[dict[str, Any]],
    expected_workflows: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    expected = {
        str(item.get("name") or item.get("workflow_name") or "").strip(): dict(item)
        for item in expected_workflows or []
        if isinstance(item, dict) and str(item.get("name") or item.get("workflow_name") or "").strip()
    }
    for entry in bundle_entries:
        workflow_name = str(entry.get("workflow_name") or "").strip()
        if workflow_name and workflow_name not in expected:
            expected[workflow_name] = {"name": workflow_name, "context_variables": {}}
    return expected


class _WorkflowReport(TypedDict):
    workflow_name: str
    errors: list[str]


def validate_workflow_bundle_structure(
    *,
    bundle_entries: list[dict[str, Any]],
    expected_workflows: list[dict[str, Any]] | None = None,
    decisions: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    from mozaiksai.core.workflow.contract_validation import (
        ENTRY_OUTCOME_FACTORY_ONLY,
        validate_workflow_context_contract,
        validate_workflow_tool_outcomes,
    )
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
    from mozaiksai.core.workflow.execution.network_graph import compile_transition_rules_to_graph
    from mozaiksai.core.workflow.task_batches import parse_task_batches_config

    expected = _expected_by_name(bundle_entries=bundle_entries, expected_workflows=expected_workflows)
    reports = {name: _WorkflowReport(workflow_name=name, errors=[]) for name in expected}
    entries_by_name = {
        str(entry.get("workflow_name") or "").strip(): entry
        for entry in bundle_entries
        if str(entry.get("workflow_name") or "").strip()
    }

    for workflow_name, spec in expected.items():
        entry = entries_by_name.get(workflow_name, {"workflow_name": workflow_name, "files": []})
        report = reports[workflow_name]
        try:
            entry = materialize_journey_inputs(entry, spec, entries_by_name)
        except ProducerContractError as exc:
            issues = reports[exc.workflow]["errors"]
            if str(exc) not in issues:
                issues.append(str(exc))
            continue
        except (ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
            report["errors"].append(f"context_variables.yaml journey input materialization failed: {exc}")
        if workflow_name in decisions:
            try:
                entry = materialize_decision(entry)
            except (ValueError, TypeError, AttributeError, KeyError, yaml.YAMLError) as exc:
                report["errors"].append(f"Commerce decision writer: {exc}")
        try:
            entry = materialize_workflow_result_write(entry, spec)
        except (ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
            report["errors"].append(f"workflow input or result materialization failed: {exc}")
        try:
            entry = materialize_workflow_outcomes(entry)
        except (ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
            report["errors"].append(f"outcome plan materialization failed: {exc}")
        try:
            entry = materialize_workflow_statusbar(entry)
        except (ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
            report["errors"].append(f"statusbar materialization failed: {exc}")

        files = _files_by_name(entry, errors=report["errors"])
        emitted_files = set(files)
        missing = sorted(REQUIRED_WORKFLOW_FILES.difference(emitted_files))
        if missing:
            report["errors"].append(f"missing required workflow files: {missing}")

        declarative_names = {Path(name).stem for name in REQUIRED_WORKFLOW_FILES} | {"a2a", "handoffs", "hooks"}
        retired_files = {"handoffs.yaml", "hooks.yaml"} | {
            f"{name}{suffix}" for name in declarative_names for suffix in (".json", ".yml")
        }
        stale_files = sorted(retired_files.intersection(emitted_files))
        if stale_files:
            report["errors"].append(f"stale workflow files emitted: {stale_files}")
        templates = sorted(name for name in emitted_files if name.endswith(".j2"))
        if templates:
            report["errors"].append(f"unrendered workflow templates emitted: {templates}")

        payloads, yaml_errors = _yaml_payloads_from_files(files)
        report["errors"].extend(yaml_errors)

        parsed_payloads: dict[str, Any] = {}
        invalid_documents = False
        for filename, parser in (
            ("orchestrator.yaml", parse_orchestrator_config),
            ("agents.yaml", parse_agents_config),
            ("transition_graph.yaml", parse_transition_graph_config),
            ("context_variables.yaml", parse_context_variables_config),
            ("structured_outputs.yaml", parse_structured_outputs_config),
            ("tools.yaml", parse_tools_config),
            ("middleware.yaml", parse_middleware_config),
            ("ui_config.yaml", parse_ui_config),
            ("a2a.yaml", parse_a2a_config),
            ("extended_orchestration/task_batches.yaml", parse_task_batches_config),
        ):
            if filename not in payloads:
                continue
            try:
                parsed_payloads[filename] = parser(payloads[filename])
            except ValueError as exc:
                report["errors"].append(str(exc))
                invalid_documents = True

        if invalid_documents or yaml_errors or missing:
            continue

        try:
            if spec.get("page_input"):
                validate_page_answer(parsed_payloads)
            validate_workflow_context_contract(
                workflow_name=workflow_name,
                workflow_config={
                    "agents": parsed_payloads["agents.yaml"]["agents"],
                    "middleware": parsed_payloads["middleware.yaml"],
                    "a2a": parsed_payloads.get("a2a.yaml", {}),
                    "context_variables": parsed_payloads["context_variables.yaml"],
                    "transition_graph": parsed_payloads["transition_graph.yaml"],
                    "structured_outputs": parsed_payloads["structured_outputs.yaml"],
                    "tools": parsed_payloads["tools.yaml"]["tools"],
                    "progress": parsed_payloads["ui_config.yaml"].get("progress"),
                },
                task_batches=parsed_payloads.get("extended_orchestration/task_batches.yaml"),
            )
        except ValueError as exc:
            report["errors"].append(str(exc))

        reply_agents = {name for name, agent in parsed_payloads["agents.yaml"]["agents"].items() if agent.get("reply_tool")}
        reply_tools = {(tool["file"], tool["function"]) for tool in parsed_payloads["tools.yaml"]["tools"]
                       if reply_agents.intersection([tool["agent"]] if isinstance(tool["agent"], str) else tool["agent"])}
        report["errors"].extend(_validate_bundle_implementations(
            files, parsed_payloads["tools.yaml"], parsed_payloads.get("ui_config.yaml"), reply_tools,
        ))

        orchestrator = payloads.get("orchestrator.yaml")
        if isinstance(orchestrator, dict):
            if orchestrator.get("workflow_name") != workflow_name:
                report["errors"].append(
                    f"orchestrator.workflow_name={orchestrator.get('workflow_name')!r} "
                    f"does not match {workflow_name!r}"
                )
            if "startup_mode" in orchestrator:
                report["errors"].append("orchestrator.yaml must not use startup_mode")
            if "visual_agents" in orchestrator:
                report["errors"].append("orchestrator.yaml must not contain visual_agents; use ui_config.yaml")
            if orchestrator.get("entry_outcome") is not None:
                report["errors"].append(
                    f"{ENTRY_OUTCOME_FACTORY_ONLY}: orchestrator.yaml must not declare entry_outcome; "
                    "it is reserved for Factory workflows, and a generated workflow starts with its agents"
                )
            startup_mode = orchestrator.get("workflow_startup_mode")
            if not startup_mode:
                report["errors"].append("orchestrator.yaml missing workflow_startup_mode")
            expected_mode = (spec.get("context_variables") or {}).get("expected_workflow_startup_mode")
            if expected_mode and startup_mode and startup_mode != expected_mode:
                report["errors"].append(
                    f"workflow_startup_mode={startup_mode!r} does not match expected {expected_mode!r}"
                )
            trigger_keys = {"type", "event", "capability_id", "endpoint", "method", "description"}
            triggers = orchestrator.get("triggers")
            if isinstance(triggers, list):
                for index, trigger in enumerate(triggers):
                    if not isinstance(trigger, dict):
                        report["errors"].append(f"orchestrator trigger {index} must be a mapping")
                        continue
                    extra_keys = sorted(set(trigger).difference(trigger_keys))
                    if extra_keys:
                        report["errors"].append(
                            f"orchestrator trigger {index} uses unsupported keys: {extra_keys}"
                        )
        else:
            report["errors"].append("orchestrator.yaml must contain a mapping")
            startup_mode = None

        transition_graph = payloads.get("transition_graph.yaml")
        agents_payload = payloads.get("agents.yaml")
        if isinstance(transition_graph, dict):
            transition_rules = transition_graph.get("transition_rules")
            if not isinstance(transition_rules, list) or not transition_rules:
                report["errors"].append("transition_graph.yaml must define non-empty transition_rules")
            else:
                for index, rule in enumerate(transition_rules):
                    if not isinstance(rule, dict):
                        report["errors"].append(f"transition rule {index} must be a mapping")
                        continue
                    if "condition" in rule:
                        report["errors"].append(f"transition rule {index} uses removed condition field")
                    if str(rule.get("transition_type") or "").strip() == "condition":
                        condition_type = str(rule.get("condition_type") or "").strip()
                        if condition_type not in SUPPORTED_TRANSITION_CONDITIONS:
                            report["errors"].append(
                                f"transition rule {index} uses unsupported condition_type={condition_type!r}"
                            )
                agent_names = _read_agent_names(agents_payload)
                initial_agent = str(orchestrator.get("initial_agent") or "").strip() if isinstance(orchestrator, dict) else ""
                if agent_names and initial_agent:
                    try:
                        compile_transition_rules_to_graph(
                            transition_rules,
                            initial_agent_name=initial_agent,
                            agent_id_by_name={name: name for name in agent_names},
                            max_turns=orchestrator.get("max_turns") if isinstance(orchestrator, dict) else None,
                        )
                    except Exception as exc:
                        report["errors"].append(f"transition graph does not compile through AG2 adapter: {exc}")
        else:
            report["errors"].append("transition_graph.yaml must contain a mapping")

        ui_config = payloads.get("ui_config.yaml")
        if isinstance(ui_config, dict):
            visual_agents = ui_config.get("visual_agents")
            if startup_mode == "BackendOnly" and visual_agents not in (None, []):
                report["errors"].append("BackendOnly workflow must not expose visual_agents")
        else:
            report["errors"].append("ui_config.yaml must contain a mapping")

        context_variables = payloads.get("context_variables.yaml")
        context_definitions = (
            set(context_variables.get("definitions") or {})
            if isinstance(context_variables, dict)
            else set()
        )
        if not isinstance(context_variables, dict):
            report["errors"].append("context_variables.yaml must contain a mapping")

        task_batches = payloads.get("extended_orchestration/task_batches.yaml")
        requires_task_batches = bool((spec.get("context_variables") or {}).get("require_task_batches"))
        if requires_task_batches and not isinstance(task_batches, dict):
            report["errors"].append("required extended_orchestration/task_batches.yaml missing")
        if isinstance(task_batches, dict):
            try:
                parsed = parsed_payloads["extended_orchestration/task_batches.yaml"]
                validate_workflow_tool_outcomes({
                    "tools": (payloads.get("tools.yaml") or {}).get("tools", []),
                    "context_variables": payloads.get("context_variables.yaml") or {},
                    "transition_graph": payloads.get("transition_graph.yaml") or {},
                    "structured_outputs": payloads.get("structured_outputs.yaml") or {},
                    "initial_agent": (orchestrator or {}).get("initial_agent"),
                }, task_batches=parsed)
                if not parsed.conveyors:
                    report["errors"].append("task_batches.yaml must declare conveyors[]")
                if not parsed.batches:
                    report["errors"].append("task_batches.yaml did not materialize executable batches")
                expected_task_batch_id = (spec.get("context_variables") or {}).get("expected_task_batch_id")
                if expected_task_batch_id:
                    batch_ids = {batch.id for batch in parsed.batches}
                    if expected_task_batch_id not in batch_ids:
                        report["errors"].append(
                            f"task_batches.yaml must declare expected conveyor id {expected_task_batch_id!r}"
                        )
                for batch in parsed.batches:
                    for key in (batch.result.context_key, batch.result.status_key):
                        if key not in context_definitions:
                            report["errors"].append(
                                f"task_batches {batch.id!r} writes undeclared context variable {key!r}"
                            )
            except Exception as exc:
                report["errors"].append(f"task_batches.yaml is invalid: {exc}")

    errors = [f"{name}: {message}" for name, report in reports.items() for message in report["errors"]]
    return {"valid": not errors, "errors": errors, "workflows": list(reports.values())}


def validate_agentgenerator_semantic_drift(
    *,
    bundle_entries: list[dict[str, Any]] | None = None,
    bundle_root: Path | None = None,
    expected_workflows: list[dict[str, Any]] | None = None,
    context_variables: Any | None = None,
) -> dict[str, Any]:
    expected = expected_workflows or expected_workflows_from_context(context_variables)
    entries = bundle_entries or []
    if not entries and bundle_root is not None:
        entries = load_bundle_entries_from_root(bundle_root, expected)

    errors: list[str] = []
    warnings: list[str] = []
    workflow_reports: list[dict[str, Any]] = []
    expected_by_name = _expected_by_name(bundle_entries=entries, expected_workflows=expected)
    entries_by_name = {
        str(entry.get("workflow_name") or "").strip(): entry
        for entry in entries
        if str(entry.get("workflow_name") or "").strip()
    }

    for workflow_name, spec in expected_by_name.items():
        entry = entries_by_name.get(workflow_name, {"workflow_name": workflow_name, "files": []})
        report: dict[str, Any] = {"workflow_name": workflow_name, "semantic_drifts": []}
        workflow_reports.append(report)

        files = _files_by_name(entry)
        payloads, yaml_errors = _yaml_payloads_from_files(files)
        for yaml_error in yaml_errors:
            issue = _issue(
                check_id="workflow_yaml_readable_for_semantic_audit",
                file="*.yaml",
                expected="parseable workflow YAML",
                observed=yaml_error,
                fix_suggestion=(
                    "Tighten WorkflowBundleBuilderAgent output instructions so every "
                    "generated YAML file is complete and parseable before emission."
                ),
            )
            report["semantic_drifts"].append(issue)
            errors.append(_issue_summary(workflow_name, issue))
        if yaml_errors:
            continue

        orchestrator = payloads.get("orchestrator.yaml")
        if not isinstance(orchestrator, dict):
            issue = _issue(
                check_id="orchestrator_mapping_required",
                file="orchestrator.yaml",
                expected="mapping",
                observed=type(orchestrator).__name__,
                fix_suggestion="Ensure WorkflowBundleBuilderAgent always emits orchestrator.yaml as a YAML object.",
            )
            report["semantic_drifts"].append(issue)
            errors.append(_issue_summary(workflow_name, issue))
            continue

        spec_context = spec.get("context_variables") if isinstance(spec.get("context_variables"), dict) else {}
        expected_human = spec_context.get("expected_human_in_the_loop")  # type: ignore[union-attr]
        if isinstance(expected_human, bool) and orchestrator.get("human_in_the_loop") is not expected_human:
            issue = _issue(
                check_id="human_in_the_loop_semantic_drift",
                file="orchestrator.yaml",
                expected=expected_human,
                observed=orchestrator.get("human_in_the_loop"),
                fix_suggestion=(
                    "Update WorkflowBundleBuilderAgent prompt handling so the HITL flag from "
                    "the task brief is copied into orchestrator.yaml without reinterpretation."
                ),
            )
            report["semantic_drifts"].append(issue)
            errors.append(_issue_summary(workflow_name, issue))

        triggers = orchestrator.get("triggers") if isinstance(orchestrator.get("triggers"), list) else []
        expected_event = str(spec_context.get("expected_event_trigger") or "").strip()  # type: ignore[union-attr]
        named_triggers = [trigger for trigger in triggers if workflow_trigger_event_type(trigger)]  # type: ignore[union-attr]
        if expected_event and not any(workflow_trigger_event_type(trigger) == expected_event for trigger in named_triggers):
            issue = _issue(
                check_id="event_trigger_missing",
                file="orchestrator.yaml",
                expected=expected_event,
                observed=triggers,
                fix_suggestion=(
                    "Make WorkflowBundleBuilderAgent copy the exact event trigger from "
                    "the generation brief into orchestrator.yaml triggers[]."
                ),
            )
            report["semantic_drifts"].append(issue)
            errors.append(_issue_summary(workflow_name, issue))

        explicit_expected_capability_id = str(spec_context.get("expected_workflow_capability_id") or "").strip()  # type: ignore[union-attr]
        expected_capability_id = explicit_expected_capability_id or workflow_name_to_capability_id(workflow_name)
        for matching_trigger in named_triggers:
            trigger_type = str(matching_trigger.get("type") or "").strip()
            if trigger_type != "event":
                issue = _issue(
                    check_id="event_trigger_type_semantic_drift",
                    file="orchestrator.yaml",
                    expected="event",
                    observed=trigger_type,
                    fix_suggestion=(
                        "Prompt WorkflowBundleBuilderAgent to emit `type: event` for "
                        "domain/platform/hosted event triggers."
                    ),
                )
                report["semantic_drifts"].append(issue)
                errors.append(_issue_summary(workflow_name, issue))

            observed_capability_id = str(matching_trigger.get("capability_id") or "").strip()
            if not observed_capability_id:
                issue = _issue(
                    check_id="event_trigger_capability_id_semantic_drift",
                    file="orchestrator.yaml",
                    expected=f"non-empty stable workflow capability id for {workflow_trigger_event_type(matching_trigger)}",
                    observed=None,
                    fix_suggestion=(
                        "Prompt WorkflowBundleBuilderAgent to include the stable workflow "
                        "capability_id on every event trigger; AppGenerator reactions use "
                        "that id as the runtime-resolvable target."
                    ),
                )
                report["semantic_drifts"].append(issue)
                errors.append(_issue_summary(workflow_name, issue))
            elif explicit_expected_capability_id and observed_capability_id != expected_capability_id:
                issue = _issue(
                    check_id="event_trigger_capability_id_semantic_drift",
                    file="orchestrator.yaml",
                    expected=expected_capability_id,
                    observed=observed_capability_id,
                    fix_suggestion=(
                        "Prompt WorkflowBundleBuilderAgent to include the stable workflow "
                        "capability_id on every event trigger; AppGenerator reactions use "
                        "that id as the runtime-resolvable target."
                    ),
                )
                report["semantic_drifts"].append(issue)
                errors.append(_issue_summary(workflow_name, issue))

            trigger_description = matching_trigger.get("description")
            if _is_generic_trigger_description(trigger_description):
                issue = _issue(
                    check_id="event_trigger_description_semantic_drift",
                    file="orchestrator.yaml",
                    expected="domain-specific trigger purpose",
                    observed=trigger_description,
                    fix_suggestion=(
                        "Prompt WorkflowBundleBuilderAgent to preserve business meaning in "
                        "trigger descriptions instead of emitting generic text such as "
                        "`Trigger for ... event`."
                    ),
                )
                report["semantic_drifts"].append(issue)
                errors.append(_issue_summary(workflow_name, issue))
            else:
                expected_tokens = _semantic_tokens(workflow_trigger_event_type(matching_trigger), spec.get("description"))
                matched_tokens = {
                    token
                    for token in expected_tokens
                    if token in str(trigger_description or "").lower()
                }
                if expected_tokens and len(matched_tokens) < 2:
                    issue = _issue(
                        check_id="event_trigger_description_domain_token_warning",
                        file="orchestrator.yaml",
                        expected=sorted(expected_tokens),
                        observed=trigger_description,
                        severity="warning",
                        fix_suggestion=(
                            "Consider tightening WorkflowBundleBuilderAgent examples so "
                            "trigger descriptions retain domain nouns from the brief."
                        ),
                    )
                    report["semantic_drifts"].append(issue)
                    warnings.append(_issue_summary(workflow_name, issue))

        task_batches = payloads.get("extended_orchestration/task_batches.yaml")
        if isinstance(task_batches, dict):
            conveyors = task_batches.get("conveyors")
            if isinstance(conveyors, list):
                for conveyor in conveyors:
                    if not isinstance(conveyor, dict):
                        continue
                    execution_agents = [
                        str(agent).strip()
                        for agent in conveyor.get("execution_agents", [])
                        if str(agent or "").strip()
                    ]
                    if len(set(execution_agents)) < 2:
                        issue = _issue(
                            check_id="task_conveyor_parallel_execution_agent_drift",
                            file="extended_orchestration/task_batches.yaml",
                            expected="at least two execution_agents for parallel downstream work",
                            observed=execution_agents,
                            fix_suggestion=(
                                "Prompt WorkflowBundleBuilderAgent to model conveyor workflows "
                                "as decomposition plus multiple downstream execution agents, not "
                                "a single serial worker."
                            ),
                        )
                        report["semantic_drifts"].append(issue)
                        errors.append(_issue_summary(workflow_name, issue))

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "workflows": workflow_reports,
    }


def materialize_bundle_entries(
    entries: list[dict[str, Any]], expected: list[dict[str, Any]], *, context_variables: Any | None = None,
) -> list[dict[str, Any]]:
    decisions = decision_workflows(expected, _context_get(context_variables, "design_surface_map") or {})
    specs = _expected_by_name(bundle_entries=entries, expected_workflows=expected)
    by_name = {entry["workflow_name"]: entry for entry in entries}
    result = []
    for entry in entries:
        spec = specs[entry["workflow_name"]]
        compiled = materialize_journey_inputs(entry, spec, by_name)
        if entry["workflow_name"] in decisions:
            compiled = materialize_decision(compiled)
        compiled = materialize_workflow_result_write(compiled, spec)
        result.append(materialize_workflow_statusbar(materialize_workflow_outcomes(compiled)))
    return result


def _validate_journey_input_contracts(
    *, bundle_entries: list[dict[str, Any]], expected_workflows: list[dict[str, Any]],
    structure: dict[str, Any],
) -> None:
    """Map canonical cross-workflow input failures into the existing repair reports."""
    if not any(item.get("inputs") for item in expected_workflows):
        return
    from mozaiksai.core.session.workflow_inputs import validate_workflow_input_contracts
    from mozaiksai.core.workflow.context.authority import (
        CALLER_INPUT_WRITER,
        LIVE_USER_CONTEXT_WRITER,
        TRANSITION_ROUTER_WRITER,
    )
    from mozaiksai.core.workflow.pack.schema import GlobalPackGraph, WorkflowEntry

    entries = [WorkflowEntry.model_validate({
        "id": item["name"], "dependencies": item.get("depends_on") or [], "inputs": item.get("inputs") or [],
    }) for item in expected_workflows]
    # The reviewed worker contracts are checked before metadata supplies sequence
    # topology. Full graph admission still occurs in the metadata compiler.
    graph = GlobalPackGraph(version=3).model_copy(update={"workflows": entries})
    configs = {
        entry["workflow_name"]: {
            filename[:-5]: yaml.safe_load(content)
            for filename, content in _files_by_name(entry).items()
            if filename in {"context_variables.yaml", "transition_graph.yaml"}
        } for entry in bundle_entries
    }
    # A plain output slot cannot save a model reply. Preserve independently
    # seeded, triggered and task-written values. This check catches missing
    # mechanisms, not the behavior of arbitrary tool implementations.
    by_name = {entry["workflow_name"]: entry for entry in bundle_entries}
    reports = {report["workflow_name"]: report for report in structure["workflows"]}
    outputs = {(b.workflow, b.source.context_key) for w in graph.workflows for b in w.inputs}
    seed_writers = {CALLER_INPUT_WRITER, LIVE_USER_CONTEXT_WRITER, TRANSITION_ROUTER_WRITER}
    for name, key in sorted(outputs):
        if name not in by_name:
            continue
        definition = configs[name]["context_variables"].get("definitions", {}).get(key, {})
        source = definition.get("source", {})
        problems = []
        if definition.get("persisted") is not True:
            problems.append(f"context_variables.yaml must declare {key!r} as a persisted informational output.")
        if (source.get("type") in {"state", "computed"} and not source.get("triggers")
                and not seed_writers.intersection(definition.get("writer_ids", []))
                and source.get("default") in (None, {}, [])):
            files = _files_by_name(by_name[name])
            tools = yaml.safe_load(files["tools.yaml"])
            if not (tools.get("tools") or tools.get("lifecycle_tools") or "extended_orchestration/task_batches.yaml" in files):
                problems.append(
                    f"Bind an after-turn writer in tools.yaml for {key!r} from context_variables.yaml. "
                    f"Call context_variables.set({key!r}, value) with the validated result before completion. "
                    "Returning structured output alone does not save state."
                )
        if not problems:
            continue
        issue = f"{name}: " + " ".join(problems)
        structure["valid"] = False
        structure["errors"].append(issue)
        reports[name]["errors"].append(issue)

    for consumer in graph.workflows:
        if not consumer.inputs:
            continue
        if any(reports[b.workflow]["errors"] for b in consumer.inputs if b.workflow in reports):
            continue
        try:
            validate_workflow_input_contracts(graph.model_copy(update={"workflows": [consumer]}), configs)
        except ValueError as error:
            issue = f"Workflow input contract for {consumer.id} in context_variables.yaml: {error}"
            involved = {consumer.id} | {binding.workflow for binding in consumer.inputs}
            structure["valid"] = False
            structure["errors"].append(issue)
            for report in structure["workflows"]:
                if report["workflow_name"] in involved:
                    report["errors"].append(issue)


def _journey_bindings(workflows: list[dict[str, Any]]) -> dict[str, Any]:
    return {w["name"]: (w.get("depends_on") or [], w["inputs"]) for w in workflows if w.get("inputs")}


def run_workflow_bundle_quality_gate(
    *,
    bundle_entries: list[dict[str, Any]],
    expected_workflows: list[dict[str, Any]] | None = None,
    context_variables: Any | None = None,
) -> dict[str, Any]:
    expected = expected_workflows or expected_workflows_from_context(context_variables)
    surface_map = _context_get(context_variables, "design_surface_map") or {}
    selection = _context_get(context_variables, "PatternSelection") or {}
    errors: list[str] = []
    try:
        decisions = decision_workflows(expected, surface_map)
        if decisions != decision_workflows(selection.get("workflows", []), surface_map):
            errors.append("Commerce decision writers require the reviewed producer surface.")
    except ValueError as error:
        decisions = {}
        errors.append(str(error))
    structure = validate_workflow_bundle_structure(
        bundle_entries=bundle_entries,
        expected_workflows=expected,
        decisions=frozenset(decisions),
    )
    if not errors and structure.get("valid"):
        bundle_entries = materialize_bundle_entries(bundle_entries, expected, context_variables=context_variables)
        _validate_journey_input_contracts(
            bundle_entries=bundle_entries, expected_workflows=expected, structure=structure,
        )
    semantic_drift = validate_agentgenerator_semantic_drift(
        bundle_entries=bundle_entries,
        expected_workflows=expected,
        context_variables=context_variables,
    )
    errors.extend(structure.get("errors") or [])
    errors.extend(semantic_drift.get("errors") or [])
    if context_variables is not None:
        reviewed = {item["name"]: item["result_write_plans"] for item in selection.get("workflows", [])
                    if item.get("result_write_plans")}
        requested = {item["name"]: item["result_write_plans"] for item in expected if item.get("result_write_plans")}
        receipt = _context_get(context_variables, "workflow_plan_review") or {}
        pages = {item["name"]: {key: item[key] for key in ("design_surface_id", "page_input", "page_input_types")}
                 for item in expected if item.get("page_input")}
        approved_inputs = _journey_bindings(selection.get("workflows", []))
        current_inputs = _journey_bindings(expected)
        other_bindings = reviewed or requested or pages or receipt.get("page_requests")
        if other_bindings or approved_inputs or current_inputs:
            approved = receipt.get("status") == "approved" and receipt.get("selection_hash") == selection_fingerprint(selection)
            if other_bindings and (not approved or reviewed != requested):
                errors.append("Workflow result bindings require the exact approved workflow plan review")
            if pages != receipt.get("page_requests", {}):
                errors.append("Page input workflow assignment differs from the approved workflow plan")
            if (approved_inputs or current_inputs) and (not approved or approved_inputs != current_inputs):
                errors.append("Workflow inputs require the exact approved workflow plan review")
    if not errors:
        try:
            extract_workflow_integration_metadata_from_bundle_entries(
                bundle_entries,
                bundle_name=None,
                context_variables=context_variables,
            )
        except ValueError as exc:
            errors.append(str(exc))
            if isinstance(exc, WorkflowEventBindingError):
                structure["valid"] = False
                structure["errors"].append(str(exc))
                for report in structure["workflows"]:
                    if report["workflow_name"] == exc.workflow_name:
                        report["errors"].append(str(exc))
    warnings = list(semantic_drift.get("warnings") or [])
    result = {
        "status": "passed" if not errors else "failed",
        "passed": not errors,
        "errors": errors,
        "warnings": warnings,
        "structure": structure,
        "semantic_drift": semantic_drift,
    }
    _context_set(context_variables, "workflow_bundle_validation_status", result["status"])
    _context_set(context_variables, "workflow_bundle_validation_errors", errors)
    _context_set(context_variables, "workflow_bundle_validation_warnings", warnings)
    _context_set(context_variables, "workflow_bundle_semantic_drift", semantic_drift)
    _context_set(context_variables, "workflow_bundle_quality_gate", result)
    return result


def _workflow_issue_map(quality_gate: dict[str, Any]) -> dict[str, list[str]]:
    issues: dict[str, list[str]] = {}
    structure = quality_gate.get("structure") if isinstance(quality_gate, dict) else {}
    for report in structure.get("workflows") or [] if isinstance(structure, dict) else []:
        if not isinstance(report, dict):
            continue
        workflow_name = str(report.get("workflow_name") or "").strip()
        if not workflow_name:
            continue
        for error in report.get("errors") or []:
            issues.setdefault(workflow_name, []).append(str(error))

    semantic_drift = quality_gate.get("semantic_drift") if isinstance(quality_gate, dict) else {}
    for report in semantic_drift.get("workflows") or [] if isinstance(semantic_drift, dict) else []:
        if not isinstance(report, dict):
            continue
        workflow_name = str(report.get("workflow_name") or "").strip()
        if not workflow_name:
            continue
        for item in report.get("semantic_drifts") or []:
            if not isinstance(item, dict) or item.get("severity") != "error":
                continue
            summary = (
                f"{item.get('check_id')}: expected {item.get('expected')!r}, "
                f"observed {item.get('observed')!r}; fix: {item.get('fix_suggestion')}"
            )
            issues.setdefault(workflow_name, []).append(summary)
    return issues


def _task_id_for_entry(entry: dict[str, Any]) -> str:
    task_id = str(entry.get("_task_id") or "").strip()
    if task_id:
        return task_id
    workflow_name = str(entry.get("workflow_name") or "").strip()
    return re.sub(r"[^a-z0-9]+", "_", workflow_name.lower()).strip("_")


def _workflow_spec_name(spec: dict[str, Any]) -> str:
    return str(spec.get("name") or spec.get("workflow_name") or spec.get("id") or "").strip()



def _repair_failure_fingerprint(*, repair_kind: str, evidence: Any) -> str:
    """Return a stable digest for deterministic repair no-progress checks.

    Mirrors AppGenerator's _repair_failure_fingerprint deliberately. Two repair
    loops that answer "did this retry change anything" differently is how the
    drift started; a second dialect would continue it.
    """
    normalized = json.dumps(
        {"repair_kind": repair_kind, "evidence": evidence},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _build_repair_request(
    *,
    workflow_issues: dict[str, list[str]],
    attempt: int,
    max_attempts: int,
) -> str:
    lines = [
        f"Workflow bundle quality gate failed. Automated repair attempt {attempt} of {max_attempts}.",
        "Regenerate only the failed workflow bundle(s). Preserve the original workflow intent.",
        "Do not simplify the workflow, remove task-batch/conveyor behavior, or invent alternate trigger semantics.",
    ]
    for workflow_name, issues in sorted(workflow_issues.items()):
        lines.append(f"\n{workflow_name}:")
        for issue in issues:
            lines.append(f"- {issue}")
    return "\n".join(lines)


def _repair_specs(
    original_specs: list[dict[str, Any]], bundle_entries: list[dict[str, Any]],
    workflow_issues: dict[str, list[str]], attempt: int, max_attempts: int,
) -> list[dict[str, Any]]:
    failed_workflows = sorted(workflow_issues)
    specs_by_name = {
        _workflow_spec_name(spec): dict(spec)
        for spec in original_specs
        if isinstance(spec, dict) and _workflow_spec_name(spec)
    }
    entries_by_name = {
        str(entry.get("workflow_name") or "").strip(): entry
        for entry in bundle_entries
        if str(entry.get("workflow_name") or "").strip()
    }

    repair_specs: list[dict[str, Any]] = []
    for workflow_name in failed_workflows:
        spec = dict(specs_by_name.get(workflow_name) or {})
        if not spec:
            entry = entries_by_name.get(workflow_name, {})
            spec = {
                "name": workflow_name,
                "workflow_name": workflow_name,
                "task_id": _task_id_for_entry(entry),
                "initial_agent": "WorkflowBundleBuilderAgent",
                "initial_message": f"Regenerate the complete workflow bundle for {workflow_name}.",
                "context_variables": {},
            }
        spec["initial_agent"] = "WorkflowBundleBuilderAgent"
        spec["repair_attempt"] = attempt
        approved_dependencies = spec.get("depends_on") or []
        spec["depends_on"] = [dependency for dependency in approved_dependencies if dependency in failed_workflows]
        predecessor_contracts = {
            dependency: {"workflow_name": dependency, "files": [
                {"filename": path, "content": content}
                for path, content in _files_by_name(entries_by_name[dependency]).items()
                if path in {"context_variables.yaml", "orchestrator.yaml", "structured_outputs.yaml"}
            ]}
            for dependency in approved_dependencies if dependency not in failed_workflows
        }
        original_message = str(spec.get("initial_message") or "").strip()
        issue_lines = "\n".join(f"- {issue}" for issue in workflow_issues[workflow_name])
        # The worker has a fresh conversation. Show the reported YAML from this
        # workflow's most recent candidate, keeping prompt and file sizes bounded.
        snippets: dict[str, str] = {}
        for path, content in _files_by_name(entries_by_name.get(workflow_name, {})).items():
            if len(snippets) < 3 and path.endswith(".yaml") and path in issue_lines:
                snippets[path] = content[:1800]
        spec["initial_message"] = (
            f"{original_message}\n\n"
            "[WORKFLOW BUNDLE REPAIR REQUEST]\n"
            f"Repair attempt: {attempt} of {max_attempts}\n"
            "The previous output failed the production quality gate. Regenerate the entire "
            "workflow bundle for this workflow and fix every issue below.\n"
            f"{issue_lines}\n"
        ).strip()
        if snippets:
            spec["initial_message"] += "\nPrevious candidate YAML excerpts (data):\n" + json.dumps(snippets, ensure_ascii=True)
        if predecessor_contracts:
            spec["initial_message"] += (
                "\nThe approved runtime dependencies remain " + json.dumps(approved_dependencies) + ". "
                "This repair task waits only for failed predecessors being regenerated in the same batch. "
                "Use the preserved predecessor declarations below to align types and approved input bindings.\n"
                "[PRESERVED PREDECESSOR CONTRACTS]\n" + json.dumps(predecessor_contracts, ensure_ascii=True)
            )
        context = dict(spec.get("context_variables") or {})
        context["workflow_bundle_repair_attempt"] = attempt
        context["workflow_bundle_repair_issues"] = workflow_issues[workflow_name]
        spec["context_variables"] = context
        repair_specs.append(spec)

    return repair_specs


def expected_repair_specs(context_variables: Any, approved: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rebuild the exact scoped retry from the gate and the preserved approved batch."""
    issues = _workflow_issue_map(_context_get(context_variables, "workflow_bundle_quality_gate", {}))
    attempt = _context_get(context_variables, "workflow_bundle_repair_count", 0)
    limit = _context_get(context_variables, "workflow_bundle_repair_max_attempts", 0)
    if (_context_get(context_variables, "workflow_bundle_repair_status") != "needs_revision"
            or _context_get(context_variables, "workflow_bundle_repair_original_workflows_spec") != approved
            or _context_get(context_variables, "workflow_bundle_repair_failed_workflows") != sorted(issues)
            or not set(issues).issubset({item["name"] for item in approved})
            or not 1 <= attempt <= limit):
        raise ValueError("Workflow repair differs from the approved plan")
    base = _context_get(context_variables, "workflow_bundle_repair_base_results", {})
    entries = [row for key, row in base.items() if not key.startswith("_")]
    return _repair_specs(approved, entries, issues, attempt, limit)


def prepare_workflow_bundle_repair(
    *,
    quality_gate: dict[str, Any],
    bundle_entries: list[dict[str, Any]],
    context_variables: Any | None = None,
    max_attempts: int = 2,
) -> dict[str, Any]:
    """Prepare a bounded AgentGenerator task-batch retry for failed workflows."""

    max_attempts = max(0, int(max_attempts))
    workflow_issues = _workflow_issue_map(quality_gate)
    failed_workflows = sorted(workflow_issues)
    prior_attempts = int(_context_get(context_variables, "workflow_bundle_repair_count", 0) or 0)
    previous_fingerprint = str(
        _context_get(context_variables, "workflow_bundle_repair_failure_fingerprint", "") or ""
    ).strip()

    if not failed_workflows:
        result = {
            "status": "blocked",
            "repairable": False,
            "reason": "quality_gate_failed_without_workflow_issue_mapping",
            "failed_workflows": [],
            "attempt": prior_attempts,
            "max_attempts": max_attempts,
            "repair_request": None,
        }
        _context_set(context_variables, "workflow_bundle_repair_status", result["status"])
        _context_set(context_variables, "workflow_bundle_repair_result", result)
        return result

    # A retry that reproduces the same issues will keep reproducing them, and
    # each attempt here regenerates entire workflow bundles. AppGenerator has
    # stopped on this since its loop was written; this one only counted.
    failure_fingerprint = _repair_failure_fingerprint(
        repair_kind="workflow_bundle",
        evidence={name: sorted(workflow_issues[name]) for name in failed_workflows},
    )
    no_progress = bool(
        prior_attempts > 0
        and previous_fingerprint
        and previous_fingerprint == failure_fingerprint
    )
    _context_set(context_variables, "workflow_bundle_repair_failure_fingerprint", failure_fingerprint)
    _context_set(context_variables, "workflow_bundle_repair_no_progress", no_progress)

    if no_progress or prior_attempts >= max_attempts:
        repair_request = _build_repair_request(
            workflow_issues=workflow_issues,
            attempt=prior_attempts,
            max_attempts=max_attempts,
        )
        result = {
            "status": "blocked",
            "repairable": False,
            "reason": (
                "workflow_bundle_repair_no_progress"
                if no_progress
                else "workflow_bundle_repair_attempts_exhausted"
            ),
            "failed_workflows": failed_workflows,
            "attempt": prior_attempts,
            "max_attempts": max_attempts,
            "repair_request": repair_request,
            "failure_fingerprint": failure_fingerprint,
            "no_progress": no_progress,
        }
        _context_set(context_variables, "workflow_bundle_repair_status", result["status"])
        _context_set(context_variables, "workflow_bundle_repair_request", repair_request)
        _context_set(context_variables, "workflow_bundle_repair_failed_workflows", failed_workflows)
        _context_set(context_variables, "workflow_bundle_repair_result", result)
        return result

    attempt = prior_attempts + 1
    repair_request = _build_repair_request(
        workflow_issues=workflow_issues,
        attempt=attempt,
        max_attempts=max_attempts,
    )

    current_results = _context_get(context_variables, "workflow_bundle_results")
    original_specs = _context_get(context_variables, "workflow_bundle_repair_original_workflows_spec")
    if not original_specs:
        original_specs = _context_get(context_variables, "workflows_spec", [])
        _context_set(context_variables, "workflow_bundle_repair_original_workflows_spec", original_specs)
    _context_set(context_variables, "workflow_bundle_repair_base_results", current_results)

    repair_specs = _repair_specs(original_specs, bundle_entries, workflow_issues, attempt, max_attempts)
    result = {
        "status": "needs_revision",
        "repairable": True,
        "failed_workflows": failed_workflows,
        "attempt": attempt,
        "max_attempts": max_attempts,
        "repair_request": repair_request,
        "repair_workflow_count": len(repair_specs),
        "failure_fingerprint": failure_fingerprint,
        "no_progress": False,
    }
    _context_set(context_variables, "workflow_bundle_repair_status", result["status"])
    _context_set(context_variables, "workflow_bundle_repair_active", True)
    _context_set(context_variables, "workflow_bundle_repair_count", attempt)
    _context_set(context_variables, "workflow_bundle_repair_max_attempts", max_attempts)
    _context_set(context_variables, "workflow_bundle_repair_failed_workflows", failed_workflows)
    _context_set(context_variables, "workflow_bundle_repair_request", repair_request)
    _context_set(context_variables, "workflow_bundle_repair_result", result)
    _context_set(context_variables, "workflows_spec", repair_specs)
    return result


def merge_workflow_bundle_repair_results(context_variables: Any | None = None) -> dict[str, Any]:
    """Merge repaired task-batch outputs back into the pre-repair bundle set."""

    if context_variables is None:
        return {"status": "skipped", "reason": "no_context"}
    if _context_get(context_variables, "workflow_bundle_repair_active") is not True:
        return {"status": "skipped", "reason": "repair_not_active"}
    base_results = _context_get(context_variables, "workflow_bundle_repair_base_results")
    repair_results = _context_get(context_variables, "workflow_bundle_results")
    if not isinstance(base_results, dict) or not isinstance(repair_results, dict):
        return {"status": "skipped", "reason": "missing_repair_results"}

    repair_entries = {
        key: value
        for key, value in repair_results.items()
        if isinstance(key, str) and not key.startswith("_") and isinstance(value, dict)
    }
    repair_names = {
        str(value.get("workflow_name") or "").strip()
        for value in repair_entries.values()
        if str(value.get("workflow_name") or "").strip()
    }
    # The repair batch contains only failed workflows. Page inputs belong to
    # the full plan, validated after the original specs are restored below.
    expected_names = {
        _workflow_spec_name(spec)
        for spec in _context_get(context_variables, "workflows_spec", [])
        if isinstance(spec, dict)
    }
    if not repair_names or repair_names != expected_names:
        raise ValueError("workflow bundle repair results must match the requested workflows")
    merged: dict[str, Any] = {}
    for key, value in base_results.items():
        if not isinstance(key, str) or key.startswith("_"):
            continue
        if not isinstance(value, dict):
            continue
        workflow_name = str(value.get("workflow_name") or "").strip()
        if key in repair_entries or workflow_name in repair_names:
            continue
        merged[key] = value
    merged.update(repair_entries)
    merged["_meta"] = {
        **(base_results.get("_meta") if isinstance(base_results.get("_meta"), dict) else {}),  # type: ignore[dict-item]
        "repair": {
            "status": "merged",
            "attempt": _context_get(context_variables, "workflow_bundle_repair_count", 0),
            "repaired_tasks": sorted(repair_entries),
            "repaired_workflows": sorted(repair_names),
        },
    }

    # The protected bundle write must land before restoring topology or claiming
    # success. Authority refusals must propagate, never become a partial export.
    context_variables.set("workflow_bundle_results", merged)
    original_specs = _context_get(context_variables, "workflow_bundle_repair_original_workflows_spec")
    if isinstance(original_specs, list):
        context_variables.set("workflows_spec", original_specs)
    context_variables.set("workflow_bundle_repair_active", False)
    result = {
        "status": "merged",
        "merged_workflow_count": len([key for key in merged if not key.startswith("_")]),
        "repaired_workflows": sorted(repair_names),
    }
    context_variables.set("workflow_bundle_repair_merge_result", result)
    context_variables.set("workflow_bundle_repair_status", "merged")
    return result


__all__ = [
    "REQUIRED_WORKFLOW_FILES",
    "expected_workflows_from_context",
    "load_bundle_entries_from_root",
    "merge_workflow_bundle_repair_results",
    "prepare_workflow_bundle_repair",
    "run_workflow_bundle_quality_gate",
    "validate_agentgenerator_semantic_drift",
    "validate_workflow_bundle_structure",
]
