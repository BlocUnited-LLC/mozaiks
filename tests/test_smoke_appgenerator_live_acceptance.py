from __future__ import annotations

import asyncio
import os
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools import app_runtime_smoke, app_validation
from factory_app.workflows.AppGenerator.tools.app_validation import run_app_bundle_acceptance_gate
from factory_app.workflows.AppGenerator.tools.export_app_code import resolve_export_gate
from scripts.smoke_appgenerator_live_acceptance import (
    DEFAULT_TRIGGER_EVENT_TYPE,
    DEFAULT_WORKFLOW_CAPABILITY_ID,
    SUPPORT_HANDLER_PATH,
    build_appgenerator_acceptance_files,
    build_appgenerator_acceptance_task_state,
    default_workflow_integration,
    run_deterministic_appgenerator_repair_loop_smoke,
    run_live_agentgenerator_to_appgenerator_acceptance_smoke,
    validate_appgenerator_acceptance_handoff,
)
from tests._generated_acceptance_fixtures import stub_contained_generated_runtime


class SmokeContext:
    def __init__(self, initial: dict[str, Any]) -> None:
        self.data = dict(initial)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value

    def to_dict(self) -> dict[str, Any]:
        return dict(self.data)


def _live_appgenerator_acceptance_smoke_enabled() -> bool:
    raw = str(os.getenv("RUN_LIVE_APPGENERATOR_ACCEPTANCE_SMOKE") or "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@pytest.fixture
def completed_validation_boundaries(monkeypatch):
    """Unit fixtures for runtime subprocess and contained build, not live evidence.

    Admission, static checks, repair, context persistence and export remain real.
    Only these two script-success tests opt into completed execution fixtures.
    """
    smoke = stub_contained_generated_runtime(monkeypatch, app_validation)
    build = AsyncMock(return_value=app_validation._base_result(strategy="docker", status="passed"))
    monkeypatch.setattr(app_validation, "_run_sandbox_validation", build)
    return smoke, build


@pytest.mark.asyncio
async def test_appgenerator_acceptance_handoff_fixture_passes_deterministic_gate(completed_validation_boundaries) -> None:
    result = await validate_appgenerator_acceptance_handoff()

    assert result["success"] is True, result["validation_errors"]
    assert result["app_bundle_acceptance_status"] == "passed"
    assert result["export_gate"]["allow_export"] is True
    assert result["app_validation_result"]["validation_status"] == "passed"
    assert result["context"]["app_validation_strategy_used"] == "docker"
    assert result["context"]["integration_tests_passed"] is True
    smoke, build = completed_validation_boundaries
    smoke.assert_awaited_once()
    build.assert_awaited_once()
    assert SUPPORT_HANDLER_PATH in build.await_args.kwargs["resolved_files"]
    assert result["app_bundle_validation_evidence"]["failed"] == []
    assert "workflow_integration" in result["app_bundle_validation_evidence"]["completed"]
    assert result["runtime_loader"]["loaded"] is True
    assert result["runtime_loader"]["module_ids"] == ["support_tickets"]
    assert DEFAULT_WORKFLOW_CAPABILITY_ID in result["runtime_loader"]["reaction_capability_ids"]


@pytest.mark.asyncio
async def test_appgenerator_repair_loop_scopes_handler_correction_and_exports(completed_validation_boundaries) -> None:
    result = await run_deterministic_appgenerator_repair_loop_smoke()

    assert result["success"] is True, result["validation_errors"]
    assert result["repaired_path"] == SUPPORT_HANDLER_PATH
    assert result["initial_acceptance_status"] == "failed"
    assert result["initial_bundle_repair"]["status"] == "needs_revision"
    assert result["initial_bundle_repair"]["target_agent"] == "ServiceAgent"
    assert result["repaired_acceptance_status"] == "passed"
    assert result["repaired_bundle_repair"]["status"] == "passed"
    assert result["export_gate"]["allow_export"] is True
    assert result["app_validation_result"]["validation_status"] == "passed"
    assert result["context"]["app_validation_strategy_used"] == "docker"
    smoke, build = completed_validation_boundaries
    assert smoke.await_count == 2
    build.assert_awaited_once()
    assert "class SupportTicketsModule:" in build.await_args.kwargs["resolved_files"][SUPPORT_HANDLER_PATH]
    assert result["packaging"]["handler_matches_contract"] is True
    assert result["packaging"]["preserved_unrelated_output"] is True
    assert result["runtime_loader"]["loaded"] is True
    assert "class SupportTicketsModule:" in result["context"]["generated_files"][SUPPORT_HANDLER_PATH]


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [False, True], ids=["handoff", "repaired-handler"])
async def test_script_cannot_export_when_runtime_smoke_has_no_database(monkeypatch, repair):
    monkeypatch.setattr(app_runtime_smoke, "resolve_smoke_mongo_uri", lambda: None)
    build = AsyncMock(side_effect=AssertionError("An incomplete runtime gate must not reach the build."))
    monkeypatch.setattr(app_validation, "_run_sandbox_validation", build)
    result = await (
        run_deterministic_appgenerator_repair_loop_smoke() if repair
        else validate_appgenerator_acceptance_handoff()
    )

    assert result["success"] is False
    assert result["export_gate"]["allow_export"] is False
    assert result["app_validation_result"]["validation_status"] == "pending"
    context = result["context"]
    assert context["integration_tests_passed"] is False
    acceptance = context["app_bundle_acceptance_result"]
    assert acceptance["status"] == "pending"
    assert acceptance["validation_evidence"]["failed"] == []
    assert acceptance["validation_evidence"]["skipped"] == ["app_runtime_load_worker", "app_runtime_smoke"]
    assert "workflow_integration" in acceptance["validation_evidence"]["completed"]
    assert "snapshot_digest" not in acceptance
    build.assert_not_awaited()
    if repair:
        assert result["initial_acceptance_status"] == "failed"
        assert result["initial_bundle_repair"]["target_agent"] == "ServiceAgent"
        assert result["packaging"]["handler_matches_contract"] is True
        assert result["packaging"]["preserved_unrelated_output"] is True


