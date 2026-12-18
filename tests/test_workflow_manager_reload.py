from __future__ import annotations

import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from mozaiksai.core.workflow import workflow_manager as workflow_manager_module
from mozaiksai.core.workflow.workflow_manager import UnifiedWorkflowManager, WorkflowInfo


def test_reload_workflow_skips_module_reload_when_module_was_evicted(monkeypatch, tmp_path) -> None:
    manager = object.__new__(UnifiedWorkflowManager)
    evicted_module = types.ModuleType("workflows.ValueEngine")
    manager._workflows = {
        "valueengine": WorkflowInfo(
            name="ValueEngine",
            config={},
            path=str(tmp_path),
            module=evicted_module,
        )
    }
    manager._ui_registry = {}
    manager._ui_tool_path_cache = {}
    manager._ui_loaded_workflows = set()
    manager._config_cache = {}

    def fail_reload(_module):
        raise AssertionError("importlib.reload should not be called for evicted workflow modules")

    monkeypatch.setattr(workflow_manager_module.importlib, "reload", fail_reload)
    monkeypatch.setattr(manager, "resolve_workflow_path", lambda _workflow_name: tmp_path)
    monkeypatch.setattr(
        manager,
        "_load_single_workflow",
        lambda workflow_name: WorkflowInfo(name=workflow_name, config={"loaded": True}, path=str(tmp_path)),
    )

    result = manager.reload_workflow("ValueEngine")

    assert result["name"] == "ValueEngine"
    assert result["config"] == {"loaded": True}


@pytest.fixture
def factory_manager():
    manager = object.__new__(UnifiedWorkflowManager)
    manager.__init__(str(Path(__file__).resolve().parents[1] / "factory_app/workflows"))
    return manager


def test_value_engine_review_component_survives_repeated_reload(factory_manager):
    manager = factory_manager
    original = manager.get_ui_tool_record("save_value_manifest")
    assert original["component"] == "ConceptBlueprint"
    for _ in range(3):
        result = manager.reload_workflow("ValueEngine")
        assert result["status"] == "loaded"
        assert manager.get_ui_tool_record("save_value_manifest") == original
        assert manager.get_ui_tool_record(original["path"]) == original


async def test_theme_picker_keeps_both_handlers_and_their_ui_events_after_reload(factory_manager, monkeypatch):
    from mozaiksai.core.workflow import ui_tools

    manager = factory_manager
    monkeypatch.setattr(ui_tools, "workflow_manager", manager)
    emit = AsyncMock(return_value="picker-event")
    monkeypatch.setattr(ui_tools, "_emit_tool_call_core", emit)
    monkeypatch.setattr(ui_tools, "_wait_for_tool_call_response_internal", AsyncMock(return_value={"mode": "solid"}))
    handlers = {
        "save_captured_theme": "ThemeConfigAssemblerAgent",
        "review_generated_background": "ThemeBackgroundReviewAgent",
    }
    for after_reload in (False, True):
        if after_reload:
            assert manager.reload_workflow("ThemeCapture")["status"] == "loaded"
        for name, owner in handlers.items():
            record = manager.get_ui_tool_record(name)
            assert record is not None
            assert record["fn"] == name
            assert manager.get_ui_tool_record(f"workflows.ThemeCapture.tools.save_captured_theme:{name}") is record
            assert manager.detect_ui_tool_call(types.SimpleNamespace(tool_name=name)) == (True, record)

            await ui_tools.use_ui_tool(name, {}, chat_id="picker-test", workflow_name="ThemeCapture")
            event = emit.await_args.kwargs
            assert event["tool_id"] == name
            assert event["agent_name"] == owner
            assert event["display"] == "artifact"
            assert event["component_name"] == event["payload"]["component_type"] == "ThemeBackgroundPicker"
            assert event["payload"]["workflow_primitive"] == "form_card"
            assert event["payload"]["ui_realization"] == "workflow_wrapper"
        assert manager.get_ui_tool_record("ThemeBackgroundPicker") is manager.get_ui_tool_record("save_captured_theme")


def test_invalid_reload_does_not_retain_ui_metadata(factory_manager, monkeypatch):
    manager = factory_manager
    original = manager.get_ui_tool_record("save_value_manifest")

    def invalid_config(_path):
        raise ValueError("Invalid replacement workflow")

    monkeypatch.setattr(manager, "_load_modular_workflow_config", invalid_config)
    result = manager.reload_workflow("ValueEngine")
    assert "Invalid replacement workflow" in result["error"]
    assert manager.get_ui_tool_record("save_value_manifest") is None
    assert manager.get_ui_tool_record(original["path"]) is None
