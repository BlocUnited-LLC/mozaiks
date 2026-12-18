"""Recovery reservations use AG2's persisted channel context and writer authority."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ag2.knowledge import MemoryKnowledgeStore
from ag2.network import EV_CONTEXT_SET, EV_PACKET, Hub

from mozaiksai.core.adapters.ag2_network_runner import (
    TASK_BATCH_RECOVERY_REQUIRED,
    AdmittedBatchDispatch,
    AG2NetworkRunner,
    AG2NetworkRunnerRequest,
    _resume_pending_agent_turns,
    checkpoint_agent_context,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge, _workflow_tool_invocation
from mozaiksai.core.workflow.context.authority import (
    TASK_BATCH_WRITER,
    build_context_authority_policy,
)
from tests.test_ag2_network_execution_alignment import _DeterministicAgent
from tests.test_task_batch_recovery import _config, _context, _request, _runner


@pytest.mark.asyncio
async def test_interrupted_admitted_batch_keeps_wal_and_cannot_repeat_workers_on_resume():
    store = MemoryKnowledgeStore()
    dispatches = []
    policy = build_context_authority_policy(
        workflow_name="VerifiedRetry", definitions={"results": {"type": "object", "source": "computed"}},
        task_batch_context_keys={"results"},
    )
    planner = _DeterministicAgent("Planner", "should not run")
    bridge = ContextVariablesBridge({}, authority_policy=policy)
    planner._mozaiks_context_bridge = bridge

    async def interrupted(channel):
        dispatches.append(channel)
        with _workflow_tool_invocation(bridge, writer_id=TASK_BATCH_WRITER):
            bridge.set("results", {"in_progress": "services"})
        await checkpoint_agent_context()
        raise asyncio.CancelledError

    def request(resume):
        return AG2NetworkRunnerRequest(
            workflow_name="VerifiedRetry", chat_id="chat", app_id="app", agents={"Planner": planner},
            initial_agent_name="Planner", initial_message=None if resume else "Continue",
            transition_rules=[{"source_agent": "Planner", "target_agent": "terminate", "transition_type": "after_turn"}],
            knowledge_store=store, resume_existing_only=resume, context_authority_policy=policy,
            admitted_batch=None if resume else AdmittedBatchDispatch("Planner", interrupted),
        )

    with pytest.raises(asyncio.CancelledError):
        await AG2NetworkRunner().run(request(False))
    result = await AG2NetworkRunner().run(request(True))
    assert result.status is RunStatus.FAILED and result.error == "interrupted_admitted_task_batch"
    assert dispatches == [result.channel_id] and not planner.ask_calls
    assert result.context_variables["results"] == {"in_progress": "services"}
    assert not any(event["event_type"] == EV_PACKET for event in result.wal)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_after_checkpoint", [False, True])
async def test_batch_checkpoint_survives_hub_reopen_without_advancing_failed_packet(fail_after_checkpoint):
    store = MemoryKnowledgeStore()
    planner = _DeterministicAgent("Planner", "planned")
    downstream = _DeterministicAgent("After", "done")
    policy = build_context_authority_policy(
        workflow_name="CheckpointTest", definitions={"batch_results": {"type": "object", "source": "computed"}},
        task_batch_context_keys={"batch_results"},
    )
    bridge = ContextVariablesBridge({}, authority_policy=policy)
    planner._mozaiks_context_bridge = bridge

    async def output_handler(agent_name, packet):
        if agent_name != "Planner":
            return
        with _workflow_tool_invocation(bridge, writer_id=TASK_BATCH_WRITER):
            bridge.set("batch_results", {"in_flight": {"services": {"attempt": 2}}})
        await checkpoint_agent_context()
        # The callback proceeds only after the existing Hub event is accepted.
        assert bridge.consume_context_updates() == {"set": {}, "delete": []}
        if fail_after_checkpoint:
            raise RuntimeError("interrupted batch correction")
        with _workflow_tool_invocation(bridge, writer_id=TASK_BATCH_WRITER):
            bridge.set("batch_results", {"in_flight": {}, "accepted": ["services"]})
        await checkpoint_agent_context()

    result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="CheckpointTest", chat_id="checkpoint-chat", app_id="checkpoint-app",
        agents={"Planner": planner, "After": downstream}, initial_agent_name="Planner", initial_message="Build",
        transition_rules=[
            {"source_agent": "Planner", "target_agent": "After", "transition_type": "after_turn"},
            {"source_agent": "After", "target_agent": "terminate", "transition_type": "after_turn"},
        ],
        agent_output_handler=output_handler, knowledge_store=store, context_authority_policy=policy,
        idle_timeout_seconds=10,
    ))
    assert result.status is (RunStatus.FAILED if fail_after_checkpoint else RunStatus.COMPLETED)
    assert bool(downstream.ask_calls) is not fail_after_checkpoint
    hub = await Hub.open(store, ttl_sweep_interval=0, expectation_sweep_interval=0)
    try:
        wal = await hub.read_wal(result.channel_id)
        checkpoints = [event for event in wal if event.event_type == EV_CONTEXT_SET]
        assert checkpoints[0].event_data["set"]["batch_results"]["in_flight"]["services"]["attempt"] == 2
        assert all(event.audience == [] for event in checkpoints)
        if fail_after_checkpoint:
            assert len(checkpoints) == 1
            assert not any(event.event_type == EV_PACKET for event in wal)
        else:
            assert len(checkpoints) == 2
            assert checkpoints[-1].event_data["set"]["batch_results"]["accepted"] == ["services"]
    finally:
        await hub.close()


@pytest.mark.asyncio
async def test_checkpoint_is_unavailable_outside_an_active_packet_hook():
    with pytest.raises(RuntimeError, match="no active AG2 packet"):
        await checkpoint_agent_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_parent_without_packet_cannot_repeat_planning_or_workers(monkeypatch, completed):
    from mozaiksai.core.workflow.task_batches import execute_task_batches_for_trigger

    store, checkpoints, config = MemoryKnowledgeStore(), [], _config()
    _, counts = _runner(monkeypatch, checkpoints)
    task_keys = {"results", "status", "recovery_request", "recovery_result", "recovery_status"}
    policy = build_context_authority_policy(
        workflow_name="RecoveryTest", task_batch_context_keys=task_keys,
        definitions={
            **{key: {"type": "object", "source": "computed"} for key in task_keys},
            "bundle_repair_attempt_count": {
                "type": "integer", "source": "computed",
                "authority_class": "closed_writer_quality_state", "writer_ids": ["deterministic_tool"],
            },
        },
    )
    stale = {}

    def request(*, resumed=False):
        bridge = ContextVariablesBridge(deepcopy(stale) if resumed else _context(), authority_policy=policy)
        planner = _DeterministicAgent("Plan", "plan")
        planner._mozaiks_context_bridge = bridge

        async def checkpoint(updates):
            checkpoints.append(deepcopy(updates))
            with _workflow_tool_invocation(bridge, writer_id=TASK_BATCH_WRITER):
                for key, value in updates.items():
                    bridge.set(key, value)
            await checkpoint_agent_context()

        async def dispatch(context, trigger, channel_id):
            await execute_task_batches_for_trigger(
                workflow_name="RecoveryTest", trigger_agent=trigger,
                batches_config=config, agents={name: object() for name in (
                    "ModelAgent", "ServiceAgent", "PageAgent", "OtherAgent",
                )}, context_variables=context, fresh_agents_per_task=False,
                checkpoint=checkpoint, chat_id="chat", app_id="app", parent_channel_id=channel_id,
            )

        async def output_handler(agent_name, packet):
            context = bridge.snapshot()
            await dispatch(context, "Plan", packet.channel_id)
            _request(context)
            stale.update(deepcopy(context))
            stale["bundle_repair_attempt_count"] = 0
            if completed:
                await dispatch(context, "Validate", packet.channel_id)
            else:
                context["results"]["_meta"]["in_flight"]["services"] = {"attempt": 2}
                await checkpoint({"results": context["results"], "recovery_request": context["recovery_request"]})
            with _workflow_tool_invocation(bridge):
                bridge.set("bundle_repair_attempt_count", 2)
            await checkpoint_agent_context()
            raise RuntimeError("process lost before planner packet")

        return AG2NetworkRunnerRequest(
            workflow_name="RecoveryTest", chat_id="chat", app_id="app", agents={"Plan": planner},
            initial_agent_name="Plan", initial_message=None if resumed else "Build",
            transition_rules=[{"source_agent": "Plan", "target_agent": "terminate", "transition_type": "after_turn"}],
            context_variables=deepcopy(stale) if resumed else _context(),
            knowledge_store=store, context_authority_policy=policy, agent_output_handler=output_handler,
            resume_existing_only=resumed, idle_timeout_seconds=3,
        )

    first = await AG2NetworkRunner().run(request())
    assert first.status is RunStatus.FAILED
    before = counts.copy()
    assert counts["services"] == (2 if completed else 1)
    for message in (None, "Please continue"):
        attempt = request(resumed=True)
        attempt.initial_message = message
        resumed = await AG2NetworkRunner().run(attempt)
        assert resumed.status is RunStatus.PAUSED
        assert resumed.close_reason == TASK_BATCH_RECOVERY_REQUIRED
        assert resumed.input_accepted is False and resumed.live_run is None
        assert resumed.channel_id == first.channel_id
        assert resumed.wal == first.wal
        assert resumed.context_variables["bundle_repair_attempt_count"] == 2
        meta = resumed.context_variables["results"]["_meta"]
        if completed:
            assert meta["status"] == "completed" and not meta["in_flight"]
        else:
            assert meta["in_flight"]["services"]["attempt"] == 2
        assert not attempt.agents["Plan"].ask_calls
        assert counts == before

    await _check_recovery_pause(monkeypatch, request(resumed=True))
    assert counts == before


async def _check_recovery_pause(monkeypatch, attempt):
    from mozaiksai.core.adapters import ag2_orchestration
    from mozaiksai.core.transport import workflow_bridge
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.core.workflow import orchestration_patterns

    persistence = SimpleNamespace(
        chat_has_resumable_run=AsyncMock(return_value=True), append_run_user_message=AsyncMock(),
        assert_chat_resumable=AsyncMock(return_value=None), get_or_assign_cache_seed=AsyncMock(return_value=None),
        load_run_events=AsyncMock(return_value=[{}]), fetch_chat_session_extra_context=AsyncMock(return_value={}),
        mark_chat_completed=AsyncMock(), mark_chat_failed=AsyncMock(), persist_context_variables=AsyncMock(),
    )
    transport = SimpleTransport()
    broadcast = AsyncMock()
    monkeypatch.setattr(transport, "_broadcast_to_websockets", broadcast)
    monkeypatch.setattr(SimpleTransport, "get_instance", AsyncMock(return_value=transport))
    monkeypatch.setattr(orchestration_patterns, "AG2PersistenceManager", lambda: persistence)
    monkeypatch.setattr(orchestration_patterns, "_load_workflow_config", lambda name: {
        "config": {"transition_graph": {"transition_rules": attempt.transition_rules}},
        "initial_agent_name": "Plan", "max_turns": 5, "workflow_startup_mode": "AgentDriven",
    })

    result = await orchestration_patterns.run_workflow_orchestration(
        workflow_name=attempt.workflow_name, chat_id=attempt.chat_id, app_id=attempt.app_id, user_id="owner",
        resume_existing_only=True, knowledge_store=attempt.knowledge_store,
        agents_factory=AsyncMock(return_value=attempt.agents), context_factory=dict,
    )
    assert result["run_status"] == "paused" and result["ag2_close_reason"] == TASK_BATCH_RECOVERY_REQUIRED
    assert not (result["awaiting_user_input"] or result["run_completed"] or result["failed"])
    broadcast.assert_awaited_once()
    event = broadcast.await_args.args[0]
    assert event["type"] == "chat.error"
    assert event["data"]["error_code"] == "TASK_BATCH_RECOVERY_REQUIRED"
    assert "checkpoint" in event["data"]["message"]
    assert not attempt.agents["Plan"].ask_calls
    persistence.mark_chat_completed.assert_not_awaited()
    persistence.mark_chat_failed.assert_not_awaited()
    persistence.persist_context_variables.assert_not_awaited()

    # Enter through the real cold-input bridge and typed adapter. The refused
    # message must never be acknowledged, appended or advertised for retry.
    broadcast.reset_mock()
    admitted = AsyncMock()
    adapter = ag2_orchestration.AG2OrchestrationAdapter()
    monkeypatch.setattr(ag2_orchestration, "get_ag2_adapter", lambda: adapter)
    monkeypatch.setattr(adapter, "_with_network_store", lambda *args: {
        "knowledge_store": attempt.knowledge_store,
        "agents_factory": AsyncMock(return_value=attempt.agents), "context_factory": dict,
    })
    monkeypatch.setattr(workflow_bridge, "get_workflow_lifecycle_hooks", lambda name: {})
    monkeypatch.setattr(workflow_bridge, "chat_execution_lease", lambda **kwargs: nullcontext())
    monkeypatch.setattr(transport, "_get_or_create_persistence_manager", lambda: persistence)
    refused = await transport.handle_user_input_from_api(
        workflow_name=attempt.workflow_name, chat_id=attempt.chat_id, app_id=attempt.app_id,
        user_id="owner", message="Please continue", on_input_admitted=admitted,
    )
    assert refused["status"] == "error" and refused["run_status"] == "paused"
    assert refused["outcome_announced"] and refused["input_accepted"] is False
    assert refused["error_code"] == event["data"]["error_code"]
    assert refused["message"] == event["data"]["message"]
    broadcast.assert_awaited_once()
    assert broadcast.await_args.args[0]["type"] == "chat.error"
    admitted.assert_not_awaited()
    persistence.append_run_user_message.assert_not_awaited()
    assert transport.get_live_ag2_workflow_run(attempt.chat_id) is None
    assert not attempt.agents["Plan"].ask_calls


@pytest.mark.asyncio
async def test_saved_batch_does_not_block_a_later_pending_turn_by_the_same_speaker():
    store = MemoryKnowledgeStore()

    def request(resume):
        planner = _DeterministicAgent("Plan", "plan")
        bridge = ContextVariablesBridge({})
        planner._mozaiks_context_bridge = bridge

        async def output_handler(agent_name, packet):
            if resume:
                bridge.set("advance", False)
                return
            if bridge.snapshot().get("advance"):
                raise RuntimeError("interrupted on a different turn")
            with _workflow_tool_invocation(bridge, writer_id=TASK_BATCH_WRITER):
                bridge.set("results", {"_meta": {
                    "evidence_version": 1, "parent_channel_id": packet.channel_id,
                    "result_context_key": "results", "batch_id": "build", "status": "completed",
                }})
            await checkpoint_agent_context()
            bridge.set("advance", True)

        return AG2NetworkRunnerRequest(
            workflow_name="LaterTurn", chat_id="chat", app_id="app", agents={"Plan": planner},
            initial_agent_name="Plan", initial_message=None if resume else "Build",
            transition_rules=[
                {"source_agent": "Plan", "target_agent": "Plan", "transition_type": "condition",
                 "condition_type": "context_equals", "condition_key": "advance", "condition_value": True},
                {"source_agent": "Plan", "target_agent": "terminate", "transition_type": "after_turn"},
            ],
            knowledge_store=store, agent_output_handler=output_handler, resume_existing_only=resume, idle_timeout_seconds=3,
        )

    first = request(False)
    assert (await AG2NetworkRunner().run(first)).status is RunStatus.FAILED
    assert len(first.agents["Plan"].ask_calls) == 2
    second = request(True)
    result = await AG2NetworkRunner().run(second)
    assert result.status is RunStatus.COMPLETED, result.error
    assert len(second.agents["Plan"].ask_calls) == 1


@pytest.mark.asyncio
async def test_empty_hub_context_removes_stale_seed_and_pending_mutations():
    bridge = ContextVariablesBridge({"results": {"stale": True}, "bundle_repair_attempt_count": 0})
    bridge.set("pending", "uncommitted")
    agent = _DeterministicAgent("Check", "done")
    agent._mozaiks_context_bridge = bridge

    async def output_handler(agent_name, packet):
        assert bridge.snapshot() == {}
        assert bridge.consume_context_updates() == {"set": {}, "delete": []}

    result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="EmptyHydration", chat_id="chat", app_id="app", agents={"Check": agent},
        initial_agent_name="Check", initial_message="Check", context_variables={},
        transition_rules=[{"source_agent": "Check", "target_agent": "terminate", "transition_type": "after_turn"}],
        agent_output_handler=output_handler, idle_timeout_seconds=3,
    ))
    assert result.status is RunStatus.COMPLETED, result.error


@pytest.mark.asyncio
async def test_interrupted_artifact_worker_cannot_replay_before_validation():
    store = MemoryKnowledgeStore()

    class InterruptedWorker(_DeterministicAgent):
        async def ask(self, *msg, **kwargs):
            await super().ask(*msg, **kwargs)
            raise RuntimeError("process lost during worker execution")

    def request(worker, *, resumed=False):
        worker._mozaiks_pending_turn_replay = "block"
        return AG2NetworkRunnerRequest(
            workflow_name="ArtifactRepair", chat_id="chat", app_id="app", agents={"ServiceAgent": worker},
            initial_agent_name="ServiceAgent", initial_message=None if resumed else "Repair",
            context_variables={"accepted_output": {"schemas.py": "preserved"}, "repair_status": "selected"},
            transition_rules=[{"source_agent": "ServiceAgent", "target_agent": "terminate", "transition_type": "after_turn"}],
            knowledge_store=store, resume_existing_only=resumed, idle_timeout_seconds=3,
        )

    first_worker = InterruptedWorker("ServiceAgent", "unused")
    failed = await AG2NetworkRunner().run(request(first_worker))
    assert failed.status is RunStatus.FAILED
    assert len(first_worker.ask_calls) == 1
    for _ in range(2):
        worker = _DeterministicAgent("ServiceAgent", "must not execute")
        blocked = await AG2NetworkRunner().run(request(worker, resumed=True))
        assert blocked.status is RunStatus.FAILED
        assert blocked.channel_id == failed.channel_id
        assert "ag2_pending_turn_replay_blocked" in blocked.error
        assert "ServiceAgent" in blocked.error and failed.channel_id in blocked.error
        assert blocked.context_variables["accepted_output"] == {"schemas.py": "preserved"}
        assert blocked.context_variables["repair_status"] == "selected"
        assert not worker.ask_calls


@pytest.mark.asyncio
async def test_pending_replay_preflights_blocked_worker_before_any_allowed_turn():
    calls = []

    class Client:
        def __init__(self, name, policy):
            self.agent_id = name
            self.agent = SimpleNamespace(_mozaiks_pending_turn_replay=policy)

        async def resume_pending_turns(self):
            calls.append(self.agent_id)
            return 1

    class PendingHub:
        async def pending_turns_for(self, agent_id):
            return [SimpleNamespace(channel_id="channel")]

    with pytest.raises(RuntimeError, match="ag2_pending_turn_replay_blocked"):
        await _resume_pending_agent_turns(
            hub=PendingHub(), channel_id="channel", workflow_name="Test", chat_id="chat",
            agent_clients={"Allowed": Client("Allowed", "allow"), "Blocked": Client("Blocked", "allow")},
            pending_turn_replay={"Allowed": "allow", "Blocked": "block"},
        )
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [None, False, [], "unknown"])
async def test_invalid_pending_replay_policy_fails_before_worker_execution(policy):
    agent = _DeterministicAgent("Worker", "unused")
    agent._mozaiks_pending_turn_replay = policy
    result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="InvalidReplay", chat_id="chat", app_id="app", agents={"Worker": agent},
        initial_agent_name="Worker", initial_message="Start",
        transition_rules=[{"source_agent": "Worker", "target_agent": "terminate", "transition_type": "after_turn"}],
    ))
    assert result.status is RunStatus.FAILED
    assert "invalid pending_turn_replay" in result.error
    assert not agent.ask_calls


@pytest.mark.asyncio
async def test_factory_preserves_pending_replay_policy_for_remote_agents(monkeypatch):
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.agents import tools as agent_tools

    config = {"agents": [{"name": "RemoteWorker", "structured_outputs_required": False,
                          "system_message": "Repair", "pending_turn_replay": "block"}]}
    manager = SimpleNamespace(get_config=lambda name: config, get_auto_tool_agents=lambda name: set())
    remote = SimpleNamespace()
    monkeypatch.setattr(factory, "workflow_manager", manager)
    monkeypatch.setattr(factory, "load_a2a_agent_specs", lambda config: {"RemoteWorker": object()})
    monkeypatch.setattr(factory, "create_a2a_remote_agent", lambda *args, **kwargs: remote)
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda name: {})
    monkeypatch.setattr(agent_tools, "load_agent_tool_functions", lambda name: {})
    agents = await factory.create_agents("RemoteRepair", context_variables={})
    assert agents["RemoteWorker"] is remote
    assert remote._mozaiks_pending_turn_replay == "block"
