"""Factory entry outcomes, and the subscription designer's no-model path for builds that sell nothing.

A build that sells nothing used to ask the designer model anyway. Structured
output validation runs before any auto tool, so a malformed reply failed the
build even though there was nothing to decide. These tests pin, offline, that
such a build now reaches AppGenerator whatever the model would have said, and
that selling builds keep today's path.
"""

from __future__ import annotations

import asyncio
import faulthandler
import inspect
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_ROOT = ROOT / "factory_app" / "workflows"
DESIGNER = WORKFLOWS_ROOT / "SubscriptionContractDesigner"
DESIGNER_NAME = "SubscriptionContractDesigner"

ENTRY = {"file": "decide.py", "function": "decide", "context_key": "toy_entry_outcome", "terminal_values": ["done"]}
ORCHESTRATOR = {
    "schema_version": "mozaiks.orchestrator.v1", "workflow_name": "EntryToy", "workflow_startup_mode": "AgentDriven",
}
CLOSED_STATE = {
    "type": "string", "authority_class": "closed_writer_routing_state", "writer_ids": ["deterministic_tool"],
    "persisted": True, "source": {"type": "state", "default": None},
}


@pytest.fixture(scope="module")
def factory_workflows():
    """Bind the process workflow manager to the real Factory root, as Studio does."""
    from mozaiksai.core.workflow.workflow_manager import initialize_workflows

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MOZAIKS_WORKFLOWS_PATH", str(WORKFLOWS_ROOT))
        patch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(ROOT / "factory_app" / "build_context"))
        initialize_workflows(str(WORKFLOWS_ROOT))
        yield
    initialize_workflows(str(WORKFLOWS_ROOT))


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


def test_orchestrator_parses_entry_outcome_and_rejects_malformed():
    from mozaiksai.core.workflow.declarative.contracts import parse_orchestrator_config

    assert parse_orchestrator_config({**ORCHESTRATOR, "entry_outcome": ENTRY})["entry_outcome"] == ENTRY
    assert parse_orchestrator_config(ORCHESTRATOR)["entry_outcome"] is None


@pytest.mark.parametrize("change", [
    {"file": None}, {"function": None}, {"context_key": None}, {"terminal_values": None},
    {"terminal_values": []}, {"terminal_values": ["done", "done"]}, {"terminal_values": [""]},
    {"terminal_values": [" done"]}, {"file": ""}, {"file": " decide.py"}, {"function": "  "},
    {"context_key": "toy_entry_outcome "}, {"retry": 1}, {"context_key": "structured_output"},
    {"context_key": "ag:toy"},
], ids=lambda change: json.dumps(change))
def test_malformed_entry_outcome_is_refused(change):
    from mozaiksai.core.workflow.declarative.contracts import parse_orchestrator_config

    entry = {**ENTRY, **change}
    entry = {key: value for key, value in entry.items() if value is not None}
    with pytest.raises(ValueError):
        parse_orchestrator_config({**ORCHESTRATOR, "entry_outcome": entry})


def _designer_config() -> dict[str, Any]:
    from mozaiksai.core.workflow.workflow_manager import get_workflow_manager

    return get_workflow_manager()._load_modular_workflow_config(DESIGNER)


def test_designer_declaration_satisfies_the_entry_contract():
    from mozaiksai.core.workflow.contract_validation import validate_workflow_context_contract

    config = _designer_config()
    assert config["entry_outcome"] == {
        "file": "save_subscription_contract.py", "function": "subscription_entry_outcome",
        "context_key": "subscription_contract_entry_outcome", "terminal_values": ["not_monetized"],
    }
    validate_workflow_context_contract(workflow_name=DESIGNER_NAME, workflow_config=config, workflow_path=DESIGNER)
    # The agent never sees how the run ended before it.
    assert "subscription_contract_entry_outcome" not in config["context_variables"]["agents"]["ContractDesignerAgent"]["variables"]