def test_appgenerator_acceptance_fixture_wires_workflow_capability_not_raw_workflow_name() -> None:
    files = build_appgenerator_acceptance_files()

    reactions_yaml = files["modules/support_tickets/contracts/reactions.yaml"]
    module_yaml = files["modules/support_tickets/module.yaml"]

    assert f"event_type: {DEFAULT_TRIGGER_EVENT_TYPE}" in reactions_yaml
    assert f"capability_id: {DEFAULT_WORKFLOW_CAPABILITY_ID}" in reactions_yaml
    assert "target:\n      kind: capability" in reactions_yaml
    assert "kind: workflow" in module_yaml
    assert "target: TicketBatchTriageWorkflow" in module_yaml


@pytest.mark.asyncio
async def test_appgenerator_acceptance_blocks_missing_workflow_reaction() -> None:
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    del files["modules/support_tickets/contracts/reactions.yaml"]
    context = SmokeContext(
        {
            "workflow_name": "AppGenerator",
            "app_id": "support-operations-live-acceptance",
            "chat_id": "test-missing-workflow-reaction",
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
            **build_appgenerator_acceptance_task_state(files),
        }
    )

    result = await run_app_bundle_acceptance_gate(files=files, context_variables=context)

    assert result["passed"] is False
    assert "workflow_integration" in result["validation_evidence"]["failed"]
    assert context.get("workflow_integration_validation_passed") is False
    assert result["bundle_repair"]["status"] == "needs_revision", result["bundle_repair"]
    assert result["bundle_repair"]["target_agent"] == "ConfigMiddlewareAgent"
    assert result["bundle_repair"]["attempt"] == 1
    assert context.get("bundle_repair_status") == "needs_revision"
    assert context.get("bundle_repair_attempt_count") == 1
    assert "workflow_trigger_reaction_declared" in context.get("bundle_repair_request")
    assert resolve_export_gate(context)["allow_export"] is False
    [missing] = [
        item for item in result["failed_tests"]
        if item["gate"] == "workflow_integration" and item["test"] == "workflow_trigger_reaction_declared"
    ]
    # The module declaring the workflow capability owns the reaction (mozaiks#1198 run 39).
    assert missing["path"] == "modules/support_tickets/contracts/reactions.yaml"


@pytest.mark.parametrize("declaring_modules", [0, 2])
def test_reaction_diagnostic_names_no_module_unless_exactly_one_declares_the_workflow(declaring_modules) -> None:
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    del files["modules/support_tickets/contracts/reactions.yaml"]
    manifest_path = "modules/support_tickets/module.yaml"
    if declaring_modules == 0:
        manifest = yaml.safe_load(files[manifest_path])
        manifest["capabilities"] = [
            capability for capability in manifest.get("capabilities") or [] if capability.get("kind") != "workflow"
        ]
        files[manifest_path] = yaml.safe_dump(manifest, sort_keys=False)
    else:
        files["modules/support_tickets_copy/module.yaml"] = files[manifest_path]
    context = SmokeContext({
        "generated_workflow_name": integration["workflow_name"],
        "generated_workflow_capability_id": integration["capability_id"],
        "generated_workflow_startup_mode": integration["startup_mode"],
        "generated_workflow_trigger_events": integration["trigger_events"],
    })

    result = app_validation.validate_workflow_integration_contract(files, context)

    [missing] = [item for item in result["failed_tests"] if item["test"] == "workflow_trigger_reaction_declared"]
    assert missing["path"] == "modules/*/contracts/reactions.yaml"  # ambiguous: no single owner to repair


