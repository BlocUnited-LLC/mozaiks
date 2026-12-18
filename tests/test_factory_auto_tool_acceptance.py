"""Real OSS Factory auto-tool acceptance through the runtime event path.

ThemeCapture is a checked-in Factory workflow whose auto tool reads
``context_variables.get("structured_output")``. This suite proves the
documented chain against the real workflow assets and the real runtime:

    valid agent output
    -> exact validation (emit_validated_agent_output)
    -> runtime.agent_output_validated (real UnifiedEventDispatcher)
    -> AutoToolEventHandler (real bindings from tools.yaml)
    -> save_captured_theme sees structured_output
    -> tool succeeds (UI card emitted, artifact persisted, context written)

and the permanent extra-field regression: a valid payload plus one
undeclared nested property must REJECT BEFORE NORMALIZATION — no
agent_output_validated event, no auto-tool execution, no persistence, no UI
emission, and no stripped "clean" payload accepted later.
"""

from __future__ import annotations

import hashlib
import json
import sys
import types
from datetime import UTC, datetime, timedelta
from enum import Enum
from io import BytesIO
from pathlib import Path
from typing import Any, Union, get_args, get_origin
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from pydantic import BaseModel

from mozaiksai.core.events import auto_tool_handler as _auto_tool_mod
from mozaiksai.core.workflow.outputs import structured as _so
from mozaiksai.core.workflow.outputs.runtime_events import emit_validated_agent_output
from mozaiksai.core.workflow.reserved_context_keys import STRUCTURED_OUTPUT_CONTEXT_KEY
from mozaiksai.core.workflow.workflow_manager import workflow_manager

FACTORY_WORKFLOWS = Path(__file__).resolve().parents[1] / "factory_app" / "workflows"
WORKFLOW = "ThemeCapture"
AGENT = "ThemeConfigAssemblerAgent"

_UNION_ORIGINS = (Union, types.UnionType)


def _value_for(annotation: Any) -> Any:
    origin = get_origin(annotation)
    if origin in _UNION_ORIGINS:
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(args) < len(get_args(annotation)):
            return None
        return _value_for(args[0])
    if origin is list:
        return []
    if origin is dict:
        return {}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _payload_for(annotation)
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return next(iter(annotation)).value
    if annotation is str:
        return "probe"
    if annotation is int:
        return 1
    if annotation is float:
        return 1.0
    if annotation is bool:
        return False
    return "probe"


def _payload_for(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        name: _value_for(field.annotation)
        for name, field in model_cls.model_fields.items()
    }


class _PatternContext:
    def __init__(self) -> None:
        from tests.factory_context import factory_context

        self.data: dict[str, Any] = factory_context({"app_id": "app-theme-1"})
        self.data.update(theme_save_outcome="blocked", theme_save_attempts=0)

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def snapshot(self):
        return dict(self.data)

    def to_dict(self):
        return self.snapshot()


class _Logger:
    def warning(self, *args, **kwargs):
        return None

    def debug(self, *args, **kwargs):
        return None


@pytest.fixture
def factory_manager():
    namespaces = ("workflows", "factory_app.workflows")
    saved_modules = {
        name: module for name, module in sys.modules.items()
        if any(name == prefix or name.startswith(prefix + ".") for prefix in namespaces)
    }
    saved_manager_state = dict(workflow_manager.__dict__)
    saved_structured = (
        dict(_so._workflow_models),
        dict(_so._workflow_registries),
        dict(_so._workflow_structured_agents),
        dict(_so._provider_response_model_cache),
    )
    try:
        workflow_manager.workflows_base_path = FACTORY_WORKFLOWS
        workflow_manager._workflows = {}
        workflow_manager._workflow_paths = {}
        workflow_manager._config_cache = {}
        _so.invalidate_all_workflow_structured_outputs()
        info = workflow_manager.reload_workflow(WORKFLOW)
        assert not info.get("error"), info
        yield workflow_manager
    finally:
        workflow_manager.__dict__.clear()
        workflow_manager.__dict__.update(saved_manager_state)
        _so.invalidate_all_workflow_structured_outputs()
        _so._workflow_models.update(saved_structured[0])
        _so._workflow_registries.update(saved_structured[1])
        _so._workflow_structured_agents.update(saved_structured[2])
        _so._provider_response_model_cache.update(saved_structured[3])
        # Reloading a workflow refreshes its tool modules. Restore the module
        # and package identities that later tests captured at collection, so
        # their fixtures patch and catch the same objects the code uses.
        for name in list(sys.modules):
            if any(name == prefix or name.startswith(prefix + ".") for prefix in namespaces):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        for name, module in saved_modules.items():
            parent, _, child = name.rpartition(".")
            if parent in sys.modules:
                setattr(sys.modules[parent], child, module)