def _toy_config(definition: dict[str, Any] | None, *, tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    from mozaiksai.core.workflow.declarative.contracts import parse_context_variables_config

    definitions = {"toy_entry_outcome": definition} if definition is not None else {}
    return {
        "workflow_name": "EntryToy", "entry_outcome": dict(ENTRY), "tools": tools or [],
        "context_variables": parse_context_variables_config({"definitions": definitions}),
    }


def test_closed_deterministic_null_state_is_accepted():
    from mozaiksai.core.workflow.contract_validation import validate_workflow_entry_outcome

    validate_workflow_entry_outcome(_toy_config(CLOSED_STATE))


@pytest.mark.parametrize("case", [
    "undeclared", "integer", "agent_text_writer", "extra_writer", "mutable", "not_persisted", "default",
    "tool_context_key", "tool_attempts_key",
])
def test_entry_outcome_state_must_be_closed_deterministic_null_state(case):
    from mozaiksai.core.workflow.contract_validation import validate_workflow_entry_outcome

    definition: dict[str, Any] | None = json.loads(json.dumps(CLOSED_STATE))
    tools: list[dict[str, Any]] = []
    assert definition is not None
    if case == "undeclared":
        definition = None
    elif case == "integer":
        definition["type"] = "integer"
    elif case == "agent_text_writer":
        definition["writer_ids"] = ["agent_text"]
    elif case == "extra_writer":
        definition["writer_ids"] = ["deterministic_tool", "transition_router"]
    elif case == "mutable":
        definition["authority_class"] = "mutable_workflow_state"
    elif case == "not_persisted":
        definition["persisted"] = False
    elif case == "default":
        definition["source"]["default"] = "done"
    else:
        outcome = {"context_key": "other_status", "attempts_key": "other_attempts"}
        outcome["context_key" if case == "tool_context_key" else "attempts_key"] = "toy_entry_outcome"
        tools = [{"function": "check", "outcome": outcome}]
    with pytest.raises(ValueError, match="entry_outcome contract mismatch"):
        validate_workflow_entry_outcome(_toy_config(definition, tools=tools))


def test_entry_outcome_file_must_stay_inside_its_workflow(tmp_path):
    from mozaiksai.core.workflow.contract_validation import validate_workflow_entry_outcome

    workflow = tmp_path / "workflows" / "EntryToy"
    (workflow / "tools").mkdir(parents=True)
    (workflow / "tools" / "decide.py").write_text("async def decide(context_variables=None):\n    return None\n")
    (tmp_path / "workflows" / "_shared").mkdir()
    (tmp_path / "workflows" / "_shared" / "x.py").write_text("async def decide(context_variables=None):\n    return None\n")
    (tmp_path / "outside.py").write_text("")
    validate_workflow_entry_outcome(_toy_config(CLOSED_STATE), workflow_path=workflow)
    for file in ("../_shared/x.py", "missing.py", "tools", str(tmp_path / "outside.py")):
        config = _toy_config(CLOSED_STATE)
        config["entry_outcome"]["file"] = file
        with pytest.raises(ValueError, match="entry_outcome file"):
            validate_workflow_entry_outcome(config, workflow_path=workflow)


def test_generated_workflows_cannot_declare_an_entry_outcome():
    from mozaiksai.core.validation import (
        GeneratedWorkflowValidationRequest,
        validate_generated_workflow_bundle,
    )
    from mozaiksai.core.workflow.contract_validation import ENTRY_OUTCOME_FACTORY_ONLY
    from tests.test_generated_workflow_validation_public_api import _files, _registry

    files = _files()
    orchestrator = yaml.safe_load(files["workflows/Support/orchestrator.yaml"])
    orchestrator["entry_outcome"] = {**ENTRY, "context_key": "support_entry_outcome"}
    files["workflows/Support/orchestrator.yaml"] = yaml.safe_dump(orchestrator)
    files["workflows/Support/context_variables.yaml"] = yaml.safe_dump({"definitions": {"support_entry_outcome": CLOSED_STATE}})
    result = validate_generated_workflow_bundle(GeneratedWorkflowValidationRequest(files))
    assert not result.passed
    refused = [issue for issue in result.diagnostics if issue.code == ENTRY_OUTCOME_FACTORY_ONLY]
    assert [issue.path for issue in refused] == ["workflows/Support/orchestrator.yaml"]

    # Extending the default registry inherits the designer, whose entry outcome is Factory-owned.
    inherited = validate_generated_workflow_bundle(GeneratedWorkflowValidationRequest({
        **_files(),
        "workflows/extended_orchestration/extension_registry.json": json.dumps(
            {**_registry("Support"), "extends": "mozaiks.default_workflow_registry"},
        ),
    }))
    assert inherited.passed, inherited.diagnostics
    assert not [issue for issue in inherited.diagnostics if issue.code == ENTRY_OUTCOME_FACTORY_ONLY]


def test_agentgenerator_quality_gate_refuses_an_entry_outcome(tmp_path):
    """The generator's own gate, not only the bundle facade, sends it back to repair."""
    from factory_app.workflows.AgentGenerator.tools.workflow_quality_gate import (
        load_bundle_entries_from_root,
        validate_workflow_bundle_structure,
    )
    from mozaiksai.core.workflow.contract_validation import ENTRY_OUTCOME_FACTORY_ONLY
    from tests.test_smoke_agentgenerator_live_pack import _write_valid_workflow

    results = {}
    for variant in ("baseline", "entry_outcome"):
        workflow = tmp_path / variant / "EntryReview"
        _write_valid_workflow(workflow, workflow.name)
        if variant == "entry_outcome":
            orchestrator = yaml.safe_load((workflow / "orchestrator.yaml").read_text(encoding="utf-8"))
            orchestrator["entry_outcome"] = {**ENTRY, "context_key": "entry_review_outcome"}
            (workflow / "orchestrator.yaml").write_text(yaml.safe_dump(orchestrator), encoding="utf-8")
            context = yaml.safe_load((workflow / "context_variables.yaml").read_text(encoding="utf-8"))
            context["definitions"]["entry_review_outcome"] = CLOSED_STATE
            (workflow / "context_variables.yaml").write_text(yaml.safe_dump(context), encoding="utf-8")
            (workflow / "tools").mkdir(exist_ok=True)
            (workflow / "tools" / "decide.py").write_text(
                "async def decide(context_variables=None):\n    return 'done'\n", encoding="utf-8",
            )
        expected = [{"name": workflow.name}]
        results[variant] = validate_workflow_bundle_structure(
            bundle_entries=load_bundle_entries_from_root(tmp_path / variant, expected), expected_workflows=expected,
        )

    assert results["baseline"]["valid"] is True, results["baseline"]["errors"]
    assert results["entry_outcome"]["valid"] is False
    assert [error for error in results["entry_outcome"]["errors"] if ENTRY_OUTCOME_FACTORY_ONLY in error]


def test_every_factory_entry_outcome_resolves():
    import importlib

    from mozaiksai.core.workflow.contract_validation import resolve_entry_outcome_file

    declared = 0
    for orchestrator in sorted(WORKFLOWS_ROOT.glob("*/orchestrator.yaml")):
        spec = (yaml.safe_load(orchestrator.read_text(encoding="utf-8")) or {}).get("entry_outcome")
        if not spec:
            continue
        declared += 1
        file = resolve_entry_outcome_file(orchestrator.parent, spec["file"])
        module_name = ".".join(file.relative_to(ROOT).with_suffix("").parts)
        function = getattr(importlib.import_module(module_name), spec["function"])
        assert callable(function)
        assert "context_variables" in inspect.signature(function).parameters
    assert declared >= 1


# ---------------------------------------------------------------------------
# Runtime: a toy workflow under a temporary Factory root
# ---------------------------------------------------------------------------

_ENTRY_TEMPLATE = '''
from pathlib import Path


async def decide(context_variables=None):
    Path({marker!r}).write_text("called", encoding="utf-8")
{body}
'''
_BODIES = {
    "terminal": "    return 'done'",
    "none": "    return None",
    "undeclared": "    return 'other'",
    "write_then_none": "    context_variables['toy_note'] = 'noted'\n    return None",
    "raises": "    raise RuntimeError('entry function defect')",
}


def _app_workspace(monkeypatch, tmp_path: Path) -> Path:
    """An app workspace made active the way hosts make it active, through PLATFORM_PATH."""
    workspace = tmp_path / "workspace"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "app.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PLATFORM_PATH", str(workspace))
    return workspace


