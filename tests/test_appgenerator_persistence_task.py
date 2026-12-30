"""Only a reviewed, greenfield contract serializer may omit DatabaseAgent."""

import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from factory_app.workflows._shared.pack_selection import (
    record_reviewed_pack_rows,
    selected_pack_rows,
)
from factory_app.workflows.AppGenerator.tools.app_build_plan import batch_item_for_plan_task
from factory_app.workflows.AppGenerator.tools.app_plan_review import (
    _assign_persistence_contract,
    review_app_build_plan,
)
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from tests.reviewed_pack_fixture import reviewed_pack_fixture
from tests.test_app_plan_review import _context as _plan_context
from tests.test_app_plan_review import _plan
from tests.test_continuous_deterministic_materialization import _load_models


def _context(*, pack_ids=(), **task_changes):
    tasks = []
    _assign_persistence_contract(tasks)
    tasks[0].update(task_changes)
    context = reviewed_pack_fixture({
        **_plan_context().snapshot(), "workflow_sequence": "build",
        "app_plan_ready": True, "app_plan_outcome": "ready",
        "app_build_plan": {"build_tasks": tasks, "capability_packs": []},
        "app_task_batch_items": [batch_item_for_plan_task(tasks[0])],
        "design_docs_artifact_version_id": "design-1",
    }, list(pack_ids))
    context["design_docs_artifact"]["_id"] = "design-1"
    if pack_ids:
        rows = selected_pack_rows(context)
        context["app_build_plan"]["capability_packs"] = record_reviewed_pack_rows(rows, rows)
    return context


def test_actual_plan_review_dispatches_a_local_serializer():
    _load_models()
    values = reviewed_pack_fixture(_plan_context().snapshot(), [])
    values["design_docs_build_artifact"] = values.pop("design_docs_artifact")
    values["design_docs_build_artifact"]["_id"] = values["design_docs_artifact_version_id"] = "design-1"
    context = ContextVariablesBridge(values)
    result = review_app_build_plan(AppBuildPlan=_plan(), context_variables=context)
    assert result["outcome"] == "ready", result
    snapshot = context.snapshot()
    task = next(item for item in snapshot["app_task_batch_items"] if item["task_type"] == "persistence_contract")
    assert task_batches._code_owned_task_output(
        task, snapshot, workflow_name="AppGenerator", initial_dispatch=snapshot,
    ) is not None, task
    assert task_batches._code_owned_task_output(task, snapshot, workflow_name="AppGenerator") is None
    assert task_batches._code_owned_task_output(
        task, snapshot, workflow_name="AgentGenerator", initial_dispatch=snapshot,
    ) is None


async def _execute(monkeypatch, context, run, *, trigger="AppPlanAgent", agents_factory=None):
    monkeypatch.setattr(task_batches.AG2TaskBatchRunner, "run", run)
    config = task_batches.load_task_batches_config(
        "AppGenerator", workflows_root=Path(__file__).resolve().parents[1] / "factory_app" / "workflows",
    )
    await task_batches.execute_task_batches_for_trigger(
        workflow_name="AppGenerator", trigger_agent=trigger, batches_config=config,
        agents={"DatabaseAgent": object(), "ControllerAgent": object()}, context_variables=context,
        chat_id="db", app_id=context["app_id"], user_id="user-1",
        fresh_agents_per_task=agents_factory is not None, agents_factory=agents_factory,
        parent_channel_id="db-parent", checkpoint=AsyncMock(),
    )
    return context["app_task_batch_results"]