@pytest.fixture
def side_effect_probes(monkeypatch):
    """Fake the tool's persistence/UI seams before its module is loaded."""
    probes: dict[str, list] = {"summary_artifacts": [], "ui_surfaces": [], "theme_saves": [], "context_persists": [], "public_messages": []}

    async def fake_persist_summary_artifact(**kwargs):
        from bson import BSON
        BSON.encode(kwargs)
        probes["summary_artifacts"].append(kwargs)

    async def fake_emit_ui_surface(component, payload, **kwargs):
        probes["ui_surfaces"].append({"component": component, "payload": payload, **kwargs})

    class _FakeStore:
        async def save_theme_capture(self, **kwargs):
            from bson import BSON
            BSON.encode(kwargs)
            probes["theme_saves"].append(kwargs)

    class _FakePersistenceManager:
        async def append_run_assistant_message(self, **kwargs):
            probes["public_messages"].append(dict(kwargs))

        async def persist_context_variables(self, **kwargs):
            probes["context_persists"].append(dict(kwargs.get("variables") or {}))

    async def _no_transport():
        return None

    monkeypatch.setattr(
        "mozaiksai.core.artifacts.persist_summary_artifact", fake_persist_summary_artifact
    )
    monkeypatch.setattr(
        "mozaiksai.core.workflow.ui_tools.emit_ui_surface", fake_emit_ui_surface
    )
    monkeypatch.setattr(
        "mozaiksai.core.data.persistence.artifact_store.BuilderArtifactStore", _FakeStore
    )
    monkeypatch.setattr(_auto_tool_mod, "AG2PersistenceManager", _FakePersistenceManager)
    monkeypatch.setattr(_auto_tool_mod, "_get_simple_transport", _no_transport)
    return probes


def _valid_theme_payload() -> dict[str, Any]:
    _, registry = _so.load_workflow_structured_outputs(WORKFLOW)
    model_cls = registry[AGENT]
    payload = _payload_for(model_cls)
    validated = model_cls.model_validate(payload)
    assert validated is not None
    return payload


async def _drive_runtime(
    payload: Any, pattern: Any, turn: int = 1, *, workflow: str = WORKFLOW, agent: str = AGENT,
    chat_id: str = "chat-theme-1",
) -> Any:
    _, registry = _so.load_workflow_structured_outputs(workflow)
    return await emit_validated_agent_output(
        current_agent_name=agent,
        last_reply=payload,
        workflow_name=workflow,
        chat_id=chat_id,
        app_id="app-theme-1",
        user_id="user-1",
        turn_sequence=turn,
        context_vars_dict={"app_id": "app-theme-1"},
        context_bridge=pattern,
        structured_registry=registry,
        auto_tool_agents={agent},
        wf_logger=_Logger(),
    )