def _toy_policy():
    from mozaiksai.core.workflow.context.authority import build_context_authority_policy
    from mozaiksai.core.workflow.declarative.contracts import parse_context_variables_config

    definitions = parse_context_variables_config({"definitions": {
        "toy_entry_outcome": CLOSED_STATE, "toy_note": CLOSED_STATE,
    }})["definitions"]
    return build_context_authority_policy(workflow_name="EntryToy", definitions=definitions, transition_rules=[])


def _fake_run_host(monkeypatch, order: list[str]):
    from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.core.workflow import orchestration_patterns as orchestration

    events: list[dict[str, Any]] = []

    async def persist(**kwargs):
        order.append("persist")

    async def completed(*args, **kwargs):
        order.append("completed")
        return True

    async def failed(*args, **kwargs):
        order.append("failed")
        return True

    async def send(event, chat_id):
        events.append(event)
        if event.get("kind") == "run_complete":
            order.append("run_complete")

    pm = SimpleNamespace(
        assert_chat_resumable=AsyncMock(return_value=None), load_run_events=AsyncMock(return_value=[]),
        create_chat_session=AsyncMock(), get_or_assign_cache_seed=AsyncMock(return_value=1),
        fetch_chat_session_extra_context=AsyncMock(return_value={}),
        persist_context_variables=AsyncMock(side_effect=persist),
        mark_chat_completed=AsyncMock(side_effect=completed), mark_chat_failed=AsyncMock(side_effect=failed),
    )
    monkeypatch.setattr(orchestration, "AG2PersistenceManager", lambda: pm)
    # Importing mozaiksai.hosts.studio registers Studio's session hook on the
    # process registry, and that hook requires a registered build target. The
    # fake host has no app registry, so it runs on an empty registry whatever
    # an earlier test in this process imported.
    hooks = PlatformHookRegistry()
    monkeypatch.setattr(orchestration, "get_platform_hooks", lambda: hooks)
    monkeypatch.setattr(SimpleTransport, "get_instance", AsyncMock(return_value=SimpleNamespace(
        connections={}, send_event_to_ui=send,
    )))
    return pm, events


def _toy_run(monkeypatch, tmp_path, body: str, *, placement: str = "factory"):
    from mozaiksai.core.ports.orchestration import RunStatus
    from mozaiksai.core.workflow import orchestration_patterns as orchestration
    from mozaiksai.core.workflow import task_batches
    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
    from mozaiksai.core.workflow.execution import entry_outcome, lifecycle
    from mozaiksai.core.workflow.outputs import structured
    from mozaiksai.core.workflow.workflow_manager import workflow_manager
    from tests.test_ag2_network_execution_alignment import _DeterministicAgent

    # The entry loader puts the workflow on sys.path, as the tools loader does.
    monkeypatch.setattr(sys, "path", list(sys.path))
    factory_root = tmp_path / "factory" / "workflows"
    # The active app is a separate workspace, as in Studio with a selected app.
    workspace = _app_workspace(monkeypatch, tmp_path)
    workflow = {
        "factory": factory_root,
        "app": workspace / "workflows",
        # Another copy of the Factory tree, e.g. a bind mount named by MOZAIKS_WORKFLOWS_PATH.
        "copy": tmp_path / "mounted" / "factory_app" / "workflows",
    }[placement] / "EntryToy"
    (workflow / "tools").mkdir(parents=True)
    marker = tmp_path / "entry-called.txt"
    (workflow / "tools" / "decide.py").write_text(
        _ENTRY_TEMPLATE.format(marker=str(marker), body=_BODIES[body]), encoding="utf-8",
    )
    monkeypatch.setattr(workflow_manager, "resolve_workflow_path", lambda name: workflow)
    monkeypatch.setattr(entry_outcome, "resolve_factory_workflows_root", lambda: factory_root)
    monkeypatch.setattr(orchestration, "_load_workflow_config", lambda name: {
        "config": {"workflow_startup_mode": "AgentDriven", "entry_outcome": dict(ENTRY)}, "max_turns": 2,
        "workflow_startup_mode": "AgentDriven", "initial_agent_name": "Worker",
    })
    monkeypatch.setattr(task_batches, "load_task_batches_config", lambda name: None)
    monkeypatch.setattr(structured, "load_workflow_structured_outputs", lambda name: ({}, {}))
    monkeypatch.setattr(lifecycle, "get_lifecycle_manager", lambda name: SimpleNamespace(
        trigger_before_chat=AsyncMock(), execute_trigger=AsyncMock(),
    ))
    network = AsyncMock(return_value=SimpleNamespace(
        status=RunStatus.COMPLETED, error=None, context_variables={}, wal=[], agent_name_by_id={},
        channel_id="channel", close_reason=None, structured_outputs=[], failure_message=None,
    ))
    monkeypatch.setattr(orchestration, "_run_ag2_network_phase", network)
    order: list[str] = []
    pm, events = _fake_run_host(monkeypatch, order)
    agents_factory = AsyncMock(return_value={"Worker": _DeterministicAgent("Worker", "unused")})
    policy = _toy_policy()
    data = {"app_id": "app", "chat_id": "chat", "user_id": "user", "workflow_name": "EntryToy",
            "toy_entry_outcome": None, "toy_note": None}

    async def run(**kwargs):
        return await orchestration.run_workflow_orchestration(
            workflow_name="EntryToy", chat_id="chat", app_id="app", user_id="user",
            agents_factory=agents_factory,
            context_factory=lambda: ContextVariablesBridge(dict(data), authority_policy=policy),
            **kwargs,
        )

    return SimpleNamespace(run=run, network=network, pm=pm, events=events, order=order, marker=marker,
                           agents_factory=agents_factory)