@pytest.mark.asyncio
async def test_appgenerator_acceptance_blocks_workflow_trigger_capability_drift() -> None:
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    drifted_trigger_events = [
        {
            **integration["trigger_events"][0],
            "capability_id": "wrong-ticket-workflow",
        }
    ]
    context = SmokeContext(
        {
            "workflow_name": "AppGenerator",
            "app_id": "support-operations-live-acceptance",
            "chat_id": "test-workflow-trigger-capability-drift",
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": drifted_trigger_events,
            "app_validation_status": "skipped",
            "app_validation_strategy_used": "skip",
            **build_appgenerator_acceptance_task_state(files),
        }
    )

    result = await run_app_bundle_acceptance_gate(files=files, context_variables=context)
    gate = resolve_export_gate(context)

    assert result["passed"] is False
    assert gate["allow_export"] is False
    assert "workflow_integration" in result["validation_evidence"]["failed"]
    assert result["bundle_repair"]["status"] == "blocked"
    assert result["bundle_repair"]["attempt"] == 0
    assert context.get("bundle_repair_status") == "blocked"
    assert any(
        item["gate"] == "workflow_integration"
        and item["test"] == "workflow_trigger_capability_id_mismatch"
        for item in result["failed_tests"]
    )


@pytest.mark.asyncio
async def test_appgenerator_acceptance_blocks_invented_workflow_route() -> None:
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    manifest_path = "modules/support_tickets/module.yaml"
    manifest = yaml.safe_load(files[manifest_path])
    manifest["capabilities"].append({
        "capability_id": "wrong-ticket-workflow", "kind": "workflow",
        "target": "WrongTicketWorkflow", "title": "Wrong generated workflow",
    })
    files[manifest_path] = yaml.safe_dump(manifest, sort_keys=False)
    files["modules/support_tickets/contracts/reactions.yaml"] += f"""
  - id: wrong_ticket_workflow_route
    event_type: {DEFAULT_TRIGGER_EVENT_TYPE}
    target:
      kind: capability
      capability_id: wrong-ticket-workflow
    description: Drifted route to an invented workflow capability.
"""
    context = SmokeContext(
        {
            "workflow_name": "AppGenerator",
            "app_id": "support-operations-live-acceptance",
            "chat_id": "test-invented-workflow-route",
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
            "app_validation_status": "skipped",
            "app_validation_strategy_used": "skip",
            **build_appgenerator_acceptance_task_state(files),
        }
    )

    result = await run_app_bundle_acceptance_gate(files=files, context_variables=context)
    failed_tests = {
        item["test"]
        for item in result["failed_tests"]
        if item.get("gate") == "workflow_integration"
    }

    assert result["passed"] is False
    assert resolve_export_gate(context)["allow_export"] is False
    assert "workflow_capability_not_in_metadata" in failed_tests
    assert "workflow_trigger_ambiguous_workflow_reaction" in failed_tests
    assert result["bundle_repair"]["status"] == "needs_revision"
    assert result["bundle_repair"]["target_agent"] == "ConfigMiddlewareAgent"
    assert context.get("bundle_repair_status") == "needs_revision"


@pytest.mark.parametrize("source", [None, "av_older", "av_pinned"])
def test_workflow_integration_gate_requires_the_pinned_source_even_with_no_workflows(source):
    context = {"artifact_kind": "workflow_bundle", "artifact_version_id": "av_pinned"}
    if source:
        context["workflow_integration_metadata"] = {"workflows": [], "source_artifact_version_id": source}
    result = app_validation.validate_workflow_integration_contract({}, context)
    assert result["passed"] is (source == "av_pinned")
    if source != "av_pinned":
        assert result["failed_tests"][0]["test"] == "workflow_integration_source"


@pytest.mark.parametrize("external", ["platform.identity.signed_in", "hosted.billing.activated", "mozaikspay.billing.checkout"])
def test_generated_module_emit_cannot_verify_an_external_workflow_event(external):
    workflow = default_workflow_integration()
    workflow["trigger_events"][0]["event_type"] = external
    files = build_appgenerator_acceptance_files(workflow)
    result = app_validation.validate_workflow_integration_contract(
        files, {"workflow_integration_metadata": {"workflows": [workflow]}},
    )
    assert result["passed"] is False
    assert [item["test"] for item in result["failed_tests"]] == ["workflow_trigger_external_producer_unverified"]


def test_generated_workflows_cannot_share_the_same_event_and_capability_pair():
    workflow = default_workflow_integration()
    files = build_appgenerator_acceptance_files(workflow)
    duplicate = {**workflow, "workflow_name": "Escalation"}
    result = app_validation.validate_workflow_integration_contract(
        files, {"workflow_integration_metadata": {"workflows": [workflow, duplicate]}},
    )
    assert result["passed"] is False
    assert "workflow_trigger_duplicate_binding" in {item["test"] for item in result["failed_tests"]}