async def test_theme_capture_only_generates_after_choice_and_saves_after_image_review(
    factory_manager, side_effect_probes, monkeypatch, tmp_path,
):
    from mozaiksai.core.artifacts.content_store import LocalArtifactContentStore
    from mozaiksai.core.media.types import MediaSource
    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
    from mozaiksai.core.workflow.context.authority import build_context_authority_policy

    chat_id = "chat-theme-background-flow"
    buffer = BytesIO()
    Image.new("RGB", (12, 8), "#234567").save(buffer, "PNG")
    image = buffer.getvalue()
    content_store = LocalArtifactContentStore(tmp_path)
    monkeypatch.setattr("mozaiksai.core.artifacts.get_artifact_content_store", lambda: content_store)

    class ThemeStore:
        async def save_theme_capture(self, **kwargs):
            side_effect_probes["theme_saves"].append(kwargs)

        async def pin_theme_capture_asset(self, **kwargs):
            side_effect_probes["pinned_theme"] = kwargs

    persist = AsyncMock(return_value=types.SimpleNamespace(id="exact-theme-capture"))
    monkeypatch.setattr("mozaiksai.core.artifacts.persist_summary_artifact", persist)
    monkeypatch.setattr("mozaiksai.core.data.persistence.artifact_store.BuilderArtifactStore", ThemeStore)
    picker = AsyncMock(side_effect=[
        {"mode": "generate", "prompt": "Muted mountains"},
        {"mode": "generated"},
    ])
    monkeypatch.setattr("mozaiksai.core.workflow.ui_tools.use_ui_tool", picker)
    monkeypatch.setattr("mozaiksai.core.workflow.llm_config.workflow_model_catalog", AsyncMock(return_value=(
        "openai:fixture", {"openai:fixture": {"api_type": "openai", "model": "fixture"}},
    )))
    generated = types.SimpleNamespace(
        asset_id="selected-image", app_id="app-theme-1", source_chat_id=chat_id,
        source_workflow=WORKFLOW, source=MediaSource.GENERATED,
        generation_params={"agent_name": "ThemeBackgroundImageAgent"},
        created_at=datetime.now(UTC) + timedelta(seconds=30), media_type="image/png",
        size_bytes=len(image), sha256=hashlib.sha256(image).hexdigest(),
    )
    media = AsyncMock(return_value=[
        types.SimpleNamespace(
            asset_id="unrelated", source_workflow=WORKFLOW, generation_params={"agent_name": "OtherAgent"},
            created_at=datetime.now(UTC) + timedelta(seconds=1), media_type="image/png",
        ),
        generated,
    ])
    get_asset = AsyncMock(return_value=generated)
    monkeypatch.setattr("mozaiksai.core.media.store.get_media_asset_store", lambda: types.SimpleNamespace(
        list_generated_assets_for_chat=media,
        get_asset=get_asset,
        get_asset_content=AsyncMock(return_value=image),
    ))
    assert not factory_manager.reload_workflow(WORKFLOW).get("error")
    config = factory_manager.get_config(WORKFLOW)
    policy = build_context_authority_policy(
        workflow_name=WORKFLOW,
        definitions=config["context_variables"]["definitions"],
        transition_rules=config["transition_graph"]["transition_rules"],
    )
    pattern = ContextVariablesBridge({
        **_PatternContext().data,
        "app_id": "app-theme-1", "chat_id": chat_id, "user_id": "user-1", "workflow_name": WORKFLOW,
        "interview_attempts": 0, "interview_outcome": "blocked",
        "theme_background_review_outcome": "blocked", "theme_background_review_attempts": 0,
    }, authority_policy=policy)
    pattern._bind_run((WORKFLOW, "app-theme-1", chat_id), policy)
    await _drive_runtime(
        {"agent_message": "Let’s choose a chat backdrop.", "outcome": "ready", "choose_chat_background": True},
        pattern, agent="ThemeInterviewAgent", chat_id=chat_id,
    )
    assert pattern.get("theme_background_picker_ready") is True

    await _drive_runtime(_valid_theme_payload(), pattern, turn=2, chat_id=chat_id)
    assert pattern.get("theme_save_outcome") == "generate"
    assert "Muted mountains" in pattern.get("theme_background_prompt")
    picker.assert_awaited_once()
    persist.assert_not_awaited()
    media.assert_not_awaited()

    await _drive_runtime(
        {"agent_message": "Review this image."}, pattern, turn=3, agent="ThemeBackgroundReviewAgent", chat_id=chat_id,
    )
    assert picker.call_args.args[1]["generated_image"]["url"] == "/api/media/assets/app-theme-1/selected-image/content"
    get_asset.assert_awaited_once_with(app_id="app-theme-1", asset_id="selected-image")
    assert pattern.get("theme_background_review_outcome") == "saved"
    approved = persist.call_args.kwargs["summary_payload"]["background_asset"]
    assert pattern.get("captured_theme_config")["assets"]["chatbackgroundImage"] == approved["filename"]
    assert side_effect_probes["pinned_theme"]["artifact_version_id"] == "exact-theme-capture"
    assert len(await content_store.get_verified_blob(approved["sha256"])) == approved["size_bytes"]