@pytest.mark.asyncio
async def test_terminal_entry_outcome_completes_without_any_agent(monkeypatch, tmp_path):
    from mozaiksai.core.adapters.ag2_orchestration import AG2OrchestrationAdapter
    from mozaiksai.core.ports.orchestration import RunRequest, RunStatus
    from mozaiksai.core.workflow import orchestration_patterns as orchestration
    from mozaiksai.core.workflow.pack.journey_orchestrator import _is_successful_completion

    toy = _toy_run(monkeypatch, tmp_path, "terminal")
    chat_logger = MagicMock()
    monkeypatch.setattr(orchestration, "chat_logger", chat_logger)
    result = await toy.run()

    assert result["run_completed"] is True and result["failed"] is False
    # The same settled line as a run that went through its agents.
    settled = [call.args for call in chat_logger.info.call_args_list if "WORKFLOW_COMPLETED" in call.args[0]]
    assert len(settled) == 1 and settled[0][1:3] == ("ENTRYTOY", "chat") and "agents=0" in settled[0][0]
    assert result["agents_created"] == 0 and result["agent_turns"] == 0
    assert result["entry_outcome"] == "done"
    toy.agents_factory.assert_not_awaited()
    toy.network.assert_not_awaited()
    persisted = toy.pm.persist_context_variables.await_args.kwargs
    assert persisted["workflow_name"] == "EntryToy" and persisted["variables"]["toy_entry_outcome"] == "done"
    # Durable before announced: the journey advances only from a stored completion.
    assert toy.order[:3] == ["persist", "completed", "run_complete"]
    assert "failed" not in toy.order
    announced = [event for event in toy.events if event.get("kind") == "run_complete"]
    assert len(announced) == 1 and _is_successful_completion(announced[0])
    interpreted = AG2OrchestrationAdapter()._interpret_result(
        RunRequest(workflow_name="EntryToy", app_id="app", chat_id="chat", user_id="user"), result,
    )
    assert interpreted.status is RunStatus.COMPLETED


@pytest.mark.asyncio
async def test_none_runs_the_declared_graph_and_records_nothing(monkeypatch, tmp_path):
    toy = _toy_run(monkeypatch, tmp_path, "none")
    result = await toy.run()

    assert toy.marker.exists()
    toy.network.assert_awaited_once()
    assert result["agents_created"] == 1 and "entry_outcome" not in result
    assert toy.pm.persist_context_variables.await_args.kwargs["variables"]["toy_entry_outcome"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "error", "match"), [
    ("undeclared", ValueError, "undeclared value"),
    ("write_then_none", ValueError, "without ending the run"),
    ("raises", RuntimeError, "entry function defect"),
])
async def test_a_defective_entry_outcome_fails_the_run_without_a_model_turn(monkeypatch, tmp_path, body, error, match):
    toy = _toy_run(monkeypatch, tmp_path, body)
    with pytest.raises(error, match=match):
        await toy.run()

    assert toy.marker.exists()
    toy.pm.mark_chat_failed.assert_awaited_once()
    toy.pm.mark_chat_completed.assert_not_awaited()
    toy.agents_factory.assert_not_awaited()
    toy.network.assert_not_awaited()


@pytest.mark.asyncio
async def test_resumes_never_rerun_the_entry_outcome(monkeypatch, tmp_path):
    toy = _toy_run(monkeypatch, tmp_path, "raises")
    await toy.run(resume_existing_only=True)

    assert not toy.marker.exists()
    toy.network.assert_awaited_once()
    toy.pm.mark_chat_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_refuses_an_entry_outcome_served_from_the_app_workflows_root(monkeypatch, tmp_path):
    from mozaiksai.core.workflow.contract_validation import ENTRY_OUTCOME_FACTORY_ONLY

    toy = _toy_run(monkeypatch, tmp_path, "terminal", placement="app")
    with pytest.raises(ValueError, match=ENTRY_OUTCOME_FACTORY_ONLY):
        await toy.run()

    assert not toy.marker.exists()
    toy.pm.mark_chat_failed.assert_awaited_once()
    toy.network.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_copy_of_the_factory_tree_still_finishes_from_code(monkeypatch, tmp_path):
    """The workflows root and the factory app root are two copies of one tree (a bind mount over a wheel)."""
    toy = _toy_run(monkeypatch, tmp_path, "terminal", placement="copy")
    result = await toy.run()

    assert result["entry_outcome"] == "done" and result["failed"] is False
    toy.agents_factory.assert_not_awaited()
    toy.pm.mark_chat_failed.assert_not_awaited()


