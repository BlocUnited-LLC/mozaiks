"""Offline proof through Factory policy, AG2 batch execution, assembly, and acceptance."""

from __future__ import annotations

import asyncio
from collections import Counter
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.app_build_plan import app_build_plan
from factory_app.workflows.AppGenerator.tools.app_validation import run_app_bundle_acceptance_gate
from factory_app.workflows.AppGenerator.tools.assemble_app_tasks import assemble_app_tasks
from factory_app.workflows.AppGenerator.tools.code_file_utils import compose_bundle_auth_routes
from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import save_auth_scaffold
from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_task_recovery
from factory_app.workflows.AppGenerator.tools.studio_validation import validate_studio_build
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.events import auto_tool_handler
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches as tb
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.frozen import detach
from tests.factory_context import factory_context
from tests.test_appplan_materialization_acceptance import (
    WORKFLOWS_ROOT,
    _approved_context_values,
    _file_map,
    _load_fixture_plan,
    _task_output,
)


def _invalid_manifest(content, defect):
    manifest = yaml.safe_load(content)
    action = next(row for row in manifest["actions"] if row["id"] == "view_report")
    if defect == "class":
        manifest["module"]["handler"] += " small?"
    elif defect == "method":
        action["handler_method"] += " small?"
    else:
        assert defect == "filter"
        action["input_schema"] = {
            "type": "object", "required": ["category"],
            "properties": {
                "page": {"type": "integer"}, "page_size": {"type": "integer"},
                "search": {"type": "string"}, "category": {"type": "string"},
            },
        }
        action["output_schema"]["properties"]["total"] = {"type": "integer"}
        action["output_schema"]["required"] = ["reports", "total"]
    return yaml.safe_dump(manifest, sort_keys=False)


def _fixture(monkeypatch, *, correction="valid", bad_manifest=None):
    context = ContextVariablesBridge(factory_context({
        **_approved_context_values(),
        "app_id": "generated-saas-plan", "app_name": "Generated SaaS Plan",
        "app_slug": "generated-saas-plan", "landing_spot": "/reports",
        "chat_id": "bounded-recovery-proof", "build_task_model": "AppBuildTask",
        "app_validation_strategy_used": "skip", "app_validation_status": "skipped",
    }))
    app_build_plan(AppBuildPlan=_load_fixture_plan(), context_variables=context)
    config = tb.load_task_batches_config("AppGenerator", workflows_root=WORKFLOWS_ROOT)
    assert config.batches[0].recovery is not None
    counts, checkpoints, calls = Counter(), [], []

    async def checkpoint(updates):
        checkpoints.append(deepcopy(updates))

    async def execute(trigger):
        replay_context = context.snapshot()
        try:
            await tb.execute_task_batches_for_trigger(
                workflow_name="AppGenerator", trigger_agent=trigger, batches_config=config,
                agents={name: object() for name in (
                    "ConfigMiddlewareAgent", "DatabaseAgent", "ModelAgent", "ServiceAgent", "AppSchemaAgent",
                )}, context_variables=replay_context, chat_id=context.get("chat_id"),
                app_id=context.get("app_id"), user_id="user-1", fresh_agents_per_task=False,
                checkpoint=checkpoint,
                parent_channel_id="test-parent-channel",
            )
        finally:
            for key, value in replay_context.items():
                context.set(key, value)

    async def run(self, request):
        task = request.context_variables["current_task"]
        counts[request.task_id] += 1
        calls.append(request)
        assert set(request.context_variables["dependency_task_outputs"]) == set(task["depends_on"])
        reservation = checkpoints[-1]["app_task_batch_results"]["_meta"]["in_flight"]
        assert reservation[request.task_id]["attempt"] == counts[request.task_id]
        if request.task_id == "task_reports_services" and counts[request.task_id] == 2 and correction == "interrupted":
            raise asyncio.CancelledError()
        output = _task_output(task_id=request.task_id, task_type=task["task_type"], task=task)
        if bad_manifest:
            if request.task_id == "task_reports_module" and counts[request.task_id] == 1:
                manifest = next(f for f in output["code_files"] if f["filename"] == "modules/reports/module.yaml")
                manifest["content"] = _invalid_manifest(manifest["content"], bad_manifest)
        elif request.task_id == "task_reports_services" and (counts[request.task_id] == 1 or correction == "invalid"):
            output["code_files"].append({
                "filename": "modules/reports/backend/schemas.py", "content": "class ForeignServiceSchema: pass\n",
            })
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output=output)

    monkeypatch.setattr(tb.AG2TaskBatchRunner, "run", run)
    return context, execute, counts, checkpoints, calls