async def test_workflow_bundle_download_asks_for_confirmation_from_typed_agent_output(
    factory_manager, side_effect_probes, monkeypatch, tmp_path
):
    from unittest.mock import AsyncMock

    from tests.test_agentgenerator_generate_and_download_collection import (
        _make_bundle_results,
        _minimal_workflow_files,
        _registry_context,
    )

    download = AsyncMock(return_value={"status": "cancelled"})
    monkeypatch.setattr("mozaiksai.core.workflow.ui_tools.use_ui_tool", download)
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    assert not factory_manager.reload_workflow("AgentGenerator").get("error")
    pattern = _PatternContext()
    bundle = _make_bundle_results([{
        "workflow_name": "ReviewWorkflow", "files": _minimal_workflow_files("ReviewWorkflow"),
    }])
    pattern.data.update(
        chat_id="workflow-export", user_id="user-1", workflow_name="AgentGenerator",
        workflow_bundle_results=bundle, pack_name="ReviewWorkflow", is_multi_workflow=False,
        workflow_bundle_export_attempts=0, workflow_bundle_export_outcome="blocked",
        **_registry_context(bundle, "ReviewWorkflow"),
    )
    payload = {"agent_message": "Review your workflow bundle."}
    await _drive_runtime(payload, pattern, workflow="AgentGenerator", agent="DownloadAgent", chat_id="workflow-export")

    download.assert_awaited_once()
    card = download.await_args.kwargs["payload"]
    assert card["stage"] == "confirm"
    assert card["files"] == []
    assert card["agent_message"] == payload["agent_message"]
    assert pattern.get("workflow_bundle_export_outcome") == "cancelled"
    assert not list(tmp_path.rglob("*.zip"))


async def test_theme_capture_auto_tool_succeeds_through_real_runtime_path(
    factory_manager, side_effect_probes
):
    payload = _valid_theme_payload()
    pattern = _PatternContext()

    result = await _drive_runtime(payload, pattern)
    assert result == payload

    # The real save_captured_theme executed through the real dispatcher and
    # handler: it saw structured_output, emitted the preview card, persisted
    # the artifact set, and wrote its declared context keys.
    assert len(side_effect_probes["ui_surfaces"]) == 1
    assert side_effect_probes["ui_surfaces"][0]["component"] == "ThemePreviewCard"
    assert side_effect_probes["public_messages"] == []
    assert len(side_effect_probes["summary_artifacts"]) == 1
    assert side_effect_probes["summary_artifacts"][0]["artifact_kind"] == "theme_capture"
    assert pattern.data.get("theme_capture_persisted") is True
    expected_theme_config = {k: v for k, v in payload.items() if k != "agent_message"}
    assert pattern.data.get("captured_theme_config") == expected_theme_config

    # The projection never became pattern/workflow state or persisted state.
    assert STRUCTURED_OUTPUT_CONTEXT_KEY not in pattern.data
    assert side_effect_probes["context_persists"], "context persistence did not run"
    for snapshot in side_effect_probes["context_persists"]:
        assert STRUCTURED_OUTPUT_CONTEXT_KEY not in snapshot