def test_the_designer_keeps_its_entry_outcome_under_split_factory_roots(monkeypatch, tmp_path):
    """Studio bound to this checkout's designer while the factory app root names another install."""
    from mozaiksai.core.workflow.execution.entry_outcome import require_factory_entry_outcome

    other = tmp_path / "site-packages" / "factory_app"
    (other / "workflows").mkdir(parents=True)
    (other / "app").mkdir()
    (other / "app" / "app.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("MOZAIKS_FACTORY_APP_PATH", str(other))
    # Studio bootstrap points PLATFORM_PATH at the factory app root it resolves.
    monkeypatch.setenv("PLATFORM_PATH", str(other))
    require_factory_entry_outcome(DESIGNER_NAME, DESIGNER)
    # A selected app workspace as the active app.
    _app_workspace(monkeypatch, tmp_path)
    require_factory_entry_outcome(DESIGNER_NAME, DESIGNER)
    # The packaged Factory as the active app.
    monkeypatch.delenv("MOZAIKS_FACTORY_APP_PATH")
    monkeypatch.setenv("PLATFORM_PATH", str(ROOT / "factory_app"))
    require_factory_entry_outcome(DESIGNER_NAME, DESIGNER)


def test_the_container_layout_keeps_the_designer_entry_outcome(monkeypatch, tmp_path):
    """infra/docker/Dockerfile: a wheel install, factory_app copied to /app, and `mozaiks serve . --host studio`.

    The active app is that copy's factory_app/app, so the app's own workflows
    root is the served Factory tree while the packaged Factory root is the
    installed one.
    """
    from mozaiks_cli.commands.serve import _resolve_app_root
    from mozaiksai.core.workflow.execution.entry_outcome import require_factory_entry_outcome
    from mozaiksai.core.workflow.paths import candidate_app_workflows_roots, resolve_active_app_root
    from mozaiksai.hosts.bootstrap import resolve_repo_host_defaults
    from mozaiksai.resources import resolve_factory_workflows_root

    container = tmp_path / "app"
    (container / "factory_app" / "app").mkdir(parents=True)
    (container / "factory_app" / "app" / "app.json").write_text("{}", encoding="utf-8")
    served = container / "factory_app" / "workflows" / DESIGNER_NAME
    served.mkdir(parents=True)
    monkeypatch.delenv("MOZAIKS_FACTORY_APP_PATH", raising=False)
    app_root = _resolve_app_root(container)
    environ = {
        "PLATFORM_PATH": str(app_root), "MOZAIKS_APP_WORKSPACE_PATH": str(app_root),
        "MOZAIKS_WORKFLOWS_PATH": str(served.parent),  # docker-compose.prod.yml
    }
    monkeypatch.setenv("PLATFORM_PATH", resolve_repo_host_defaults("studio", environ)["PLATFORM_PATH"])

    assert candidate_app_workflows_roots(resolve_active_app_root()) == (served.parent.resolve(),)
    assert resolve_factory_workflows_root() != served.parent.resolve()
    require_factory_entry_outcome(DESIGNER_NAME, served)


def test_an_app_workflow_with_an_entry_outcome_fails_to_load(monkeypatch, tmp_path, factory_workflows):
    import shutil

    from mozaiksai.core.workflow.contract_validation import ENTRY_OUTCOME_FACTORY_ONLY
    from mozaiksai.core.workflow.workflow_manager import get_workflow_manager

    workspace = _app_workspace(monkeypatch, tmp_path)
    copy = workspace / "workflows" / DESIGNER_NAME
    shutil.copytree(DESIGNER, copy, ignore=shutil.ignore_patterns("__pycache__"))
    manager = get_workflow_manager()
    monkeypatch.setattr(manager, "resolve_workflow_path", lambda name: copy)
    with pytest.raises(ValueError, match=ENTRY_OUTCOME_FACTORY_ONLY):
        manager._load_single_workflow(DESIGNER_NAME)


# ---------------------------------------------------------------------------
# The subscription designer
# ---------------------------------------------------------------------------

DESIGNER_CHAT = "chat-designer-entry"


class _RecordingAgents:
    """agents_factory that records every call and hands out one designer stub."""

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.calls: list[tuple[Any, ...]] = []

    async def __call__(self, *args: Any) -> dict[str, Any]:
        self.calls.append(args)
        return {"ContractDesignerAgent": self.agent}


def _designer_agent(reply: str):
    from tests.test_ag2_network_execution_alignment import _DeterministicAgent

    class _RaisingAgent(_DeterministicAgent):
        async def ask(self, *msg: Any, **kwargs: Any):  # type: ignore[override]
            self.ask_calls.append({"msg": msg, "kwargs": kwargs})
            raise AssertionError("The designer model must not be asked when nothing is sold")

    if reply == "raises":
        return _RaisingAgent("ContractDesignerAgent", "unused")
    return _DeterministicAgent("ContractDesignerAgent", {"empty_object": "{}", "prose": "Sure! No plans needed."}[reply])


_RUN_LIMIT_SECONDS = 120


async def _bounded(coro):
    """Run a designer run, failing fast with every stack if it never finishes.

    These tests drive the real AG2 network phase. A hang must fail in minutes
    with the blocked frames, not wait for CI's six-hour job limit: an asyncio
    wait catches a stuck await, and if the event loop itself is blocked (so that
    wait can never fire) faulthandler dumps every thread's stack and ends the
    test process with a failure.
    """
    faulthandler.dump_traceback_later(_RUN_LIMIT_SECONDS + 30, exit=True)
    task = asyncio.ensure_future(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=_RUN_LIMIT_SECONDS)
        if not done:
            for pending in asyncio.all_tasks():
                pending.print_stack(file=sys.stderr)
            task.cancel()
            raise AssertionError(f"designer run did not finish within {_RUN_LIMIT_SECONDS}s")
        return task.result()
    finally:
        faulthandler.cancel_dump_traceback_later()


def _designer_run(
    monkeypatch, *, monetization_enabled: bool, concept: dict[str, Any] | None = None,
    builder_options: dict[str, Any] | None = None,
):
    """The real designer config, a fake host, and the draft design store."""
    from factory_app.workflows._shared import revision_app_source, subscription_contract_context
    from mozaiksai.core import artifacts
    from mozaiksai.core.workflow import orchestration_patterns as orchestration
    from mozaiksai.core.workflow.context.adapter import create_context_container
    from mozaiksai.core.workflow.context.authority import build_context_authority_policy
    from mozaiksai.core.workflow.execution import lifecycle
    from tests.factory_export_fixture import draft_inputs, summary_record

    records, seed = draft_inputs(app="app_test", user="user_1")
    records.pop("draft-subscription_contract")
    store = SimpleNamespace(get_build_record=AsyncMock(
        side_effect=lambda *, app_id, build_record_id: records.get(build_record_id),
    ))
    monkeypatch.setattr(subscription_contract_context, "get_artifact_store", lambda: store)
    monkeypatch.setattr(revision_app_source, "get_artifact_store", lambda: store)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    captured: dict[str, Any] = {}

    async def persist_summary_artifact(**kwargs):
        captured.update(kwargs)
        record = summary_record("subscription_contract", kwargs["summary_payload"], app="app_test", user="user_1")
        record.id = "entry-subscription"
        record.canonical_inputs_version = dict(kwargs["canonical_inputs_version"] or {})
        record.source_chat_id = kwargs["source_chat_id"]
        record.commit_metadata.source_chat_id = kwargs["source_chat_id"]
        records[record.id] = record
        return record

    # The entry module is loaded from its file, so patch the name it imports.
    monkeypatch.setattr(artifacts, "persist_summary_artifact", persist_summary_artifact)
    monkeypatch.setattr(lifecycle, "get_lifecycle_manager", lambda name: SimpleNamespace(
        trigger_before_chat=AsyncMock(), execute_trigger=AsyncMock(),
    ))
    order: list[str] = []
    pm, events = _fake_run_host(monkeypatch, order)
    monkeypatch.setattr(sys, "path", list(sys.path))

    config = _designer_config()
    policy = build_context_authority_policy(
        workflow_name=DESIGNER_NAME, definitions=config["context_variables"]["definitions"],
        transition_rules=config["transition_graph"]["transition_rules"],
    )
    binding = {**seed["run_build_binding"], "phase": "genesis"}
    data = {
        "app_id": "factory-host", "chat_id": DESIGNER_CHAT, "user_id": "user_1", "workflow_name": DESIGNER_NAME,
        "run_build_binding": binding, "workflow_sequence": "build", "coding_participation": "guided",
        "monetization_enabled": monetization_enabled, "builder_options": builder_options or {},
        "concept_blueprint": concept if concept is not None else {"app_name": "Tool Library"},
        "design_docs_artifact_version_id": seed["design_docs_artifact_version_id"],
        "design_surface_map": seed["design_surface_map"], "experience_spec": {"pages": []}, "data_contract": None,
        "backend_design_document": seed["backend_design_document"],
        "subscription_contract": None, "subscription_contract_files": [],
        "subscription_contract_artifact_version_id": None, "subscription_contract_entry_outcome": None,
        "subscription_contract_review_status": "blocked", "subscription_contract_review_attempts": 0,
        "subscription_contract_review_response": None,
    }

    async def run(agents: _RecordingAgents, **kwargs):
        from ag2.knowledge import MemoryKnowledgeStore

        # The container the context loader returns, carrying the designer's authority policy.
        return await orchestration.run_workflow_orchestration(
            workflow_name=DESIGNER_NAME, chat_id=DESIGNER_CHAT, app_id="factory-host", user_id="user_1",
            agents_factory=agents, knowledge_store=MemoryKnowledgeStore(),
            context_factory=lambda: create_context_container(
                dict(data), chat_id=DESIGNER_CHAT, app_id="factory-host", authority_policy=policy,
            ),
            **kwargs,
        )

    return SimpleNamespace(run=run, pm=pm, events=events, order=order, captured=captured, records=records,
                           store=store, seed=seed, binding=binding, policy=policy)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["raises", "empty_object", "prose"])