@pytest.mark.asyncio
async def test_reviewed_serializer_materializes_for_a_custom_downstream_worker(monkeypatch):
    context = _context()
    path = "services/integrations/ratings_client.py"
    custom = {
        "task_id": "custom", "task_type": "api_surface", "initial_agent": "ControllerAgent",
        "initial_message": "Build ratings client", "owned_paths": [path], "depends_on": ["data_contract"],
    }
    context["app_build_plan"]["build_tasks"].append(custom)
    context["app_task_batch_items"].append(batch_item_for_plan_task(custom))
    calls = []

    async def run(_runner, request):
        calls.append(request.task_id)
        dependency = request.context_variables["dependency_task_outputs"]["data_contract"]
        assert json.loads(extract_code_file_map_from_payload(dependency)["data/contract.json"]) == context["data_contract"]
        return AG2TaskBatchRunnerResult(
            status=RunStatus.COMPLETED, output={"code_files": [{"filename": path, "content": "def stars(): return 5"}]},
        )

    results = await _execute(monkeypatch, context, run)
    assert calls == ["custom"]
    assert context["app_task_batch_status"] == "completed", results
    result = results["data_contract"]
    assert result["_ag2_task_lifecycle"]["status"] == "code_owned"
    assert result["_task_id"] == "data_contract" and result["_worker_agent"] == "DatabaseAgent"
    assert result["database_files"] == [] and result["pending_schema_migration"] is None
    assert extract_code_file_map_from_payload(results["custom"]) == {path: "def stars(): return 5"}


@pytest.mark.asyncio
async def test_database_worker_still_authors_migrations(monkeypatch):
    path = "data/migrations/m_20260502_143022.json"
    migration = {
        "migration_id": "m_20260502_143022", "version": "1", "schema_version": "mozaiks.data_migration.v1",
        "operations": [{"type": "ensure_collection", "module_id": "reports", "entity_name": "reports"}],
    }
    context = _context(owned_paths=["data/contract.json", path])
    calls = []

    async def run(_runner, request):
        calls.append(request.task_id)
        return AG2TaskBatchRunnerResult(
            status=RunStatus.COMPLETED,
            output={"database_files": [{"path": path, "content": json.dumps(migration)}], "pending_schema_migration": None},
        )

    results = await _execute(monkeypatch, context, run)
    assert calls == ["data_contract"]
    assert context["app_task_batch_status"] == "completed", results
    files = extract_code_file_map_from_payload(results["data_contract"])
    assert json.loads(files[path])["operations"][0]["module_id"] == "reports"


def _local(context):
    return task_batches._code_owned_task_output(
        context["app_task_batch_items"][0], context,
        workflow_name="AppGenerator", initial_dispatch=context,
    )


@pytest.mark.parametrize("changes", [
    {"initial_agent": "ControllerAgent"}, {"task_type": "api_surface"}, {"task_type": "data_migrations"},
    {"execution_target": "AgentGenerator"}, {"pending_schema_migration": {}},
    {"capability_pack_id": "commerce"}, {"surface_id": "orders"}, {"surface_kind": "workflow"},
    {"owned_paths": ["data/../data/contract.json"]}, {"owned_paths": ["./data/contract.json"]},
    {"owned_paths": ["data/contract.json", "data/contract.json"]},
    {"context_variables": {"build_mode": "initial"}}, {"integration_needs": ["custom"]},
])
def test_mixed_or_misbound_task_is_never_local(changes):
    assert _local(_context(**changes)) is None


@pytest.mark.parametrize("changes", [
    {"build_mode": "revision"}, {"workflow_sequence": "app_revision"}, {"revision_scope": "patch"},
    {"brownfield_build_path": "reuse"}, {"revision_source_artifact_version_id": "prior"},
    {"pending_schema_migration": {}}, {"app_plan_ready": False}, {"app_plan_outcome": "blocked"},
    {"data_contract": {}}, {"design_docs_artifact": None}, {"design_docs_artifact_version_id": "stale"},
    {"run_build_binding": {"phase": "refinement"}}, {"brownfield_registration": {"id": "previous"}},
    {"change_request_id": "change"}, {"subscription_revision_baseline": {"app": "prior"}},
])
def test_only_approved_initial_tasks_are_local(changes):
    context = _context()
    assert _local(context) is not None
    context.update(changes)
    assert _local(context) is None