@pytest.mark.parametrize(("workflow", "interview_agent", "ready_agent"), [
    ("ValueEngine", "ValueInterviewAgent", "ResearchAgent"),
    ("ThemeCapture", "ThemeInterviewAgent", "ThemeAnalysisAgent"),
    ("AppGenerator", "InterviewAgent", "AppPlanAgent"),
])
@pytest.mark.parametrize(("case", "message", "outcome", "next_agent"), [
    ("missing-evidence", "What is your primary brand color?", "needs_input", "user"),
    ("decision", "Your navy and coral direction is clear. Would you prefer rounded corners?", "needs_input", "user"),
    ("confirmed", "I will preserve the agreed navy and coral palette, dark appearance, DM Sans and compact spacing.", "ready", None),
])
async def test_typed_interview_readiness_reaches_chat_and_routes_through_auto_tool_binding(
    factory_manager, side_effect_probes, monkeypatch, case, message, outcome, next_agent,
    workflow, interview_agent, ready_agent,
):
    events = []

    class Transport:
        async def send_event_to_ui(self, event, chat_id):
            events.append(event)

    async def get_transport():
        return Transport()

    monkeypatch.setattr(_auto_tool_mod, "_get_simple_transport", get_transport)
    assert not factory_manager.reload_workflow(workflow).get("error")
    _, registry = _so.load_workflow_structured_outputs(workflow)
    pattern = _PatternContext()
    pattern.data.update(interview_outcome="blocked", interview_attempts=0)
    if workflow == "ValueEngine":
        pattern.data["interview_input_received"] = True
    # Sufficient brand evidence must not override a pending typed decision.
    pattern.data["value_manifest"] = {"brand_intent": {
        "style_summary": "Navy and coral, DM Sans, compact spacing", "appearance_hint": "dark",
    }}
    payload = {"agent_message": message, "outcome": outcome}
    await emit_validated_agent_output(
        current_agent_name=interview_agent, last_reply=payload,
        workflow_name=workflow, chat_id=f"{workflow}-interview-{case}", app_id="app-theme-1",
        user_id="user-1", turn_sequence=1, context_vars_dict={"app_id": "app-theme-1"},
        context_bridge=pattern, structured_registry=registry,
        auto_tool_agents={interview_agent}, wf_logger=_Logger(),
    )
    calls = [event for event in events if event["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["payload"]["agent_message"] == payload["agent_message"]
    assert len(side_effect_probes["public_messages"]) == 1
    assert side_effect_probes["public_messages"][0]["content"] == message
    assert side_effect_probes["public_messages"][0]["metadata"]["tool_call_id"] == calls[0]["tool_call_id"]
    assert "tool_args" not in side_effect_probes["public_messages"][0]["metadata"]
    assert calls[0]["awaiting_response"] is False
    assert pattern.data["interview_outcome"] == outcome
    assert pattern.data["interview_attempts"] == 1
    assert STRUCTURED_OUTPUT_CONTEXT_KEY not in pattern.data
    assert side_effect_probes["context_persists"]
    for snapshot in side_effect_probes["context_persists"]:
        assert STRUCTURED_OUTPUT_CONTEXT_KEY not in snapshot
    from mozaiksai.core.workflow.execution.network_graph import (
        compile_transition_rules_to_graph,
        resolve_next_agent,
    )

    config = workflow_manager.get_config(workflow)
    rules = config["transition_graph"]["transition_rules"]
    names = list(config["agents"]["agents"])
    graph = compile_transition_rules_to_graph(
        rules, initial_agent_name=interview_agent, agent_id_by_name={name: name for name in names},
    )
    assert resolve_next_agent(
        graph, current_agent_name=interview_agent, context_variables=pattern.data,
        agent_name_by_id={name: name for name in names}, participant_order=[*names, "user"],
    ) == (next_agent or ready_agent)


@pytest.mark.parametrize(("outcome", "message", "expected_next"), [
    ("needs_input", "Should the assistant summarize uploaded documents?", "user"),
    ("ready", "Your app does not need AI workflows.", "PatternAgent"),
])
async def test_agentgenerator_interview_message_reaches_chat_through_auto_tool_binding(
    factory_manager, side_effect_probes, monkeypatch, outcome, message, expected_next,
):
    events = []

    class Transport:
        async def send_event_to_ui(self, event, chat_id):
            events.append(event)

    async def get_transport():
        return Transport()

    monkeypatch.setattr(_auto_tool_mod, "_get_simple_transport", get_transport)
    workflow, agent = "AgentGenerator", "InterviewAgent"
    info = factory_manager.reload_workflow(workflow)
    assert not info.get("error"), info
    _, registry = _so.load_workflow_structured_outputs(workflow)
    pattern = _PatternContext()
    pattern.data.update(interview_outcome="blocked", interview_attempts=0)
    payload = {"agent_message": message, "outcome": outcome}
    await emit_validated_agent_output(
        current_agent_name=agent, last_reply=payload,
        workflow_name=workflow, chat_id=f"{workflow}-{outcome}-interview", app_id="app-theme-1",
        user_id="user-1", turn_sequence=1, context_vars_dict={"app_id": "app-theme-1"},
        context_bridge=pattern, structured_registry=registry,
        auto_tool_agents={agent}, wf_logger=_Logger(),
    )
    calls = [event for event in events if event["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["payload"]["agent_message"] == message
    assert len(side_effect_probes["public_messages"]) == 1
    assert side_effect_probes["public_messages"][0]["content"] == message
    assert calls[0]["awaiting_response"] is False
    assert pattern.data["interview_outcome"] == outcome
    results = [event for event in events if event["kind"] == "tool_response"]
    assert len(results) == 1
    assert results[0]["success"] is True
    assert STRUCTURED_OUTPUT_CONTEXT_KEY not in pattern.data
    assert side_effect_probes["context_persists"]
    for snapshot in side_effect_probes["context_persists"]:
        assert STRUCTURED_OUTPUT_CONTEXT_KEY not in snapshot

    from mozaiksai.core.workflow.execution.network_graph import (
        compile_transition_rules_to_graph,
        resolve_next_agent,
    )

    config = workflow_manager.get_config(workflow)
    rules = config["transition_graph"]["transition_rules"]
    names = list(config["agents"]["agents"])
    graph = compile_transition_rules_to_graph(
        rules, initial_agent_name=agent, agent_id_by_name={name: name for name in names},
    )
    assert resolve_next_agent(
        graph, current_agent_name=agent, context_variables=pattern.data,
        agent_name_by_id={name: name for name in names}, participant_order=[*names, "user"],
    ) == expected_next


@pytest.mark.parametrize(("workflow", "agent"), [
    ("ValueEngine", "ValueInterviewAgent"),
    ("ThemeCapture", "ThemeInterviewAgent"),
    ("AppGenerator", "InterviewAgent"),
])
@pytest.mark.parametrize("payload", [
    {"agent_message": "NEXT"},
    {"outcome": "ready"},
    {"agent_message": "Proceed", "outcome": "unknown"},
    {"agent_message": "Proceed", "outcome": "ready", "target_agent": "AppPlanAgent"},
    {"agent_message": {"unsafe": "object"}, "outcome": "ready"},
])
async def test_invalid_interview_output_cannot_emit_or_change_readiness(
    factory_manager, side_effect_probes, monkeypatch, workflow, agent, payload,
):
    assert not factory_manager.reload_workflow(workflow).get("error")
    _, registry = _so.load_workflow_structured_outputs(workflow)
    emitted = []

    class RecordingDispatcher:
        async def emit(self, event_type, event_payload):
            emitted.append((event_type, event_payload))

    monkeypatch.setattr(
        "mozaiksai.core.events.unified_event_dispatcher.get_event_dispatcher",
        lambda: RecordingDispatcher(),
    )
    pattern = _PatternContext()
    pattern.data.update(interview_outcome="blocked", interview_attempts=0)
    before = pattern.snapshot()
    result = await emit_validated_agent_output(
        current_agent_name=agent, last_reply=payload,
        workflow_name=workflow, chat_id=f"{workflow}-invalid-interview", app_id="app-theme-1",
        user_id="user-1", turn_sequence=1, context_vars_dict={"app_id": "app-theme-1"},
        context_bridge=pattern, structured_registry=registry,
        auto_tool_agents={agent}, wf_logger=_Logger(),
    )
    assert result is None
    assert emitted == []
    assert pattern.data == before
    assert all(not values for values in side_effect_probes.values())


@pytest.mark.parametrize(
    "inject",
    [
        pytest.param(lambda p: p.__setitem__("undeclared_top", "x"), id="top-level-extra"),
        pytest.param(
            lambda p: p["identity"].__setitem__("undeclared_nested", True),
            id="nested-extra",
        ),
    ],
)
async def test_extra_field_attack_rejects_before_normalization(
    factory_manager, side_effect_probes, monkeypatch, inject
):
    emitted: list = []

    class _RecordingDispatcher:
        async def emit(self, event_type, event_payload):
            emitted.append((event_type, event_payload))

    monkeypatch.setattr(
        "mozaiksai.core.events.unified_event_dispatcher.get_event_dispatcher",
        lambda: _RecordingDispatcher(),
    )

    payload = _valid_theme_payload()
    inject(payload)
    pattern = _PatternContext()

    result = await _drive_runtime(payload, pattern)

    # Rejected before any normalization: no success event, no auto tool, no
    # persistence, no UI emission, and no stripped "clean" payload accepted.
    assert result is None
    assert emitted == []
    assert side_effect_probes["ui_surfaces"] == []
    assert side_effect_probes["summary_artifacts"] == []
    assert side_effect_probes["theme_saves"] == []
    assert side_effect_probes["context_persists"] == []
    assert side_effect_probes["public_messages"] == []
    assert pattern.data == _PatternContext().data


async def test_theme_save_failure_sets_blocked_outcome_in_runtime(factory_manager, side_effect_probes, monkeypatch):
    class FailingStore:
        async def save_theme_capture(self, **_kwargs):
            raise RuntimeError("theme store unavailable")

    monkeypatch.setattr("mozaiksai.core.data.persistence.artifact_store.BuilderArtifactStore", FailingStore)
    pattern = _PatternContext()
    await _drive_runtime(_valid_theme_payload(), pattern, turn=2)
    assert pattern.data["theme_save_outcome"] == "blocked"
    assert pattern.data["theme_save_attempts"] == 1
    assert not pattern.data.get("theme_capture_persisted")
    assert side_effect_probes["ui_surfaces"] == []
    assert side_effect_probes["summary_artifacts"] == []


@pytest.fixture
def assembly_runtime(factory_manager, side_effect_probes, monkeypatch):
    from mozaiksai.core.events import unified_event_dispatcher

    assert not factory_manager.reload_workflow("AppGenerator").get("error")
    dispatcher = unified_event_dispatcher.UnifiedEventDispatcher()
    monkeypatch.setattr(unified_event_dispatcher, "get_event_dispatcher", lambda: dispatcher)
    return dispatcher


def _assembly_reply():
    return {"code_files": [], "deleted_files": [], "agent_message": "Assembling the generated app."}


def test_assembly_prompt_example_is_a_short_request_not_generated_files():
    import yaml

    agents = yaml.safe_load((FACTORY_WORKFLOWS / "AppGenerator" / "agents.yaml").read_text(encoding="utf-8"))
    assembly = next(agent for agent in agents["agents"] if agent["name"] == "AssemblyAgent")
    sections = {section["id"]: section["content"] for section in assembly["prompt_sections"]}
    example = sections["output_format"].split("```json", 1)[1].split("```", 1)[0]
    assert json.loads(example) == _assembly_reply()
    assert "tool reads the existing task outputs, overlays, and deletions" in sections["instructions"]


async def _dispatch_assembly(payload, context, turn=1):
    return await _drive_runtime(payload, context, turn, workflow="AppGenerator", agent="AssemblyAgent")


async def test_short_assembly_reply_preserves_tasks_repair_overlay_and_deletion(assembly_runtime, monkeypatch):
    from unittest.mock import AsyncMock

    from factory_app.workflows.AppGenerator.tools import app_validation
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map
    from mozaiksai.core.workflow.agents.factory import _workflow_tool_invocation
    from mozaiksai.core.workflow.context.frozen import detach
    from tests.test_appgenerator_assembly_failures import _context

    context = _context(
        generated_files={"README.md": "old", "unchanged.txt": "kept", "obsolete.txt": "remove"},
        code_files=[{"filename": "README.md", "content": "admitted repair"}],
        deleted_files=["obsolete.txt"],
    )
    for turn in (1, 2):
        result = await _dispatch_assembly(_assembly_reply(), context, turn)
        assert result == _assembly_reply()
        assert context.get("app_assembly_status") == "passed"
        files = context.get("generated_files")
        assert files["README.md"] == "admitted repair"
        assert files["unchanged.txt"] == "kept"
        assert "obsolete.txt" not in files
        assert detach(context.get("code_files")) == [{"filename": "README.md", "content": "admitted repair"}]
        assert detach(context.get("deleted_files")) == ["obsolete.txt"]
        assert admitted_app_file_map(context) == files
        # Assembly is not app validation or acceptance.
        assert context.get("app_validation_status") == "pending"
        assert context.get("app_bundle_acceptance_status") == "pending"
        assert not context.get("integration_tests_passed")
        assert STRUCTURED_OUTPUT_CONTEXT_KEY not in context.snapshot()

    # Do not start contained workers in this test or fabricate their success.
    # The real acceptance gate must still reject this intentionally incomplete app.
    skipped = {"status": "skipped", "passed": None, "skipped_reason": "offline test", "checks": []}
    monkeypatch.setattr(app_validation, "_app_runtime_load_result", AsyncMock(return_value=skipped))
    monkeypatch.setattr(app_validation, "_app_runtime_smoke_result", AsyncMock(return_value=skipped))
    with _workflow_tool_invocation(context):
        acceptance = await app_validation.run_app_bundle_acceptance_gate(context_variables=context)
    assert acceptance["passed"] is False
    assert not acceptance["bundle_scan"]["passed"]
    assert any("app.json" in item for item in acceptance["bundle_scan"]["errors"])


async def test_short_assembly_reply_uses_persisted_schema_files(assembly_runtime, tmp_path):
    from tests.test_appgenerator_assembly_failures import _context

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "example.json").write_text('{"schema_source": true}', encoding="utf-8")
    context = _context(
        generated_files={}, app_task_batch_results={}, app_task_batch_items=[],
        app_schema_ready=True, app_ui_quality_status="passed", generated_app_dir=str(tmp_path),
    )
    assert await _dispatch_assembly(_assembly_reply(), context) == _assembly_reply()
    assert context.get("app_assembly_status") == "passed"
    assert context.get("generated_files")["config/example.json"] == '{"schema_source": true}'
    assert context.get("app_validation_status") == "pending"


@pytest.mark.parametrize("reason", ["missing_source", "ui_quality", "missing_binding"])
async def test_short_assembly_reply_cannot_bypass_assembly_failure(assembly_runtime, reason):
    from factory_app.workflows.AppGenerator.tools.app_validation import (
        validate_app_bundle_from_request,
    )
    from mozaiksai.core.workflow.agents.factory import _workflow_tool_invocation
    from tests.test_appgenerator_assembly_failures import _context

    kwargs = {"generated_files": {}, "app_task_batch_results": {}, "app_task_batch_items": []}
    if reason == "ui_quality":
        kwargs.update(app_schema_ready=True, app_ui_quality_status="blocked")
    elif reason == "missing_binding":
        kwargs["run_build_binding"] = None
    context = _context(**kwargs)
    assert await _dispatch_assembly(_assembly_reply(), context) == _assembly_reply()
    assert context.get("app_assembly_status") == "failed"
    with _workflow_tool_invocation(context):
        validation = await validate_app_bundle_from_request({}, context_variables=context)
    assert validation["passed"] is False
    assert validation["validation_evidence"] == {"completed": [], "failed": ["assembly"]}
    assert context.get("app_bundle_acceptance_status") == "failed"


async def test_invalid_assembly_json_never_invokes_auto_tool(assembly_runtime):
    from tests.test_appgenerator_assembly_failures import _context

    context = _context()
    before = context.snapshot()
    assert await _dispatch_assembly('{"code_files": [', context) is None
    assert context.snapshot() == before


@pytest.mark.parametrize(("image_id", "blocked"), [(None, True), ("sha256:" + "c" * 64, False)])
async def test_docker_build_without_a_test_image_stops_after_plan_review_in_the_same_turn(
    factory_manager, side_effect_probes, monkeypatch, image_id, blocked,
):
    from mozaiksai.core.workflow.execution.network_graph import (
        compile_transition_rules_to_graph,
        resolve_next_agent,
    )
    from tests.test_continuous_deterministic_materialization import _plan_payload

    monkeypatch.setenv("MOZAIKS_APP_VALIDATION_STRATEGY", "docker")
    if image_id is None:
        monkeypatch.delenv("MOZAIKS_APP_RUNTIME_IMAGE_ID", raising=False)
    else:
        monkeypatch.setenv("MOZAIKS_APP_RUNTIME_IMAGE_ID", image_id)
    events = []

    class Transport:
        async def send_event_to_ui(self, event, chat_id):
            events.append(event)

    async def get_transport():
        return Transport()

    monkeypatch.setattr(_auto_tool_mod, "_get_simple_transport", get_transport)
    workflow, agent = "AppGenerator", "AppPlanAgent"
    assert not factory_manager.reload_workflow(workflow).get("error")
    _, registry = _so.load_workflow_structured_outputs(workflow)
    pattern = _PatternContext()
    pattern.data.update(app_plan_attempts=0, app_plan_outcome="blocked")

    await emit_validated_agent_output(
        current_agent_name=agent, last_reply=_plan_payload(),
        workflow_name=workflow, chat_id=f"plan-setup-gate-{blocked}", app_id="app-theme-1",
        user_id="user-1", turn_sequence=1, context_vars_dict={"app_id": "app-theme-1"},
        context_bridge=pattern, structured_registry=registry,
        auto_tool_agents={agent}, wf_logger=_Logger(),
    )

    calls = [event for event in events if event["kind"] == "tool_call"]
    message = str(pattern.data.get("app_build_failure_message") or "")
    config = workflow_manager.get_config(workflow)
    names = list(config["agents"]["agents"])
    graph = compile_transition_rules_to_graph(
        config["transition_graph"]["transition_rules"], initial_agent_name=agent,
        agent_id_by_name={name: name for name in names},
    )
    next_agent = resolve_next_agent(
        graph, current_agent_name=agent, context_variables=pattern.data,
        agent_name_by_id={name: name for name in names}, participant_order=[*names, "user"],
    )
    assert [call["tool_name"] for call in calls] == ["review_app_build_plan", "require_app_validation_setup"]
    if blocked:
        assert pattern.data["app_plan_outcome"] == "blocked"
        assert "MOZAIKS_APP_RUNTIME_IMAGE_ID" in message
        assert not pattern.data.get("app_task_batch_items")
        assert next_agent == "terminate"
    else:
        assert "MOZAIKS_APP_RUNTIME_IMAGE_ID" not in message