async def test_non_selling_build_reaches_appgenerator_whatever_the_model_does(monkeypatch, factory_workflows, reply):
    from factory_app.workflows._shared.export_inputs import export_input_versions
    from factory_app.workflows._shared.subscription_contract_context import (
        inject_subscription_contract_context,
    )
    from mozaiksai.core.workflow.pack.journey_orchestrator import _project_launch_context

    designer = _designer_run(monkeypatch, monetization_enabled=False)
    agents = _RecordingAgents(_designer_agent(reply))
    result = await _bounded(designer.run(agents))

    assert result["run_completed"] is True and result["failed"] is False
    assert result["entry_outcome"] == "not_monetized"
    assert result["agents_created"] == 0 and agents.calls == [] and agents.agent.ask_calls == []
    assert designer.order[:3] == ["persist", "completed", "run_complete"]

    # What the chat document stores, after the real persistence filter.
    variables = designer.pm.persist_context_variables.await_args.kwargs["variables"]
    chat_doc = designer.policy.filter_for_persistence(variables)
    contract = chat_doc["subscription_contract"]
    assert contract["contract_required"] is False
    assert contract["review_status"] == "not_required" and contract["user_confirmed"] is False
    assert contract["code_files"] == [] and contract["app_name"] == "Tool Library"
    assert "agent_message" not in contract
    assert chat_doc["subscription_contract_artifact_version_id"] == "entry-subscription"
    assert chat_doc["subscription_contract_entry_outcome"] == "not_monetized"
    assert chat_doc["subscription_contract_review_status"] == "not_required"
    saved = designer.captured
    assert saved["source_chat_id"] == DESIGNER_CHAT and saved["author_user_id"] == "user_1"
    assert saved["canonical_inputs_version"] == {"design_docs": designer.seed["design_docs_artifact_version_id"]}
    assert saved["summary_payload"] == contract

    for downstream in ("AgentGenerator", "AppGenerator"):
        relayed = _project_launch_context(chat_doc, downstream)
        assert relayed["subscription_contract"] == contract
        assert relayed["subscription_contract_artifact_version_id"] == "entry-subscription"

    seed = designer.seed
    appgen_context = {
        "run_build_binding": designer.binding, "user_id": "user_1", "workflow_sequence": "build",
        "design_docs_artifact_version_id": seed["design_docs_artifact_version_id"],
        "backend_design_document": seed["backend_design_document"],
        "experience_spec_document": seed["experience_spec_document"],
        "design_surface_map": seed["design_surface_map"],
        **_project_launch_context(chat_doc, "AppGenerator"),
    }
    pinned = await export_input_versions(
        appgen_context, workflow="AppGenerator", app_id="app_test", user_id="user_1", artifact_store=designer.store,
    )
    assert pinned["subscription_contract"] == "entry-subscription"
    assert pinned["design_docs"] == seed["design_docs_artifact_version_id"]

    agent = SimpleNamespace(name="AppPlanAgent", context_variables=SimpleNamespace(data=appgen_context),
                            system_message="base")
    agent.update_system_message = lambda message: setattr(agent, "system_message", message)
    inject_subscription_contract_context(agent, [])
    assert "No app-owned SaaS subscription contract is required" in agent.system_message


