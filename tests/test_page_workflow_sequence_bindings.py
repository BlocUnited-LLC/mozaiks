"""Named workflow choices close against the registry used by the generated app."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.hook_workflow_integration_contract import (
    inject_workflow_integration_contract,
)
from factory_app.workflows.AppGenerator.tools.validate_wiring import validate_wiring
from mozaiksai.core.workflow.generator_support.page_plan_utils import compile_authored_page_files

REGISTRY_PATH = "workflows/extended_orchestration/extension_registry.json"


def registry():
    return {"version": 3, "pack_name": "Marketing", "workflows": [
        {"id": name, "startup_mode": "UserDriven"} for name in ("Brief", "Publish", "Support")
    ], "workflow_sequences": [
        {"id": "brief_only", "steps": [{"workflows": ["Brief"]}]},
        {"id": "campaign_launch", "steps": [{"workflows": ["Brief"]}, {"workflows": ["Publish"]}]},
        {"id": "support", "steps": [{"workflows": ["Support"]}]},
    ]}


def context(source):
    graph = registry()
    files = {f"workflows/{workflow['id']}/orchestrator.yaml": f"workflow_name: {workflow['id']}\n"
             for workflow in graph["workflows"]}
    result = {"generated_files": files}
    if source == "file":
        files[REGISTRY_PATH] = json.dumps(graph)
    else:
        result.update(
            workflow_registry=graph, workflow_registry_source_artifact_version_id="workflow-build-1",
            workflow_integration_metadata={"source_artifact_version_id": "workflow-build-1", "workflows": [
                {"workflow_name": workflow["id"], "capability_id": workflow["id"].lower(),
                 "startup_mode": "UserDriven", "trigger_events": []} for workflow in graph["workflows"]
            ]},
        )
    return result


def page(journey_id, workflow_id="Brief"):
    action = {"label": "Start", "action_type": "workflow", "workflow_id": workflow_id}
    if journey_id is not None:
        action["journey_id"] = journey_id
    return {"schema_version": "mozaiks.app_page.v1", "name": "marketing", "route": "/marketing",
            "title": "Marketing", "page_type": "analytics_dashboard", "layout": "grid", "sections": [
                {"id": "header", "primitive": "PageHeader", "config": {"title": "Marketing", "actions": [action]}},
            ]}


def compile_page(document, build_context):
    files = compile_authored_page_files(
        {"ui/pages/marketing.yaml": yaml.safe_dump(document)}, payload={}, context=build_context,
    )
    return yaml.safe_load(files["ui/pages/marketing.yaml"])


@pytest.mark.parametrize("source", ["file", "artifact"])
@pytest.mark.parametrize("journey_id", [None, "brief_only", "campaign_launch"])
def test_same_workflow_can_select_default_routing_or_either_existing_sequence(source, journey_id):
    result = compile_page(page(journey_id), context(source))
    action = result["sections"][0]["config"]["actions"][0]
    assert action["workflow_id"] == "Brief"
    assert action.get("journey_id") == journey_id


def test_factory_build_review_action_uses_the_canonical_chat_session_phase():
    source = Path(__file__).resolve().parents[1] / "factory_app/workflows/extended_orchestration/extension_registry.json"
    build_context = {"generated_files": {
        REGISTRY_PATH: source.read_text(encoding="utf-8"),
        "workflows/AppReview/orchestrator.yaml": "workflow_name: AppReview\n",
    }}
    result = compile_page(page("build", "AppReview"), build_context)
    action = result["sections"][0]["config"]["actions"][0]
    assert action["workflow_id"] == "AppReview"
    assert action["journey_id"] == "build"


@pytest.mark.parametrize("source", ["file", "artifact"])
def test_sequence_choices_share_runtime_default_overlay_and_tombstone_rules(source):
    build_context = context(source)
    overlay = {**registry(), "extends": "mozaiks.default_workflow_registry"}
    build_context["generated_files"]["workflows/DesignDocs/orchestrator.yaml"] = "workflow_name: DesignDocs\n"
    if source == "file":
        build_context["generated_files"][REGISTRY_PATH] = json.dumps(overlay)
    else:
        build_context["workflow_registry"] = overlay
    inherited = compile_page(page("design_patch", "DesignDocs"), build_context)
    assert inherited["sections"][0]["config"]["actions"][0]["journey_id"] == "design_patch"
    local = compile_page(page("brief_only"), build_context)
    assert local["sections"][0]["config"]["actions"][0]["journey_id"] == "brief_only"
    overlay["workflow_sequences"].append({"id": "design_patch", "remove": True})
    if source == "file":
        build_context["generated_files"][REGISTRY_PATH] = json.dumps(overlay)
    with pytest.raises(ValueError, match="journey_id 'design_patch' is not a declared workflow sequence"):
        compile_page(page("design_patch", "DesignDocs"), build_context)


@pytest.mark.parametrize("source", ["file", "artifact"])
@pytest.mark.parametrize("journey_id,workflow_id,expected", [
    ("invented", "Brief", "is not a declared workflow sequence"),
    ("brief_only", "Publish", "does not belong to workflow sequence"),
])
def test_authoring_rejects_unknown_sequences_and_workflows_outside_selected_sequence(source, journey_id, workflow_id, expected):
    with pytest.raises(ValueError, match=expected):
        compile_page(page(journey_id, workflow_id), context(source))


@pytest.mark.parametrize("damage", ["missing_pin", "different_pin", "plan_only"])
def test_unpinned_or_planned_registry_cannot_authorize_a_named_sequence(damage):
    build_context = context("artifact")
    if damage == "missing_pin":
        build_context.pop("workflow_registry_source_artifact_version_id")
    elif damage == "different_pin":
        build_context["workflow_registry_source_artifact_version_id"] = "another-workflow-build"
    else:
        build_context.pop("workflow_registry")
        build_context["app_build_plan"] = {"workflow_registry": registry()}
    with pytest.raises(ValueError, match="is not a declared workflow sequence"):
        compile_page(page("brief_only"), build_context)


@pytest.mark.parametrize("source", ["file", "artifact"])
def test_page_actions_cannot_directly_start_backend_only_workflows(source):
    build_context = context(source)
    graph = registry()
    graph["workflows"][-1]["startup_mode"] = "BackendOnly"
    graph["workflow_sequences"].pop()
    if source == "file":
        build_context["generated_files"]["workflows/Support/orchestrator.yaml"] = (
            "workflow_name: Support\nworkflow_startup_mode: BackendOnly\n"
        )
        build_context["generated_files"][REGISTRY_PATH] = json.dumps(graph)
    else:
        build_context["workflow_integration_metadata"]["workflows"][-1]["startup_mode"] = "BackendOnly"
        build_context["workflow_registry"] = graph
    with pytest.raises(ValueError, match="workflow_id 'Support' is not present"):
        compile_page(page(None, "Support"), build_context)


def test_artifact_metadata_cannot_make_an_actual_backend_only_workflow_page_launchable():
    build_context = context("artifact")
    build_context["generated_files"]["workflows/Support/orchestrator.yaml"] = (
        "workflow_name: Support\nworkflow_startup_mode: BackendOnly\n"
    )
    with pytest.raises(ValueError, match="workflow_id 'Support' is not present"):
        compile_page(page(None, "Support"), build_context)


def test_direct_schema_save_accepts_a_valid_named_sequence_and_keeps_backend_only_pages_blocked(tmp_path, monkeypatch):
    from tests.test_appgenerator_save_app_schema import _Context, save_app_schema_module

    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    build_context = _Context(context("artifact"))
    manifest = {"app_name": "Marketing", "version": "1.0.0", "default_route": "/marketing",
                "pages": ["marketing"], "custom_routes": []}
    result = save_app_schema_module.save_app_schema(
        manifest=manifest, pages=[page("brief_only")], context_variables=build_context,
    )
    assert "rejected" not in result, result
    assert build_context.get("app_schema_ready") is True
    saved = build_context.get("app_pages")[0]["sections"][0]["config"]["actions"][0]
    assert saved["workflow_id"] == "Brief" and saved["journey_id"] == "brief_only"
    blocked_context = context("artifact")
    blocked_context["workflow_integration_metadata"]["workflows"][-1]["startup_mode"] = "BackendOnly"
    graph = blocked_context["workflow_registry"]
    graph["workflows"][-1]["startup_mode"] = "BackendOnly"
    graph["workflow_sequences"].pop()
    with pytest.raises(ValueError, match="workflow_id 'Support' is not present"):
        save_app_schema_module.save_app_schema(
            manifest=manifest, pages=[page(None, "Support")], context_variables=_Context(blocked_context),
        )


@pytest.mark.asyncio
async def test_final_wiring_rechecks_sequence_membership_in_saved_page_files():
    build_context = context("file")
    build_context["generated_files"]["ui/pages/marketing.yaml"] = yaml.safe_dump(page("brief_only", "Publish"))
    result = await validate_wiring(context_variables=build_context)
    failures = [item for item in result["failed_tests"] if item["test"] == "wiring_page_workflow"]
    assert len(failures) == 1
    assert "does not belong to workflow sequence" in failures[0]["error"]
    assert result["passed"] is False


def test_integration_prompt_exposes_named_sequence_choices_only_from_matching_bundle():
    build_context = context("artifact")
    agent = SimpleNamespace(name="AppSchemaAgent", context_variables=build_context, _system_message="")
    inject_workflow_integration_contract(agent, [])
    assert "campaign_launch" in agent._system_message
    assert "optional journey_id" in agent._system_message
    assert "outside context_variables" in agent._system_message
    agent.context_variables = copy.deepcopy(build_context)
    agent.context_variables["workflow_registry_source_artifact_version_id"] = "different-build"
    inject_workflow_integration_contract(agent, [])
    assert "campaign_launch" not in agent._system_message
