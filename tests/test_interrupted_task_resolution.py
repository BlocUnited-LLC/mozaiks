"""A missing reply can be replaced locally without re-asking its worker or planner."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ag2.knowledge import MemoryKnowledgeStore
from ag2.network import EV_PACKET, Hub

from mozaiksai.core.adapters.ag2_network_runner import (
    AG2NetworkRunner,
    AG2NetworkRunnerRequest,
    checkpoint_agent_context,
)
from mozaiksai.core.adapters.ag2_workflow_view import WorkflowHistoryAdapter
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.session.build_context import load_trusted_build_context
from mozaiksai.core.workflow import task_batches as tb
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge, _workflow_tool_invocation
from mozaiksai.core.workflow.context.authority import (
    TASK_BATCH_WRITER,
    build_context_authority_policy,
    task_batch_written_context_keys,
)
from scripts import recover_app_task as recovery
from tests.test_ag2_knowledge_store_real_mongo import mongo as _mongo
from tests.test_ag2_network_execution_alignment import _DeterministicAgent
from tests.test_appplan_materialization_acceptance import _load_fixture_plan

mongo = _mongo


@pytest.fixture
def interrupted():
    config = tb.load_task_batches_config("AppGenerator")
    batch, = config.batches
    wf = recovery.workflow_manager.get_config("AppGenerator")
    policy = build_context_authority_policy(
        workflow_name="AppGenerator", definitions=wf["context_variables"]["definitions"],
        transition_rules=wf["transition_graph"]["transition_rules"],
        task_batch_context_keys=task_batch_written_context_keys(config),
    )
    plan = _load_fixture_plan()
    first, last = [x for x in plan["build_tasks"] if x["task_id"] in {"task_reports_models", "task_reports_services"}]
    first["depends_on"] = []
    last.update(owned_paths=["modules/reports/backend/service.py"], depends_on=[first["task_id"]], context_variables={})
    plan.update(build_tasks=[first, last], capability_packs=[], pending_schema_migration=None, readiness_profile="none")
    from factory_app.workflows.AppGenerator.tools.app_build_plan import _apply_reviewed_page_writes

    plan["pages"][0]["ui_surface"] = "declarative_page"
    _apply_reviewed_page_writes(plan["pages"], {})
    assert plan["pages"][0]["required_write_actions"] == []
    ctx = dict(load_trusted_build_context(policy))
    ctx.update(
        app_id="app", chat_id="chat", user_id="owner", workflow_name="AppGenerator",
        app_plan_ready=True, app_plan_outcome="ready", app_build_plan=plan,
        app_task_batch_items=plan["build_tasks"], app_task_batch_status="running",
        run_build_binding={"build_id": "build", "build_registry_id": "registry", "target_app_id": "target", "phase": "genesis"},
    )
    submission = {"agent_message": None, "deleted_files": None, "python_files": [{
        "path": last["owned_paths"][0], "kind": "service", "contract_refs": [],
        "purpose": "Report service", "content": "def title():\n    return 'Reports'\n",
    }]}
    return dict(
        workflow_name="AppGenerator", context=ctx, app_id="app", user_id="owner", chat_id="chat",
        channel_id="channel", batch=batch, task_id=last["task_id"], submission=submission, policy=policy,
    )


def test_recovery_projects_workers_without_mutating_the_reviewed_plan(interrupted):
    plan = interrupted["context"]["app_build_plan"]
    plan["build_tasks"][0]["context_variables"] = {"display": {"accent": "ocean"}}
    original = deepcopy(plan)
    wire = json.loads(recovery._plan_reply(plan))["AppBuildPlan"]["build_tasks"]
    assert all("initial_agent" not in task for task in wire)
    assert [task["task_id"] for task in wire] == [task["task_id"] for task in original["build_tasks"]]
    assert json.loads(wire[0]["context_variables"][0]["value"]) == {"accent": "ocean"}
    assert plan == original
    plan["build_tasks"][0]["initial_agent"] = "ServiceAgent"
    with pytest.raises(ValueError, match="conflicting worker"):
        recovery._plan_reply(plan)


def _checkpoint(args):
    ctx, batch = args["context"], args["batch"]
    first, last = tasks = ctx["app_task_batch_items"]
    first_id, last_id = first["task_id"], last["task_id"]
    old = {
        "task_id": first_id, "_task_id": first_id, "_worker_agent": first["initial_agent"],
        "_owned_paths": first["owned_paths"],
        "code_files": [{"filename": first["owned_paths"][0], "content": "class Report: pass\n"}],
    }
    return tb._build_batch_outputs(
        batch=batch, completed={first_id: old}, failed={}, task_count=2, status="running",
        metadata={
            "evidence_version": 1, "parent_channel_id": args["channel_id"],
            "input_fingerprint": tb._batch_input_fingerprint(
                workflow_name="AppGenerator", batch=batch, context_variables=ctx, task_items=tasks,
                app_id="app", chat_id="chat", parent_channel_id=args["channel_id"],
            ),
            "task_inventory_digest": tb.task_inventory_digest(tasks),
            "input_digests": {k: tb.task_evidence_digest(ctx.get(k)) for k in batch.recovery.input_keys},
            "accepted_output_digests": {first_id: tb.task_evidence_digest(old)},
            "pending_tasks": [last_id], "task_attempts": {first_id: 1, last_id: 1},
            "in_flight": {last_id: {"attempt": 1, "request_id": None}},
            "failure_history": {}, "recovery_request_ids": [], "recovery_attempted_tasks": [],
        },
    )


@pytest.mark.asyncio
async def test_operator_requires_current_session_and_build_owner(interrupted, mongo, monkeypatch):
    monkeypatch.setattr(recovery, "get_mongo_client", lambda: {recovery.SYSTEM_DATABASE: mongo})
    ctx = interrupted["context"]
    sessions = mongo[recovery.RuntimeCollections.CHAT_SESSIONS]
    await sessions.insert_one({
        "_id": "chat", "app_id": "app", "user_id": "owner", "workflow_name": "AppGenerator",
        "status": recovery.WorkflowStatus.IN_PROGRESS, "run_build_binding": ctx["run_build_binding"],
    })
    active = {"active_chat_id": "chat", "active_workflow_id": "AppGenerator"}
    await mongo.AppRegistryRecords.insert_one({
        "_id": "registry", "app_id": "target", "chat_app_id": "app", "owner_user_id": "owner",
        "lifecycle_state": "building", **active,
        "current_build_run": {"build_id": "build", "phase": "genesis", "status": "building", **active},
    })
    await recovery._check_owner(ctx, "app", "chat", "build")
    with pytest.raises(ValueError, match="chat no longer owns"):
        await recovery._check_owner({**ctx, "user_id": "other"}, "app", "chat", "build")
    for field, original in [
        ("owner_user_id", "owner"), ("current_build_run.active_chat_id", "chat"),
        ("current_build_run.build_id", "build"),
    ]:
        registry = mongo.AppRegistryRecords
        await registry.update_one({"_id": "registry"}, {"$set": {field: "other"}})
        with pytest.raises(ValueError, match="current build changed"):
            await recovery._check_owner(ctx, "app", "chat", "build")
        await registry.update_one({"_id": "registry"}, {"$set": {field: original}})
    await sessions.update_one({"_id": "chat"}, {"$set": {"status": recovery.WorkflowStatus.COMPLETED}})
    with pytest.raises(ValueError, match="chat no longer owns"):
        await recovery._check_owner(ctx, "app", "chat", "build")


@pytest.mark.asyncio
async def test_replacement_rejects_drift_without_dispatch(interrupted, monkeypatch):
    worker = AsyncMock(side_effect=AssertionError("unexpected provider invocation"))
    monkeypatch.setattr(tb.AG2TaskBatchRunner, "run", worker)
    context = interrupted["context"]
    saved = context["app_task_batch_results"] = _checkpoint(interrupted)
    meta = saved["_meta"]
    task = interrupted["task_id"]
    original = deepcopy(context)
    for target, field, value in [
        (interrupted, "channel_id", "other"),
        (interrupted, "task_id", "task_reports_models"),
        (meta, "pending_tasks", []),
        (meta, "in_flight", {}),
        (meta, "input_fingerprint", "another"),
        (meta, "recovery_request_ids", ["spent"]),
        (meta["task_attempts"], task, 2),
        (saved["task_reports_models"]["code_files"][0], "content", "replaced"),
        (context["app_build_plan"], "app_kind", "changed"),
        (interrupted, "submission", {"code_files": []}),
        (interrupted["submission"]["python_files"][0], "path", "foreign.py"),
        (interrupted["submission"]["python_files"][0], "content", "def broken(:"),
    ]:
        with monkeypatch.context() as change:
            change.setitem(target, field, value)
            with pytest.raises(ValueError):
                await tb.complete_interrupted_task(**interrupted)
        assert context == original
    worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_reviewed_replacement_advances_once_and_survives_reopen(interrupted, monkeypatch):
    store = MemoryKnowledgeStore()
    ctx, policy = interrupted["context"], interrupted["policy"]
    bridge = ContextVariablesBridge(ctx, authority_policy=policy)
    planner = _DeterministicAgent("AppPlanAgent", "plan")
    planner._mozaiks_context_bridge = bridge
    after = _DeterministicAgent("AdminRegistryAgent", "done")

    async def interrupt(name, packet):
        interrupted["channel_id"] = packet.channel_id
        with _workflow_tool_invocation(bridge, writer_id=TASK_BATCH_WRITER):
            bridge.set("app_task_batch_results", _checkpoint(interrupted))
        await checkpoint_agent_context()
        raise RuntimeError("worker was interrupted")

    request = AG2NetworkRunnerRequest(
        workflow_name="AppGenerator", chat_id="chat", app_id="app", knowledge_store=store,
        agents={"AppPlanAgent": planner, "AdminRegistryAgent": after}, initial_agent_name="AppPlanAgent",
        initial_message="build", transition_rules=[
            {"source_agent": "AppPlanAgent", "target_agent": "AdminRegistryAgent", "transition_type": "condition",
             "condition_type": "context_equals", "condition_key": "app_task_batch_status", "condition_value": "completed"},
            {"source_agent": "AdminRegistryAgent", "target_agent": "terminate", "transition_type": "after_turn"},
        ], context_variables=ctx, context_authority_policy=policy, agent_output_handler=interrupt, idle_timeout_seconds=5,
    )
    first = await AG2NetworkRunner().run(request)
    assert first.status is RunStatus.FAILED
    previous = first.context_variables["app_task_batch_results"]
    assert len(planner.ask_calls) == 1 and not after.ask_calls
    lease = AsyncMock()
    lease.__aenter__.return_value = SimpleNamespace(mode=recovery.ChatLockMode.REQUIRED)
    monkeypatch.setattr(recovery, "chat_execution_lease", lambda **kw: lease)
    monkeypatch.setattr(recovery, "MongoAG2KnowledgeStore", lambda **kw: store)
    monkeypatch.setattr(recovery, "_check_owner", AsyncMock())
    worker = AsyncMock(side_effect=AssertionError("unexpected agent"))
    monkeypatch.setattr(tb.AG2TaskBatchRunner, "run", worker)
    args = {key: interrupted[key] for key in ("app_id", "chat_id", "task_id", "submission")}
    review = await recovery.recover(build_id="build", **args)
    assert not review["committed"]
    with pytest.raises(ValueError, match="reviewed checkpoint"):
        await recovery.recover(build_id="build", approve="wrong", **args)
    committed = await recovery.recover(build_id="build", approve=review["approval"], **args)
    assert committed["committed"]
    with pytest.raises(ValueError, match="no interrupted planner"):
        await recovery.recover(build_id="build", approve=review["approval"], **args)
    hub = Hub(store, ttl_sweep_interval=0, expectation_sweep_interval=0)
    hub.register_adapter(WorkflowHistoryAdapter())
    try:
        await hub.hydrate()
        channel = first.channel_id
        state = hub.adapter_state(channel)
        results = state.context_vars["app_task_batch_results"]
        assert state.expected_next_speaker == hub.find_agent_id("AdminRegistryAgent")
        assert results["task_reports_models"] == previous["task_reports_models"]
        assert results["_meta"]["task_attempts"] == previous["_meta"]["task_attempts"]
        assert results["_meta"]["operator_resolution"]["previous_outcome"] == "unknown"
        assert results[args["task_id"]]["_ag2_task_lifecycle"]["status"] == "operator_supplied"
        assert results["_meta"]["status"] == "completed" and not results["_meta"]["in_flight"]
        wal = await hub.read_wal(channel)
        assert len(wal) == len(first.wal) + 1 and wal[-1].event_type == EV_PACKET
        worker.assert_not_awaited()
    finally:
        await hub.close()
    # A normal cold continuation must run the successor exactly once and never
    # replay the planner, even if the session mirror still has the earlier state.
    request.resume_existing_only = True
    request.initial_message = None
    request.agent_output_handler = None
    continued = await AG2NetworkRunner().run(request)
    assert continued.status is RunStatus.COMPLETED, continued.error
    assert len(planner.ask_calls) == 1 and len(after.ask_calls) == 1
    assert continued.context_variables["app_task_batch_results"] == results
    worker.assert_not_awaited()