@pytest.mark.asyncio
@pytest.mark.parametrize("selling", ["operator_switch", "studio_toggle"])
async def test_selling_build_still_fails_on_a_malformed_reply(monkeypatch, factory_workflows, selling):
    """Offline control: a selling build keeps the model turn, and the real runner refuses its '{}' reply."""
    from mozaiksai.core.workflow import orchestration_patterns as orchestration

    designer = _designer_run(
        monkeypatch, monetization_enabled=selling == "operator_switch", concept={"app_name": "Tool Library"},
        builder_options=STUDIO_MONETIZATION_ON if selling == "studio_toggle" else None,
    )
    network = AsyncMock(wraps=orchestration._run_ag2_network_phase)
    monkeypatch.setattr(orchestration, "_run_ag2_network_phase", network)
    agents = _RecordingAgents(_designer_agent("empty_object"))
    result = await _bounded(designer.run(agents))

    assert result["failed"] is True and "entry_outcome" not in result
    assert len(agents.calls) == 1 and len(agents.agent.ask_calls) >= 1
    network.assert_awaited_once()
    designer.pm.mark_chat_failed.assert_awaited_once()
    assert designer.captured == {}
    variables = designer.pm.persist_context_variables.await_args.kwargs["variables"]
    assert variables["subscription_contract_entry_outcome"] is None
    assert "structured output validation failed for ContractDesignerAgent" in result["error"]


def _selected_app_context(monkeypatch, *, saved_contract: str):
    """A design revision of a selected app (as test_subscription_contract_designer does)."""
    from factory_app.workflows._shared import revision_app_source
    from mozaiksai.core import artifacts
    from mozaiksai.core.artifacts.models import BuildRecord
    from tests.factory_export_fixture import draft_inputs, summary_record
    from tests.test_subscription_contract_designer import _no_contract_output

    records, context = draft_inputs(app="app_test", user="user_1")
    original = {"design_docs": "approved-design", "subscription_contract": "approved-subscription"}
    records["approved-app"] = BuildRecord(
        id="approved-app", app_id="app_test", build_family="app_bundle", build_key="app_bundle", version_number=1,
        lineage_root_id="approved-app", lifecycle_status="current", validation_status="passed",
        canonical_inputs_version=original, commit_metadata={
            "author_user_id": "user_1", "metadata": {"target_app_id": "app_test", "build_registry_id": "reg"},
        },
    )
    if saved_contract != "missing":
        record = summary_record(
            "subscription_contract", {"contract_required": saved_contract == "sells", "rationale": "Saved"},
            app="app_test", user="user_1",
        )
        record.id = "approved-subscription"
        if saved_contract == "tampered":
            record.commit_metadata.metadata["summary_payload"] = {"contract_required": False, "rationale": "Edited"}
        records[record.id] = record
    design = records[context["design_docs_artifact_version_id"]]
    design.parent_build_record_id = original["design_docs"]
    design.canonical_inputs_version = {"concept": "approved-concept"}
    context.pop("subscription_contract")
    context.pop("subscription_contract_artifact_version_id")
    context.update(user_id="user_1", chat_id="chat-revision", coding_participation="guided",
                   structured_output=_no_contract_output(),
                   change_intent={"requires_app_contract_revision": True}, workflow_sequence="design_revision",
                   refinement_request_meta={"build_family": "app_bundle", "build_record_id": "approved-app",
                                            "extra": {"canonical_inputs_version": dict(original)}})
    store = SimpleNamespace(get_build_record=AsyncMock(
        side_effect=lambda *, app_id, build_record_id: records.get(build_record_id),
    ))
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    monkeypatch.setattr(revision_app_source, "get_artifact_store", lambda: store)
    return context