@pytest.mark.parametrize(
    ("target", "passes"),
    [(DEFAULT_WORKFLOW_CAPABILITY_ID, False), ("support_tickets.list", True)],
)
def test_generated_event_requires_a_matching_trigger_for_workflow_reactions(target, passes):
    workflow = default_workflow_integration()
    files = build_appgenerator_acceptance_files(workflow)
    path = "modules/support_tickets/contracts/reactions.yaml"
    reactions = yaml.safe_load(files[path])
    reactions["reactions"].append({
        "id": "on_ticket_created",
        "event_type": "domain.support_ticket.created",
        "target": {"kind": "capability", "capability_id": target},
    })
    files[path] = yaml.safe_dump(reactions)
    result = app_validation.validate_workflow_integration_contract(
        files, {"workflow_integration_metadata": {"workflows": [workflow]}},
    )
    assert result["passed"] is passes
    if not passes:
        failure, = result["failed_tests"]
        assert failure["test"] == "workflow_trigger_ambiguous_workflow_reaction"
        assert "domain.support_ticket.created" in failure["error"]
        assert target in failure["error"]


@pytest.mark.asyncio
async def test_appgenerator_acceptance_requires_deployment_artifacts_when_requested() -> None:
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    context = SmokeContext(
        {
            "workflow_name": "AppGenerator",
            "app_id": "support-operations-live-acceptance",
            "chat_id": "test-missing-deployment-artifacts",
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
            "includeDockerfiles": True,
        }
    )

    result = await run_app_bundle_acceptance_gate(files=files, context_variables=context)

    assert result["passed"] is False
    assert "bundle_scan" in result["validation_evidence"]["failed"]
    assert any(
        "deployment artifacts" in item["error"]
        for item in result["failed_tests"]
        if item.get("gate") == "bundle_scan"
    )


@pytest.mark.asyncio
async def test_appgenerator_acceptance_requires_deployment_artifacts_for_production_profile() -> None:
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    context = SmokeContext(
        {
            "workflow_name": "AppGenerator",
            "app_id": "support-operations-live-acceptance",
            "chat_id": "test-missing-production-deployment-artifacts",
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
            "deployment_profile": "production_container",
        }
    )

    result = await run_app_bundle_acceptance_gate(files=files, context_variables=context)

    assert result["passed"] is False
    assert "bundle_scan" in result["validation_evidence"]["failed"]
    assert any(
        "deployment artifacts" in item["error"]
        for item in result["failed_tests"]
        if item.get("gate") == "bundle_scan"
    )


@pytest.mark.asyncio
async def test_appgenerator_acceptance_blocks_integration_repair_after_global_budget() -> None:
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    del files["modules/support_tickets/contracts/reactions.yaml"]
    task_state = build_appgenerator_acceptance_task_state(files)
    context = SmokeContext(
        {
            "workflow_name": "AppGenerator",
            "app_id": "support-operations-live-acceptance",
            "chat_id": "test-workflow-integration-repair-exhausted",
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
            "bundle_repair_attempt_count": 2,
            # The budget went to these tasks already; a repeat waits on the cap.
            "bundle_repair_result": {"selected_task_ids": [
                task["task_id"] for task in task_state["app_build_plan"]["build_tasks"]
            ]},
            **task_state,
        }
    )

    result = await run_app_bundle_acceptance_gate(files=files, context_variables=context)

    assert result["passed"] is False
    assert result["bundle_repair"]["status"] == "blocked"
    assert result["bundle_repair"]["attempt"] == 2
    assert result["bundle_repair"]["repairable"] is False
    assert context.get("bundle_repair_status") == "blocked"
    assert context.get("bundle_repair_attempt_count") == 2
    assert resolve_export_gate(context)["allow_export"] is False


@pytest.mark.skipif(
    not _live_appgenerator_acceptance_smoke_enabled(),
    reason=(
        "Set RUN_LIVE_APPGENERATOR_ACCEPTANCE_SMOKE=1 to run the live "
        "AgentGenerator to AppGenerator acceptance smoke"
    ),
)
def test_live_agentgenerator_to_appgenerator_acceptance_smoke() -> None:
    result = asyncio.run(
        run_live_agentgenerator_to_appgenerator_acceptance_smoke(timeout_seconds=600.0)
    )

    assert result["success"] is True, result.get("validation_errors")
    assert result["live_agentgenerator"]["task_run_trace"]["max_overlap"] >= 2
    assert result["live_agentgenerator"]["semantic_drift"]["valid"] is True
    assert result["appgenerator_acceptance"]["app_bundle_acceptance_status"] == "passed"
    assert result["appgenerator_acceptance"]["export_gate"]["allow_export"] is True