async def _check_reassembled_bundle(context):
    files = _file_map(await assemble_app_tasks(context_variables=context))
    files.update(_file_map(await save_auth_scaffold(context_variables=context)))
    compose_bundle_auth_routes(files)
    gate = await run_app_bundle_acceptance_gate(files=files, context_variables=context)
    assert gate["status"] == "pending", gate
    assert gate["validation_evidence"]["failed"] == []
    assert gate["validation_evidence"]["skipped"] == ["app_runtime_load_worker", "app_runtime_smoke"]
    assert gate["functional_completeness"]["passed"] is True
    return files


@pytest.mark.asyncio
async def test_studio_reports_recovery_without_a_terminal_chat_warning(monkeypatch):
    context, execute, counts, _, _ = _fixture(monkeypatch, bad_manifest="filter")
    await execute("AppPlanAgent")
    await assemble_app_tasks(context_variables=context)
    transport = AsyncMock()
    monkeypatch.setattr(auto_tool_handler, "_get_simple_transport", AsyncMock(return_value=transport))
    handler = auto_tool_handler.AutoToolEventHandler()
    binding = auto_tool_handler.AutoToolBinding(
        model_name="AppValidationRequest", agent_name="AppValidationAgent",
        tool_name="validate_studio_build", function=validate_studio_build,
        param_names=("AppValidationRequest",), accepts_context=True, ui_config={}, model_cls=None,
    )

    async def validate(turn):
        result, status = await handler._invoke_tool(binding, {
            "AppValidationRequest": {"validation_strategy": "skip"}, "context_variables": context,
        })
        await handler._emit_tool_result(binding, binding.agent_name, context.get("chat_id"), result, status, turn)
        return result, transport.send_event_to_ui.await_args.args[0]

    result, event = await validate("rejected")
    assert detach(context.get("app_task_recovery_request"))["root_task_ids"] == ["task_reports_module"]
    assert result["app_bundle_acceptance_result"]["passed"] is False
    assert result["integration_tests_passed"] is False
    assert event["success"] is True  # The tool arranged recovery. Export stays blocked.
    assert result["status"] == "pending"
    await execute("AppValidationAgent")
    assert context.get("app_task_recovery_status") == "completed"
    assert counts["task_reports_module"] == 2
    await assemble_app_tasks(context_variables=context)

    # A subsequent unverified build still needs a visible, terminal warning.
    result, event = await validate("unverified")
    assert context.get("app_validation_ends_run") is True
    assert result["status"] == "failed"
    assert event["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("defect", "expected_error", "marker"), [
    ("class", "backend.handler:ClassName", "ReportsModule small?"),
    ("method", "valid Python method name", "view_report small?"),
    ("filter", "cannot supply required inputs: category", "category"),
])
async def test_invalid_contract_retries_only_manifest_owner_before_releasing_dependents(
    monkeypatch, defect, expected_error, marker,
):
    context, execute, counts, _, calls = _fixture(monkeypatch, bad_manifest=defect)
    await execute("AppPlanAgent")
    root = "task_reports_module"
    before = deepcopy(detach(context.get("app_task_batch_results")))
    failures = before["_failed"]
    assert failures[root]["failure_kind"] == "output_rejected"
    source = "reports/view_report" if defect == "filter" else "modules/reports/module.yaml"
    assert source in failures[root]["error"]
    assert expected_error in failures[root]["error"]
    assert marker in str(failures[root]["rejected_output"])
    blocked = set(failures) - {root}
    assert {"task_reports_services", "task_report_pages"} <= blocked
    assert all(failures[key]["failure_kind"] == "dependency_blocked" and counts[key] == 0 for key in blocked)
    retained = {key: value for key, value in before.items() if not key.startswith("_")}
    assert retained

    partial = _file_map(await assemble_app_tasks(context_variables=context))
    await run_app_bundle_acceptance_gate(files=partial, context_variables=context)
    assert detach(context.get("app_task_recovery_request"))["root_task_ids"] == [root]
    await execute("AppValidationAgent")
    assert context.get("app_task_batch_status") == "completed"
    after = detach(context.get("app_task_batch_results"))
    assert counts == Counter({root: 2, **dict.fromkeys(blocked | set(retained), 1)})
    assert all(after[key] == value for key, value in retained.items())
    for task_id in retained:
        assert after["_meta"]["accepted_output_digests"][task_id] == before["_meta"]["accepted_output_digests"][task_id]
    assert failures[root]["error"] in [call for call in calls if call.task_id == root][1].prompt
    service = next(call for call in calls if call.task_id == "task_reports_services")
    manifest = str(service.context_variables["dependency_task_outputs"][root])
    assert "backend.handler:ReportsModule" in manifest and marker not in manifest
    await _check_reassembled_bundle(context)