# What Studio's "Build with monetization" choice sends (AppTypeSelector.js buildResolveContext).
STUDIO_MONETIZATION_ON = {
    "monetization": {"enabled": True, "mode": "auto", "revenue_model": "auto"},
    "provider_backed_capabilities": [{"intent_id": "monetization", "mode": "auto", "revenue_model": "auto"}],
}

# Context a run carries when the owner turned monetization on or asked for a change.
_KEEPS_THE_AGENT = {
    "studio_toggle": {"builder_options": STUDIO_MONETIZATION_ON},
    "studio_toggle_flag_only": {"builder_options": {"monetization": {"enabled": True}}},
    "studio_capability_only": {"builder_options": {"provider_backed_capabilities": [{"intent_id": "monetization"}]}},
    "free_text_request": {
        "workflow_sequence": "design_revision", "refinement_request": "Add a Pro plan at $9 per month",
        "refinement_request_meta": {"build_family": "app_bundle"}, "change_intent": {},
    },
    "subscription_patch_sequence": {"workflow_sequence": "subscription_patch"},
    "subscription_revision_sequence": {"workflow_sequence": "subscription_revision"},
    "subscription_family_request": {"refinement_request_meta": {"build_family": "subscription_contract"}},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["monetization_on", "subscription_revision", "selected_sells",
                                  "selected_missing", "selected_tampered", *_KEEPS_THE_AGENT])
async def test_entry_outcome_keeps_the_reviewed_path_for_saved_contracts(monkeypatch, case):
    from factory_app.workflows._shared import subscription_revision
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    persist = AsyncMock(return_value=SimpleNamespace(id="never"))
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    if case in _KEEPS_THE_AGENT:
        from tests.test_subscription_contract_designer import (
            _live_designer_context_with,
            _no_contract_output,
        )

        context = _live_designer_context_with(
            _KEEPS_THE_AGENT[case], blueprint=None, monetization_enabled=False, output=_no_contract_output(),
        )
        monkeypatch.setattr(module, "subscription_design_context", AsyncMock(side_effect=AssertionError("decided first")))
    elif case in {"monetization_on", "subscription_revision"}:
        from tests.test_subscription_contract_designer import (
            _live_designer_context,
            _no_contract_output,
        )

        context = _live_designer_context(
            blueprint=None, monetization_enabled=case == "monetization_on", output=_no_contract_output(),
        )
        if case == "subscription_revision":
            monkeypatch.setattr(subscription_revision, "subscription_revision_baseline", lambda ctx: object())
    else:
        context = _selected_app_context(monkeypatch, saved_contract=case.removeprefix("selected_"))
        monkeypatch.setattr(module, "subscription_design_context", AsyncMock(return_value=context))

    assert await module.subscription_entry_outcome(context) is None
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_selected_app_that_sells_nothing_records_its_unsold_revision(monkeypatch):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    context = _selected_app_context(monkeypatch, saved_contract="unsold")
    monkeypatch.setattr(module, "subscription_design_context", AsyncMock(return_value=context))
    persist = AsyncMock(return_value=SimpleNamespace(id="revised-subscription"))
    monkeypatch.setattr(module, "persist_summary_artifact", persist)

    assert await module.subscription_entry_outcome(context) == module.NOT_MONETIZED
    saved = persist.await_args.kwargs
    assert saved["parent_version_id"] == "approved-subscription"
    assert saved["draft_only"] is True and saved["resolve_current_parent"] is False
    assert saved["canonical_inputs_version"] == {
        "concept": "approved-concept", "design_docs": context["design_docs_artifact_version_id"],
    }
    assert context["subscription_contract_artifact_version_id"] == "revised-subscription"


@pytest.mark.asyncio
async def test_entry_record_matches_the_autonomous_no_contract_record(monkeypatch):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from tests.test_subscription_contract_designer import (
        _live_designer_context_with,
        _monetized_blueprint,
        _no_contract_output,
    )

    persist = AsyncMock(return_value=SimpleNamespace(id="av_no_contract"))
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    monkeypatch.setattr(module, "use_ui_tool", AsyncMock(side_effect=AssertionError("No review card for a build that sells nothing")))

    model_context = _live_designer_context_with(
        {"coding_participation": "autonomous"},
        blueprint=_monetized_blueprint(likely=False), monetization_enabled=True, output=_no_contract_output(),
    )
    assert (await module.save_subscription_contract(model_context))["review_status"] == "not_required"
    entry_context = _live_designer_context_with(
        {"coding_participation": "guided"},
        blueprint=_monetized_blueprint(likely=False), monetization_enabled=False, output=_no_contract_output(),
    )
    assert await module.subscription_entry_outcome(entry_context) == module.NOT_MONETIZED

    (model_call, entry_call) = (call.kwargs for call in persist.await_args_list)
    model_payload, entry_payload = model_call.pop("summary_payload"), entry_call.pop("summary_payload")
    assert model_call == entry_call
    differing = {"rationale", "agent_message"}
    assert {k: v for k, v in model_payload.items() if k not in differing} == {
        k: v for k, v in entry_payload.items() if k not in differing
    }
    assert "agent_message" not in entry_payload
    assert entry_context.get("subscription_contract_review_status") == "not_required"
    assert entry_context.get("subscription_contract_review_response") is None