@pytest.mark.asyncio
async def test_unapproved_contract_still_fails_admission(monkeypatch):
    context = _context()
    summary = context["design_docs_artifact"]["commit_metadata"]["metadata"]["summary_payload"]
    summary["access_policy_review"]["status"] = "pending"
    assert _local(context) is None

    run = AsyncMock()
    results = await _execute(monkeypatch, context, run)
    run.assert_not_awaited()
    assert context["app_task_batch_status"] == "partial"
    failure = results["_failed"]["data_contract"]
    assert failure["failure_kind"] == "execution_failed" and failure["attempts"] == 0
    assert "review is not complete" in failure["error"]


@pytest.mark.asyncio
async def test_rejected_local_serialization_keeps_the_bounded_worker_correction(monkeypatch):
    context = _context()
    run = AsyncMock(return_value=AG2TaskBatchRunnerResult(
        status=RunStatus.COMPLETED, output={"database_files": [], "pending_schema_migration": None},
    ))
    # Simulate a missing renderer output. The normal ownership check must still reject it.
    with monkeypatch.context() as failed:
        failed.setattr(task_batches, "materialize_data_contract", lambda files, **_: files)
        results = await _execute(failed, context, run)
    run.assert_not_awaited()
    rejection = results["_failed"]["data_contract"]
    assert rejection["recoverable"] and rejection["attempts"] == 1
    assert "did not emit any code files" in rejection["error"]
    context["app_task_recovery_request"] = {
        "batch_id": "app_build_tasks", "request_id": "repair-1",
        "input_fingerprint": results["_meta"]["input_fingerprint"], "root_task_ids": ["data_contract"],
    }
    recovered = await _execute(monkeypatch, context, run, trigger="AppValidationAgent")
    run.assert_awaited_once()
    assert context["app_task_batch_status"] == "completed", recovered
    assert recovered["_meta"]["task_attempts"]["data_contract"] == 2
    assert "data/contract.json" in extract_code_file_map_from_payload(recovered["data_contract"])


@pytest.mark.asyncio
async def test_approved_pack_retains_its_ownership_with_fresh_agents(monkeypatch):
    context = _context(pack_ids=["content"])
    agents_factory = AsyncMock(return_value={"DatabaseAgent": object()})
    run = AsyncMock()
    results = await _execute(monkeypatch, context, run, agents_factory=agents_factory)
    agents_factory.assert_awaited_once()
    assert agents_factory.await_args.args[1]["current_task_id"] == "data_contract"
    run.assert_not_awaited()
    assert results["data_contract"]["_ag2_task_lifecycle"]["status"] == "code_owned"
    files = extract_code_file_map_from_payload(results["data_contract"])
    assert list(files) == ["data/contract.json"]
    assert json.loads(files["data/contract.json"]) == context["data_contract"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["digest", "selection"])
async def test_changed_pack_cannot_be_admitted_or_repaired_by_the_worker(monkeypatch, mismatch):
    context = _context(pack_ids=["content"])
    if mismatch == "digest":
        context["app_build_plan"]["capability_packs"][0]["digest"] = "0" * 64
    else:
        context["app_build_plan"]["capability_packs"] = []
    run = AsyncMock()
    results = await _execute(monkeypatch, context, run)
    run.assert_not_awaited()
    failure = results["_failed"]["data_contract"]
    assert failure["failure_kind"] == "execution_failed" and failure["attempts"] == 0
    expected = "digest" if mismatch == "digest" else "owner-reviewed"
    assert expected in failure["error"]


def test_stale_or_ambiguous_dispatch_and_changed_approval_are_never_local():
    context = _context()
    context["app_build_plan"]["build_tasks"][0]["initial_message"] = "changed"
    assert _local(context) is None
    context = _context()
    context["app_task_batch_items"].append(deepcopy(context["app_task_batch_items"][0]))
    assert _local(context) is None
    context = _context()
    context["data_contract"] = {"version": "1", "surfaces": []}
    assert _local(context) is None
    context = _context()
    context["app_build_plan"]["pending_schema_migration"] = {}
    assert _local(context) is None