@pytest.mark.asyncio
async def test_failed_service_correction_releases_page_and_passes_complete_app_acceptance(monkeypatch):
    context, execute, counts, _, calls = _fixture(monkeypatch)
    await execute("AppPlanAgent")
    assert context.get("app_task_batch_status") == "partial"
    evidence = deepcopy(detach(context.get("app_task_batch_results")))
    failure = evidence["_failed"]["task_reports_services"]
    assert failure["failure_kind"] == "output_rejected"
    assert "modules/reports/backend/schemas.py" in failure["error"]
    assert evidence["_failed"]["task_report_pages"]["failure_kind"] == "dependency_blocked"
    assert counts["task_report_pages"] == 0
    retained = {key: value for key, value in evidence.items() if not key.startswith("_")}

    partial = _file_map(await assemble_app_tasks(context_variables=context))
    assert detach(context.get("app_task_batch_results")) == evidence
    assert "app.json" not in partial
    before = await run_app_bundle_acceptance_gate(files=partial, context_variables=context)
    assert before["passed"] is False
    request = detach(context.get("app_task_recovery_request"))
    assert request["root_task_ids"] == ["task_reports_services"]

    await execute("AppValidationAgent")
    assert context.get("app_task_batch_status") == "completed"
    assert context.get("app_task_recovery_status") == "completed"
    assert detach(context.get("app_task_batch_results"))["_meta"]["failure_history"]["task_reports_services"][0] == failure
    assert counts["task_reports_services"] == 2
    assert counts["task_report_pages"] == 1
    for task_id, accepted in retained.items():
        assert counts[task_id] == 1
        assert detach(context.get("app_task_batch_results"))[task_id] == accepted
    corrected_call = [call for call in calls if call.task_id == "task_reports_services"][1]
    assert failure["error"] in corrected_call.prompt
    assert any("schemas.py" in item["filename"]
               for output in corrected_call.context_variables["dependency_task_outputs"].values()
               for item in output.get("code_files", []))

    files = await _check_reassembled_bundle(context)
    assert "ForeignServiceSchema" not in files["modules/reports/backend/schemas.py"]

    # Explicit final snapshot validation cannot refill an omitted page from stale context.
    incomplete = {path: content for path, content in files.items() if path != "ui/pages/reports.yaml"}
    rejected = await run_app_bundle_acceptance_gate(files=incomplete, context_variables=context)
    assert rejected["passed"] is False
    assert any(item["path"] == "ui/pages/reports.yaml"
               for item in rejected["planned_completeness"]["diagnostics"])


@pytest.mark.asyncio
@pytest.mark.parametrize("correction", ["invalid", "interrupted"])
async def test_failed_or_interrupted_correction_stays_blocked_without_replaying_successes(monkeypatch, correction):
    context, execute, counts, checkpoints, _ = _fixture(monkeypatch, correction=correction)
    await execute("AppPlanAgent")
    retained = deepcopy(detach(context.get("app_task_batch_results"))["task_reports_models"])
    failure = deepcopy(detach(context.get("app_task_batch_results"))["_failed"]["task_reports_services"])
    partial = _file_map(await assemble_app_tasks(context_variables=context))
    assert prepare_task_recovery(context)["root_task_ids"] == ["task_reports_services"]
    if correction == "interrupted":
        with pytest.raises(asyncio.CancelledError):
            await execute("AppValidationAgent")
        for key, value in checkpoints[-1].items():
            context.set(key, value)
    else:
        await execute("AppValidationAgent")
    assert prepare_task_recovery(context) is None
    counts_before = counts.copy()
    await execute("AppValidationAgent")
    assert counts == counts_before
    assert counts["task_reports_services"] == 2
    assert counts["task_report_pages"] == 0
    assert detach(context.get("app_task_batch_results"))["task_reports_models"] == retained
    assert detach(context.get("app_task_batch_results"))["_meta"]["failure_history"]["task_reports_services"][0] == failure
    gate = await run_app_bundle_acceptance_gate(files=partial, context_variables=context)
    assert gate["passed"] is False
    assert detach(context.get("app_task_recovery_request")) is None
