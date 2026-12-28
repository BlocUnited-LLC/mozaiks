from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from ag2 import Agent
from ag2.events.input_events import TextInput
from ag2.knowledge import MemoryKnowledgeStore
from ag2.network import (
    EV_CHANNEL_CLOSED,
    EV_CONTEXT_SET,
    EV_PACKET,
    EV_TEXT,
    AgentTarget,
    FromSpeaker,
    Hub,
    HubClient,
    LocalLink,
    Passport,
    Resume,
    TerminateTarget,
    Transition,
    TransitionGraph,
)
from ag2.network.policies import CHANNEL_STATE_DEP
from pydantic import BaseModel

import mozaiksai.core.transport.simple_transport as simple_transport_module
import mozaiksai.core.workflow.orchestration_patterns as orchestration_patterns_module
import mozaiksai.core.workflow.outputs.structured as structured_outputs_module
import mozaiksai.core.workflow.task_batches as task_batches_module
import mozaiksai.core.workflow.workflow_manager as workflow_manager_module
from mozaiksai.core.adapters.ag2_network_runner import (
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    AG2NetworkRunner,
    AG2NetworkRunnerRequest,
    _closed_reason_from_wal,
    _json_safe_dict,
    _require_current_build_context,
    _resume_pending_agent_turns,
    model_change_checkpoint,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
from mozaiksai.core.session.build_context import load_trusted_build_context
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.adapter import create_context_container
from mozaiksai.core.workflow.context.authority import (
    ContextAuthorityError,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.execution.network_graph import (
    compile_transition_rules_to_graph,
    resolve_next_agent,
)
from mozaiksai.core.workflow.orchestration_patterns import run_workflow_orchestration
from mozaiksai.core.workflow.task_batches import parse_task_batches_config


def test_channel_context_projects_large_source_bundle_to_artifact_reference() -> None:
    projected = _json_safe_dict(
        {
            "source_context_bundle": {"file_contents": {"repo.py": "x" * 300_000}},
            "source_context_artifact_version_id": "artifact_source_1",
        }
    )

    assert projected["source_context_bundle"] is None
    assert projected["source_context_artifact_version_id"] == "artifact_source_1"


def _registered_projection(tmp_path, monkeypatch, capability_id="registered"):
    context_path = tmp_path / "build_context" / "registered" / "context.yaml"
    context_path.parent.mkdir(parents=True, exist_ok=True)
    context_path.write_text(json.dumps({
        "context_id": "registered", "assets": [], "pack": {"id": capability_id, "version": "1.0.0"},
        "applies_to_workflows": ["ProjectionFlow", "ProjectionResume"],
        "projections": {"context_variables": {"capability_packs": {"from": "capability_packs"}}},
    }), encoding="utf-8")
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(context_path.parent.parent))


@pytest.mark.parametrize("saved", [
    {}, {"capability_packs": None}, {"capability_packs": [{"id": "untrusted"}]},
])
def test_channel_requires_fresh_build_context_before_restoring_saved_authority(saved, tmp_path, monkeypatch):
    _registered_projection(tmp_path, monkeypatch)
    policy = build_context_authority_policy(workflow_name="ProjectionFlow", definitions={
        "capability_packs": {"type": "array", "source": {"type": "build_context"}},
    })
    with pytest.raises(ContextAuthorityError, match="stale_build_context.*key=capability_packs"):
        _require_current_build_context(
            saved=saved, policy=policy,
        )


def test_channel_build_context_check_preserves_unrelated_workflow_state(tmp_path, monkeypatch):
    _registered_projection(tmp_path, monkeypatch)
    policy = build_context_authority_policy(workflow_name="ProjectionFlow", definitions={
        "capability_packs": {"type": "array", "source": {"type": "build_context"}},
    })
    _require_current_build_context(
        saved={**load_trusted_build_context(policy), "summary": "saved"},
        policy=policy,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("current_id", ["registered", "changed"])
async def test_durable_resume_revalidates_build_context_before_pending_turn_execution(current_id, tmp_path, monkeypatch):
    _registered_projection(tmp_path, monkeypatch)
    store = MemoryKnowledgeStore()
    policy = build_context_authority_policy(workflow_name="ProjectionResume", definitions={
        "capability_packs": {"type": "array", "source": {"type": "build_context"}},
    })

    class InterruptedPlanner(_DeterministicAgent):
        async def ask(self, *msg, **kwargs):
            raise RuntimeError("interrupted before reply")

    def request(agent):
        return AG2NetworkRunnerRequest(
            workflow_name="ProjectionResume", chat_id="projection-resume", app_id="app",
            agents={"Planner": agent}, initial_agent_name="Planner", initial_message="Start",
            transition_rules=[{
                "source_agent": "Planner", "target_agent": "terminate", "transition_type": "after_turn",
            }],
            knowledge_store=store, idle_timeout_seconds=3.0,
            context_authority_policy=policy,
            context_variables=load_trusted_build_context(policy),
        )

    first = await AG2NetworkRunner().run(request(InterruptedPlanner("Planner", "unused")))
    assert first.status is RunStatus.FAILED
    assert first.channel_id
    _registered_projection(tmp_path, monkeypatch, current_id)
    planner = _DeterministicAgent("Planner", "Recovered")
    resumed = await AG2NetworkRunner().run(request(planner))
    if current_id == "registered":
        assert resumed.status is RunStatus.COMPLETED, resumed.error
        assert planner.ask_calls
        assert resumed.context_variables["capability_packs"][0]["id"] == "registered"
    else:
        assert resumed.status is RunStatus.FAILED
        assert "stale_build_context" in (resumed.error or "")
        assert not planner.ask_calls


@pytest.mark.anyio
async def test_live_resume_rejects_build_context_changed_while_paused(tmp_path, monkeypatch):
    _registered_projection(tmp_path, monkeypatch)
    policy = build_context_authority_policy(workflow_name="ProjectionResume", definitions={
        "capability_packs": {"type": "array", "source": {"type": "build_context"}},
    })
    worker = _DeterministicAgent("Worker", "Must not execute")
    result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="ProjectionResume", chat_id="projection-live", app_id="app",
        agents={"Planner": _DeterministicAgent("Planner", "Approve"), "Worker": worker},
        initial_agent_name="Planner", initial_message="Start", idle_timeout_seconds=3.0,
        context_authority_policy=policy, context_variables=load_trusted_build_context(policy),
        transition_rules=[
            {"source_agent": "Planner", "target_agent": "user", "transition_type": "after_turn"},
            {"source_agent": "user", "target_agent": "Worker", "transition_type": "after_turn"},
            {"source_agent": "Worker", "target_agent": "terminate", "transition_type": "after_turn"},
        ],
    ))
    assert result.status is RunStatus.PAUSED
    _registered_projection(tmp_path, monkeypatch, "changed")
    try:
        resumed = await result.live_run.continue_with_user_message("Approved")
        assert resumed.status is RunStatus.FAILED
        assert resumed.error == "ag2_network_stale_build_context"
        assert resumed.input_accepted is False
        assert not worker.ask_calls
    finally:
        await result.live_run.close()


@pytest.fixture(autouse=True)
def _isolated_runtime_platform_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    # These execution tests use synthetic sessions, not Studio build bindings.
    registry = PlatformHookRegistry()
    monkeypatch.setattr(orchestration_patterns_module, "get_platform_hooks", lambda: registry)


class _Reply:
    def __init__(self, body: str) -> None:
        self.body = body


@pytest.mark.anyio
async def test_resume_pending_agent_turns_does_not_replay_new_live_turns() -> None:
    expected = "PlannerAgent"

    class _Client:
        def __init__(self, agent_id: str, replayed: int) -> None:
            self.agent_id = agent_id
            self.replayed = replayed
            self.calls = 0

        async def resume_pending_turns(self) -> int:
            nonlocal expected
            self.calls += 1
            expected = "WorkerAgent"
            return self.replayed

    class _Hub:
        async def pending_turns_for(self, agent_id):
            return [SimpleNamespace(channel_id="channel")] if agent_id == expected else []

    planner = _Client("PlannerAgent", 1)
    worker = _Client("WorkerAgent", 1)

    total = await _resume_pending_agent_turns(
        hub=_Hub(), channel_id="channel",
        agent_clients={"PlannerAgent": planner, "WorkerAgent": worker},
        workflow_name="DurableResumeSmoke",
        chat_id="chat-durable-resume",
    )

    assert total == 1
    assert planner.calls == 1
    assert worker.calls == 0


def test_pending_turn_recovery_detects_a_closed_channel() -> None:
    wal = [
        SimpleNamespace(event_type=EV_PACKET, event_data={}),
        SimpleNamespace(
            event_type=EV_CHANNEL_CLOSED,
            event_data={"reason": "workflow_complete"},
        ),
    ]

    assert _closed_reason_from_wal(wal) == (True, "workflow_complete")


@pytest.mark.anyio
async def test_recovered_turn_settles_before_a_new_user_message_is_sent() -> None:
    store = MemoryKnowledgeStore()
    rules = [
        {"source_agent": "Planner", "target_agent": "Worker", "transition_type": "after_turn"},
        {"source_agent": "Worker", "target_agent": "user", "transition_type": "after_turn"},
        {"source_agent": "user", "target_agent": "terminate", "transition_type": "after_turn"},
    ]

    class PendingPlanner(_DeterministicAgent):
        async def ask(self, *msg, **kwargs):
            raise RuntimeError("process lost before the reply")

    class SlowWorker(_DeterministicAgent):
        async def ask(self, *msg, **kwargs):
            await asyncio.sleep(0.03)
            return await super().ask(*msg, **kwargs)

    def request(agents, message):
        return AG2NetworkRunnerRequest(
            workflow_name="RecoverPendingSmoke", chat_id="chat-recovered", app_id="app-recovered",
            agents=agents, transition_rules=rules, initial_agent_name="Planner",
            initial_message=message, knowledge_store=store, idle_timeout_seconds=3.0,
        )

    failed = await AG2NetworkRunner().run(request({
        "Planner": PendingPlanner("Planner", "unused"),
        "Worker": _DeterministicAgent("Worker", "unused"),
    }, "Start"))
    assert failed.status is RunStatus.FAILED
    assert await model_change_checkpoint(store, "RecoverPendingSmoke") == "busy"
    planner = _DeterministicAgent("Planner", "Recovered plan")
    worker = SlowWorker("Worker", "Ready for approval")
    rejected = await AG2NetworkRunner().run(replace(
        request({"Planner": planner, "Worker": worker}, None), resume_existing_only=True, rebind_model=True,
    ))
    assert rejected.status is RunStatus.FAILED
    assert not planner.ask_calls
    assert not worker.ask_calls
    recovered = await AG2NetworkRunner().run(request({"Planner": planner, "Worker": worker}, "Approve"))
    try:
        assert recovered.status is RunStatus.COMPLETED, recovered.error
        assert recovered.channel_id == failed.channel_id
        assert len(planner.ask_calls) == 1
        assert len(worker.ask_calls) == 1
    finally:
        if recovered.live_run is not None:
            await recovered.live_run.close()


@pytest.mark.anyio
async def test_new_clients_take_over_same_idle_channel_without_replaying_a_turn():
    store = MemoryKnowledgeStore()
    assert await model_change_checkpoint(store, "SelectModel") == "new"
    prompt = _DeterministicAgent("Prompt", "Which group?")
    request = AG2NetworkRunnerRequest(
        workflow_name="SelectModel", chat_id="chat-model", app_id="app-model", knowledge_store=store,
        initial_agent_name="Prompt", initial_message="Compare cohorts", idle_timeout_seconds=4.0,
        agents={"Prompt": prompt, "Answer": _DeterministicAgent("Answer", "old model")},
        transition_rules=[
            {"source_agent": "Prompt", "target_agent": "user", "transition_type": "after_turn"},
            {"source_agent": "user", "target_agent": "Answer", "transition_type": "after_turn"},
            {"source_agent": "Answer", "target_agent": "terminate", "transition_type": "after_turn"},
        ],
    )
    original = await AG2NetworkRunner().run(request)
    try:
        assert original.status is RunStatus.PAUSED
        assert await original.live_run.can_rebind_model()
        assert await model_change_checkpoint(store, "SelectModel") == "idle"
        assert await model_change_checkpoint(store, "OtherWorkflow") == "busy"
    finally:
        await original.live_run.close()
    alternate = _DeterministicAgent("Answer", "alternate result")
    replacement = await AG2NetworkRunner().run(replace(
        request, initial_message=None, resume_existing_only=True, rebind_model=True,
        agents={"Prompt": prompt, "Answer": alternate},
    ))
    try:
        assert replacement.channel_id == original.channel_id
        assert replacement.status is RunStatus.PAUSED
        assert len(prompt.ask_calls) == 1
        assert not alternate.ask_calls
        reply = await replacement.live_run.continue_with_user_message("Managers")
        assert reply.status is RunStatus.COMPLETED
        assert len(alternate.ask_calls) == 1
        assert len(prompt.ask_calls) == 1
    finally:
        await replacement.live_run.close()


@pytest.mark.anyio
@pytest.mark.parametrize("message", [None, "Continue"])
async def test_rejected_reconnect_context_closes_the_new_hub(monkeypatch, message) -> None:
    closed = []
    original_close = Hub.close

    async def observe_close(hub):
        closed.append(hub)
        await original_close(hub)

    monkeypatch.setattr(Hub, "close", observe_close)
    store = MemoryKnowledgeStore()

    def request(initial_message, updates=None):
        return AG2NetworkRunnerRequest(
            workflow_name="RejectedResumeSmoke", chat_id="chat-rejected", app_id="app-rejected",
            agents={"Worker": _DeterministicAgent("Worker", "Review")},
            transition_rules=[
                {"source_agent": "Worker", "target_agent": "user", "transition_type": "after_turn"},
                {"source_agent": "user", "target_agent": "terminate", "transition_type": "after_turn"},
            ],
            initial_agent_name="Worker", initial_message=initial_message,
            knowledge_store=store, resume_context_updates=updates, idle_timeout_seconds=3.0,
            context_authority_policy=build_context_authority_policy(
                workflow_name="RejectedResumeSmoke", definitions={}, transition_rules=[],
            ),
        )

    paused = await AG2NetworkRunner().run(request("Start"))
    assert paused.status is RunStatus.PAUSED
    await paused.live_run.close()
    assert len(closed) == 1
    rejected = await AG2NetworkRunner().run(request(message, {"app_id": "foreign-app"}))
    try:
        assert rejected.status is RunStatus.FAILED
        assert rejected.live_run is None
        assert len(closed) == 2
    finally:
        if rejected.live_run is not None:
            await rejected.live_run.close()


class _DeterministicAgent(Agent):
    def __init__(self, name: str, body: str) -> None:
        super().__init__(name, prompt=f"{name} deterministic test agent")
        self._body = body
        self.ask_calls: list[dict[str, Any]] = []

    async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:  # type: ignore[override]
        self.ask_calls.append({"msg": msg, "kwargs": kwargs})
        return _Reply(self._body)


class _OwnedHTTPClientProbe:
    _mozaiks_ag2_session_owned = True

    def __init__(self) -> None:
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


def _request_with_owned_http_client(agent: Agent, client: _OwnedHTTPClientProbe, *, pause: bool = False):
    agent.config = SimpleNamespace(http_client=client)
    return AG2NetworkRunnerRequest(
        workflow_name="OwnedGeminiHTTP",
        chat_id=f"owned-gemini-{id(agent)}",
        app_id="app",
        agents={"Planner": agent},
        initial_agent_name="Planner",
        initial_message="Start",
        transition_rules=[{
            "source_agent": "Planner",
            "target_agent": "user" if pause else "terminate",
            "transition_type": "after_turn",
        }],
        knowledge_store=MemoryKnowledgeStore(),
        idle_timeout_seconds=3.0,
    )


@pytest.mark.anyio
async def test_runner_closes_owned_gemini_clients_on_completion_and_failure() -> None:
    completed_client = _OwnedHTTPClientProbe()
    completed = await AG2NetworkRunner().run(_request_with_owned_http_client(
        _DeterministicAgent("Planner", "Complete."), completed_client,
    ))
    assert completed.status is RunStatus.COMPLETED
    assert completed_client.close_calls == 1

    class FailingAgent(_DeterministicAgent):
        async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:
            raise RuntimeError("expected provider failure")

    failed_client = _OwnedHTTPClientProbe()
    failed = await AG2NetworkRunner().run(_request_with_owned_http_client(
        FailingAgent("Planner", "unused"), failed_client,
    ))
    assert failed.status is RunStatus.FAILED
    assert failed_client.close_calls == 1


@pytest.mark.anyio
async def test_runner_keeps_owned_gemini_client_until_paused_live_session_closes() -> None:
    client = _OwnedHTTPClientProbe()
    paused = await AG2NetworkRunner().run(_request_with_owned_http_client(
        _DeterministicAgent("Planner", "Waiting."), client, pause=True,
    ))
    assert paused.status is RunStatus.PAUSED
    assert client.close_calls == 0

    await paused.live_run.close()
    assert client.close_calls == 1


@pytest.mark.anyio
async def test_runner_closes_owned_gemini_client_when_cancelled() -> None:
    started = asyncio.Event()

    class WaitingAgent(_DeterministicAgent):
        async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:
            started.set()
            await asyncio.Event().wait()
            return _Reply("unreachable")

    client = _OwnedHTTPClientProbe()
    task = asyncio.create_task(AG2NetworkRunner().run(_request_with_owned_http_client(
        WaitingAgent("Planner", "unused"), client,
    )))
    await asyncio.wait_for(started.wait(), timeout=3.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.close_calls == 1


@pytest.mark.anyio
async def test_live_run_closes_owned_gemini_clients_when_continuation_is_cancelled() -> None:
    worker_started = asyncio.Event()

    class WaitingWorker(_DeterministicAgent):
        async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:
            worker_started.set()
            await asyncio.Event().wait()
            return _Reply("unreachable")

    planner_client = _OwnedHTTPClientProbe()
    worker_client = _OwnedHTTPClientProbe()
    planner = _DeterministicAgent("Planner", "Waiting for approval.")
    worker = WaitingWorker("Worker", "unused")
    planner.config = SimpleNamespace(http_client=planner_client)
    worker.config = SimpleNamespace(http_client=worker_client)
    paused = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="OwnedGeminiLiveCancel",
        chat_id="owned-gemini-live-cancel",
        app_id="app",
        agents={"Planner": planner, "Worker": worker},
        initial_agent_name="Planner",
        initial_message="Start",
        transition_rules=[
            {"source_agent": "Planner", "target_agent": "user", "transition_type": "after_turn"},
            {"source_agent": "user", "target_agent": "Worker", "transition_type": "after_turn"},
            {"source_agent": "Worker", "target_agent": "terminate", "transition_type": "after_turn"},
        ],
        knowledge_store=MemoryKnowledgeStore(),
        idle_timeout_seconds=3.0,
    ))
    assert paused.status is RunStatus.PAUSED
    assert planner_client.close_calls == worker_client.close_calls == 0

    continuation = asyncio.create_task(paused.live_run.continue_with_user_message("Approved"))
    await asyncio.wait_for(worker_started.wait(), timeout=3.0)
    continuation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await continuation
    assert planner_client.close_calls == worker_client.close_calls == 1


class _PlannerOutput(BaseModel):
    plan_ready: bool


class _WorkerOutput(BaseModel):
    worker_done: bool


class _ConceptBlueprintLite(BaseModel):
    app_name: str


class _ContextMutatingAgent(_DeterministicAgent):
    def __init__(self, name: str, body: str, updates: dict[str, Any]) -> None:
        super().__init__(name, body)
        self._updates = updates

    async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:  # type: ignore[override]
        bridge = self._mozaiks_context_bridge
        for key, value in self._updates.items():
            bridge.set(key, value)
        return await super().ask(*msg, **kwargs)


class _ContextOperationAgent(_DeterministicAgent):
    def __init__(
        self,
        name: str,
        body: str,
        operations: list[tuple[str, str, Any]],
    ) -> None:
        super().__init__(name, body)
        self._operations = operations

    async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:  # type: ignore[override]
        bridge = self._mozaiks_context_bridge
        for operation, key, value in self._operations:
            if operation == "set":
                bridge.set(key, value)
            elif operation == "delete":
                bridge.delete(key)
            else:
                raise AssertionError(f"unknown context operation {operation!r}")
        return await super().ask(*msg, **kwargs)


class _ProjectionTransport:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def send_event_to_ui(self, event: dict[str, Any], chat_id: str) -> None:
        self.events.append({"chat_id": chat_id, "event": event})


class _ProjectionPersistence:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def append_run_assistant_message(self, **kwargs: Any) -> None:
        self.messages.append(dict(kwargs))


class _HiddenTextManager:
    def is_agent_text_ui_hidden(self, agent_name: str, text: str) -> bool:
        return agent_name == "ValueInterviewAgent" and str(text).strip() == "NEXT"


class _StructuredOutputDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, kind: str, payload: dict[str, Any]) -> None:
        self.calls.append((kind, payload))


@pytest.mark.asyncio
async def test_ag2_projection_shows_only_validated_visual_answers_once(monkeypatch) -> None:
    class Answer(BaseModel):
        agent_message: str
        private_score: int

    class Internal(BaseModel, extra="allow"):
        private_score: int

    manager = workflow_manager_module.workflow_manager
    monkeypatch.setitem(manager._config_cache, "writelink", {
        "visual_agents": ["Writer", "Tool", "Internal"],
        "tools": [{"agent": "Tool", "auto_tool_call": True}],
    })
    assert "Tool" in manager.get_auto_tool_agents("WriteLink")
    cue = {"agent_message": "Lina records the ferry bell.", "private_score": 91}
    packets = [
        ("Writer", json.dumps(cue)),
        ("Writer", {"agent_message": "Invalid without the score"}),
        ("Writer", dict(cue, agent_message="  ")),
        ("Writer", dict(cue, agent_message="NEXT")),
        ("Writer", dict(cue, agent_message='{"private_score": 91}')),
        ("Writer", '{"agent_message": "truncated"'),
        ("Hidden", cue),
        ("Tool", cue),
        ("Internal", cue),
        ("Writer", dict(cue, agent_message=" Arlo opens the greenhouse. ")),
    ]
    runner = SimpleNamespace(
        workflow_name="WriteLink", channel_id="channel-1",
        wal=[{"event_type": "ag2.packet", "sender_id": agent, "event_data": {"body": body}}
             for agent, body in packets],
    )
    transport = _ProjectionTransport()
    persistence = _ProjectionPersistence()
    sequence = await orchestration_patterns_module._project_ag2_wal_to_mozaiks_transport(
        runner_result=runner, transport=transport, persistence_manager=persistence,
        chat_id="chat-1", app_id="app-1", agent_name_by_id={agent: agent for agent, _ in packets},
        initial_sequence=5,
        structured_registry={"Writer": Answer, "Hidden": Answer, "Tool": Answer, "Internal": Internal},
    )
    assert sequence == 7
    answers = ["Lina records the ferry bell.", "Arlo opens the greenhouse."]
    assert [item["event"]["content"] for item in transport.events] == answers
    assert [item["event"]["sequence"] for item in transport.events] == [5, 6]
    assert len(persistence.messages) == len(packets) + len(answers)
    visible = [m for m in persistence.messages if m["metadata"].get("ui_visibility") != "hidden"]
    assert [m["content"] for m in visible] == answers
    assert all(m["metadata"]["presentation_only"] for m in visible)


@pytest.mark.asyncio
async def test_ag2_projection_hides_control_signal_and_structured_json() -> None:
    runner_result = SimpleNamespace(
        channel_id="channel-1",
        wal=[
            {
                "event_type": "ag2.packet",
                "sender_id": "agent-1",
                "event_data": {"body": "NEXT"},
            },
            {
                "event_type": "ag2.packet",
                "sender_id": "agent-2",
                "event_data": {"body": json.dumps({"app_name": "ContractorFlow CRM"})},
            },
            {
                "event_type": "ag2.packet",
                "sender_id": "agent-2-alias",
                "event_data": {"body": '```json\n{"app_name": "ContractorFlow CRM"}\n```'},
            },
            {
                "event_type": "ag2.packet",
                "sender_id": "agent-3",
                "event_data": {"body": "## Competitor Landscape\n\nUseful narrative."},
            },
        ],
    )
    transport = _ProjectionTransport()
    persistence = _ProjectionPersistence()

    next_sequence = await orchestration_patterns_module._project_ag2_wal_to_mozaiks_transport(
        runner_result=runner_result,
        transport=transport,
        persistence_manager=persistence,
        chat_id="chat-1",
        app_id="app-1",
        agent_name_by_id={
            "agent-1": "ValueInterviewAgent",
            "agent-2": "GapAnalysisAgent",
            "agent-2-alias": "gap_analysis_agent",
            "agent-3": "ResearchAgent",
        },
        initial_sequence=0,
        derived_context_manager=_HiddenTextManager(),
        structured_registry={"GapAnalysisAgent": object()},
    )

    assert next_sequence == 1
    assert [item["event"]["content"] for item in transport.events] == [
        "## Competitor Landscape\n\nUseful narrative."
    ]
    hidden = [
        item
        for item in persistence.messages
        if item["metadata"].get("ui_visibility") == "hidden"
    ]
    assert [item["content"] for item in hidden] == [
        "NEXT",
        '{"app_name": "ContractorFlow CRM"}',
        '```json\n{"app_name": "ContractorFlow CRM"}\n```',
    ]
    assert [item["metadata"]["trace_reason"] for item in hidden] == [
        "ui_hidden_agent_text",
        "structured_output_artifact",
        "structured_output_artifact",
    ]


@pytest.mark.asyncio
async def test_ag2_structured_outputs_emit_runtime_event_and_update_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatcher = _StructuredOutputDispatcher()
    context_dict = {"workflow_name": "ValueEngine", "app_id": "app-1", "chat_id": "chat-1"}
    context_bridge = ContextVariablesBridge(dict(context_dict))
    packet = SimpleNamespace(causation_id="input-4", channel_id="channel-1", event_data={
        "body": {"app_name": "ContractorFlow CRM"},
    })

    monkeypatch.setattr(
        "mozaiksai.core.events.unified_event_dispatcher.get_event_dispatcher",
        lambda: dispatcher,
    )
    monkeypatch.setattr(
        workflow_manager_module.workflow_manager,
        "get_auto_tool_agents",
        lambda workflow_name: {"GapAnalysisAgent"},
    )

    await orchestration_patterns_module._dispatch_agent_packet_output(
        agent_name="GapAnalysisAgent",
        packet=packet,
        workflow_name="ValueEngine",
        chat_id="chat-1",
        app_id="app-1",
        user_id="user-1",
        context_bridge=context_bridge,
        structured_registry={"GapAnalysisAgent": _ConceptBlueprintLite},
        auto_tool_agents={"GapAnalysisAgent"},
        wf_logger=SimpleNamespace(debug=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )

    # structured_output is a runtime-owned transient projection: it must NOT
    # be written into application context state or the pattern bridge. Auto
    # tools observe it through the read-only overlay instead.
    assert "structured_output" not in context_dict
    assert "_ConceptBlueprintLite" not in context_dict
    assert "structured_output_agent" not in context_dict
    assert "structured_output_model" not in context_dict
    assert context_bridge.get("structured_output") is None
    assert context_bridge.get("_ConceptBlueprintLite") is None
    assert len(dispatcher.calls) == 1
    kind, payload = dispatcher.calls[0]
    assert kind == "runtime.agent_output_validated"
    assert payload["agent_name"] == "GapAnalysisAgent"
    assert payload["auto_tool_call"] is True
    assert payload["structured_data"] == {"app_name": "ContractorFlow CRM"}


class _FailingContextMutatingAgent(Agent):
    def __init__(self, name: str, updates: dict[str, Any]) -> None:
        super().__init__(name, prompt=f"{name} failing test agent")
        self._updates = updates
        self.ask_calls: list[dict[str, Any]] = []

    async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:  # type: ignore[override]
        self.ask_calls.append({"msg": msg, "kwargs": kwargs})
        bridge = self._mozaiks_context_bridge
        for key, value in self._updates.items():
            bridge.set(key, value)
        raise RuntimeError("planned agent failure")


@pytest.mark.anyio
async def test_ag2_workflow_channel_owns_turn_order_wal_and_termination() -> None:
    hub = await Hub.open(MemoryKnowledgeStore(), ttl_sweep_interval=0, expectation_sweep_interval=0)
    link = LocalLink(hub)
    human_hc = HubClient(link, hub=hub)
    planner_hc = HubClient(link, hub=hub)
    worker_hc = HubClient(link, hub=hub)

    try:
        human = await human_hc.register_human(Passport(name="human"), resume=Resume())
        planner_agent = _DeterministicAgent("PlannerAgent", '{"plan_ready": true}')
        worker_agent = _DeterministicAgent("WorkerAgent", '{"worker_done": true}')
        planner = await planner_hc.register(
            planner_agent,
            Passport(name="PlannerAgent"),
            Resume(claimed_capabilities=["planning"]),
        )
        worker = await worker_hc.register(
            worker_agent,
            Passport(name="WorkerAgent"),
            Resume(claimed_capabilities=["execution"]),
        )

        graph = TransitionGraph(
            initial_speaker=human.agent_id,
            transitions=[
                Transition(
                    when=FromSpeaker(human.agent_id),
                    then=AgentTarget(planner.agent_id),
                ),
                Transition(
                    when=FromSpeaker(planner.agent_id),
                    then=AgentTarget(worker.agent_id),
                ),
                Transition(
                    when=FromSpeaker(worker.agent_id),
                    then=TerminateTarget(reason="alignment_smoke_complete"),
                ),
            ],
            max_turns=4,
        )

        channel = await human.open(
            type="workflow",
            target=[planner.agent_id, worker.agent_id],
            knobs={"graph": graph.to_dict(), "context_vars": {"build_id": "build-123"}},
        )
        await channel.send("Plan the deterministic smoke.", audience=[planner.agent_id])

        close_env = await human.wait_for_channel_event(
            channel_id=channel.channel_id,
            predicate=lambda envelope: envelope.event_type == EV_CHANNEL_CLOSED,
            timeout=10.0,
        )

        assert close_env.event_data.get("reason") == "alignment_smoke_complete"
        assert planner_agent.ask_calls
        assert worker_agent.ask_calls

        state = hub.adapter_state(channel.channel_id)
        assert state.expected_next_speaker is None
        assert state.context_vars["build_id"] == "build-123"

        wal = await hub.read_wal(channel.channel_id)
        event_types = [envelope.event_type for envelope in wal]
        assert EV_TEXT in event_types
        assert event_types.count(EV_PACKET) == 2
        assert event_types[-1] == EV_CHANNEL_CLOSED
    finally:
        await human_hc.close()
        await planner_hc.close()
        await worker_hc.close()
        await hub.close()


@pytest.mark.anyio
async def test_ag2_network_runner_executes_mozaiks_transition_rules() -> None:
    planner_agent = _DeterministicAgent("PlannerAgent", '{"plan_ready": true}')
    worker_agent = _DeterministicAgent("WorkerAgent", '{"worker_done": true}')

    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="AlignmentSmoke",
            chat_id="chat-1",
            app_id="app-1",
            agents={
                "PlannerAgent": planner_agent,
                "WorkerAgent": worker_agent,
            },
            transition_rules=[
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "WorkerAgent",
                    "transition_type": "after_turn",
                },
                {
                    "source_agent": "WorkerAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="PlannerAgent",
            initial_message="Plan and execute.",
            context_variables={"build_id": "build-456"},
            structured_registry={
                "PlannerAgent": _PlannerOutput,
                "WorkerAgent": _WorkerOutput,
            },
            max_turns=4,
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.COMPLETED
    assert result.workflow_name == "AlignmentSmoke"
    assert result.channel_id
    assert result.close_reason == "workflow_complete"
    assert result.context_variables["build_id"] == "build-456"
    assert planner_agent.ask_calls
    assert worker_agent.ask_calls
    assert result.structured_outputs == [
        {
            "agent": "PlannerAgent",
            "model_name": "_PlannerOutput",
            "structured_data": {"plan_ready": True},
        },
        {
            "agent": "WorkerAgent",
            "model_name": "_WorkerOutput",
            "structured_data": {"worker_done": True},
        },
    ]
    assert [entry["event_type"] for entry in result.wal].count(EV_PACKET) == 2
    assert result.wal[-1]["event_type"] == EV_CHANNEL_CLOSED


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["workflow_failed", "no_transition_matched", "max_turns"])
async def test_ag2_network_runner_does_not_complete_failed_or_exhausted_graphs(reason: str) -> None:
    agent = _DeterministicAgent("PlannerAgent", "Done with this turn.")
    target = "user" if reason == "max_turns" else "terminate"
    rule = {
        "source_agent": "PlannerAgent",
        "target_agent": target,
        "transition_type": "after_turn",
    }
    if reason == "workflow_failed":
        rule["termination_reason"] = reason
    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="FailedGraphSmoke",
            chat_id=f"chat-{reason}",
            app_id="app-failed-graph",
            agents={"PlannerAgent": agent},
            transition_rules=[] if reason == "no_transition_matched" else [rule],
            initial_agent_name="PlannerAgent",
            initial_message="Run the graph.",
            max_turns=1,
            idle_timeout_seconds=10.0,
        )
    )
    assert result.status is RunStatus.FAILED
    assert result.close_reason == reason
    assert result.error == reason


@pytest.mark.anyio
async def test_ag2_network_runner_fails_missing_user_return_edge() -> None:
    agent = _DeterministicAgent("InterviewAgent", "Which color?")
    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="MissingReturnSmoke",
            chat_id="chat-missing-return",
            app_id="app-missing-return",
            agents={"InterviewAgent": agent},
            transition_rules=[{
                "source_agent": "InterviewAgent",
                "target_agent": "user",
                "transition_type": "after_turn",
            }],
            initial_agent_name="InterviewAgent",
            initial_message="Start.",
            idle_timeout_seconds=10.0,
        )
    )
    assert result.status is RunStatus.PAUSED
    assert result.live_run is not None
    continued = await result.live_run.continue_with_user_message("Teal.")
    assert continued.status is RunStatus.FAILED
    assert continued.close_reason == "no_transition_matched"
    assert continued.error == "no_transition_matched"


@pytest.fixture
def app_review_graph_contract():
    root = Path(__file__).resolve().parents[1] / "factory_app/workflows/AppReview"
    rules = yaml.safe_load((root / "transition_graph.yaml").read_text(encoding="utf-8"))["transition_rules"]
    definitions = yaml.safe_load((root / "context_variables.yaml").read_text(encoding="utf-8"))["definitions"]
    policy = build_context_authority_policy(
        workflow_name="AppReview", definitions=definitions, transition_rules=rules,
    )
    return rules, policy


@pytest.mark.parametrize(("source", "complete", "expected"), [
    ("user", False, "ReviewAgent"),
    ("ReviewAgent", False, "user"),
    ("ReviewAgent", True, "terminate"),
])
def test_app_review_compiled_graph_returns_replies_without_bypassing_completion(
    app_review_graph_contract, source, complete, expected,
):
    rules, policy = app_review_graph_contract
    graph = compile_transition_rules_to_graph(
        rules, initial_agent_name="ReviewAgent", agent_id_by_name={"ReviewAgent": "ReviewAgent"},
        context_authority_policy=policy,
    )
    assert resolve_next_agent(
        graph, current_agent_name=source, context_variables={"review_complete": complete},
        agent_name_by_id={"ReviewAgent": "ReviewAgent"}, participant_order=["ReviewAgent", "user"],
    ) == expected


@pytest.mark.anyio
async def test_app_review_live_user_replies_reach_review_agent(app_review_graph_contract):
    rules, policy = app_review_graph_contract
    agent = _DeterministicAgent("ReviewAgent", "Tell me what you would like to change.")
    initial = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="AppReview", chat_id="app-review-replies", app_id="test-app",
        agents={"ReviewAgent": agent}, transition_rules=rules,
        initial_agent_name="ReviewAgent", initial_message="Review the saved draft.",
        context_variables={"review_complete": False}, context_authority_policy=policy,
        idle_timeout_seconds=3.0,
    ))
    assert initial.status is RunStatus.PAUSED, initial.error
    assert initial.live_run is not None
    try:
        for count, text in enumerate(("Make the timer teal.", "Keep the task list."), start=2):
            continued = await initial.live_run.continue_with_user_message(text)
            assert continued.status is RunStatus.PAUSED, continued.error
            assert len(agent.ask_calls) == count
            assert text in repr(agent.ask_calls[-1]["msg"])
    finally:
        await initial.live_run.close()


@pytest.mark.anyio
async def test_ag2_network_runner_serializes_context_variables_for_replay() -> None:
    planner_agent = _DeterministicAgent("PlannerAgent", '{"plan_ready": true}')
    created_at = datetime(2026, 7, 30, 21, 15, tzinfo=UTC)

    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="SerializableContextSmoke",
            chat_id="chat-serializable-context",
            app_id="app-serializable-context",
            agents={"PlannerAgent": planner_agent},
            transition_rules=[
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="PlannerAgent",
            initial_message="Use context safely.",
            context_variables={
                "created_at": created_at,
                "nested": {"updated_at": created_at},
            },
            structured_registry={"PlannerAgent": _PlannerOutput},
            max_turns=2,
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.COMPLETED
    assert result.context_variables["created_at"] == created_at.isoformat()
    assert result.context_variables["nested"]["updated_at"] == created_at.isoformat()


@pytest.mark.anyio
async def test_ag2_network_runner_commits_tool_context_updates_before_routing() -> None:
    context: dict[str, Any] = {}
    planner_agent = _ContextMutatingAgent(
        "PlannerAgent",
        '{"plan_ready": true}',
        {"route": "review"},
    )
    planner_agent._mozaiks_context_bridge = ContextVariablesBridge(context)
    review_agent = _DeterministicAgent("ReviewAgent", '{"worker_done": true}')

    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="ContextMutationSmoke",
            chat_id="chat-1",
            app_id="app-1",
            agents={
                "PlannerAgent": planner_agent,
                "ReviewAgent": review_agent,
            },
            transition_rules=[
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "ReviewAgent",
                    "transition_type": "condition",
                    "condition_type": "context_equals",
                    "condition_key": "route",
                    "condition_value": "review",
                },
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
                {
                    "source_agent": "ReviewAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="PlannerAgent",
            initial_message="Set route then continue.",
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.COMPLETED
    assert result.context_variables["route"] == "review"
    assert planner_agent.ask_calls
    assert review_agent.ask_calls
    planner_packet = next(
        entry
        for entry in result.wal
        if entry["event_type"] == EV_PACKET and entry["sender_id"] in result.agent_name_by_id
        and result.agent_name_by_id[entry["sender_id"]] == "PlannerAgent"
    )
    assert planner_packet["event_data"]["context_updates"]["set"]["route"] == "review"


@pytest.mark.anyio
async def test_ag2_network_runner_commits_agent_text_context_updates_before_routing() -> None:
    interviewer = _DeterministicAgent("ValueInterviewAgent", "NEXT")
    research_agent = _DeterministicAgent("ResearchAgent", "Existing app research is ready.")

    def _derive_agent_text_context(agent_name: str, text: str) -> dict[str, Any]:
        if agent_name == "ValueInterviewAgent" and text.strip() == "NEXT":
            return {"interview_complete": True}
        return {}

    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="AgentTextContextSmoke",
            chat_id="chat-agent-text-context",
            app_id="app-agent-text-context",
            agents={
                "ValueInterviewAgent": interviewer,
                "ResearchAgent": research_agent,
            },
            transition_rules=[
                {
                    "source_agent": "ValueInterviewAgent",
                    "target_agent": "user",
                    "transition_type": "after_turn",
                },
                {
                    "source_agent": "ValueInterviewAgent",
                    "target_agent": "ResearchAgent",
                    "transition_type": "condition",
                    "condition_type": "context_equals",
                    "condition_key": "interview_complete",
                    "condition_value": True,
                },
                {
                    "source_agent": "ResearchAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="ValueInterviewAgent",
            initial_message="Use the existing-app context.",
            context_variables={"interview_complete": False},
            agent_text_context_deriver=_derive_agent_text_context,
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.COMPLETED
    assert result.context_variables["interview_complete"] is True
    assert interviewer.ask_calls
    assert research_agent.ask_calls
    interviewer_packet = next(
        entry
        for entry in result.wal
        if entry["event_type"] == EV_PACKET
        and result.agent_name_by_id.get(entry["sender_id"]) == "ValueInterviewAgent"
    )
    assert interviewer_packet["event_data"]["context_updates"]["set"][
        "interview_complete"
    ] is True


@pytest.mark.anyio
async def test_ag2_network_runner_pauses_immediately_on_user_handoff() -> None:
    interviewer = _DeterministicAgent("ValueInterviewAgent", "Please describe your product.")

    started_at = perf_counter()
    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="PauseSmoke",
            chat_id="chat-pause",
            app_id="app-pause",
            agents={
                "ValueInterviewAgent": interviewer,
            },
            transition_rules=[
                {
                    "source_agent": "ValueInterviewAgent",
                    "target_agent": "user",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="ValueInterviewAgent",
            initial_message="Start the interview.",
            idle_timeout_seconds=10.0,
        )
    )
    elapsed = perf_counter() - started_at

    assert result.status is RunStatus.PAUSED
    assert result.close_reason == "awaiting_user_input"
    assert interviewer.ask_calls
    assert elapsed < 2.0
    assert any(entry["event_type"] == EV_PACKET for entry in result.wal)
    assert not any(entry["event_type"] == EV_CHANNEL_CLOSED for entry in result.wal)
    assert result.live_run is not None
    await result.live_run.close()


@pytest.mark.anyio
async def test_ag2_network_runner_continues_paused_channel_with_user_message() -> None:
    # Test the continue_with_user_message API contract:
    # 1. PAUSED workflow can be resumed via live_run
    # 2. context_updates are applied to the workflow state
    # 3. The workflow reaches COMPLETED after the user's reply
    #
    # We use "user → terminate" rather than "user → SynthesisAgent" to avoid
    # relying on Hub routing ordering which differs across asyncio implementations
    # (Python 3.11 vs 3.13). "user → terminate" is deterministic: after the
    # user sends a message the channel closes, context is captured, done.
    interviewer = _DeterministicAgent("ValueInterviewAgent", "I recommend validating launch demand.")

    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="PauseContinueSmoke",
            chat_id="chat-pause-continue",
            app_id="app-pause-continue",
            agents={
                "ValueInterviewAgent": interviewer,
            },
            transition_rules=[
                {
                    "source_agent": "ValueInterviewAgent",
                    "target_agent": "user",
                    "transition_type": "after_turn",
                },
                {
                    "source_agent": "user",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="ValueInterviewAgent",
            initial_message="Start the interview.",
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.PAUSED
    assert result.live_run is not None
    assert interviewer.ask_calls

    continued = await result.live_run.continue_with_user_message(
        "founders validating launch demand",
        context_updates={"target_user": "founders"},
    )

    assert continued.status is RunStatus.COMPLETED
    assert continued.close_reason == "workflow_complete"
    assert continued.context_variables["target_user"] == "founders"
    # The continued WAL has EV_CONTEXT_SET (context update) + EV_TEXT (user reply)
    # + EV_CHANNEL_CLOSED (workflow_complete). No EV_PACKET since no agent spoke.
    continued_event_types = [entry["event_type"] for entry in continued.wal]
    assert EV_CONTEXT_SET in continued_event_types
    assert EV_TEXT in continued_event_types
    assert EV_CHANNEL_CLOSED in continued_event_types
    assert EV_PACKET not in continued_event_types


@pytest.mark.anyio
async def test_initial_timeout_is_failure_and_cancels_waiting_agent() -> None:
    cancelled = asyncio.Event()

    class WaitingAgent(_DeterministicAgent):
        async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="InitialTimeout", chat_id="initial-timeout", app_id="timeout-app",
        agents={"Waiting": WaitingAgent("Waiting", "")},
        transition_rules=[{"source_agent": "Waiting", "target_agent": "terminate", "transition_type": "after_turn"}],
        initial_agent_name="Waiting", initial_message="Begin.",
        context_variables={"retained": "evidence"}, idle_timeout_seconds=0.05,
    ))
    assert result.status is RunStatus.FAILED
    assert result.live_run is None
    assert result.error == (
        "workflow channel made no progress for 0.05 seconds (last progress: ag2.msg.text from user)"
    )
    assert result.context_variables["retained"] == "evidence"
    await asyncio.wait_for(cancelled.wait(), timeout=1)


@pytest.mark.anyio
async def test_interview_correction_is_visible_to_downstream_planner() -> None:
    class Interviewer(_DeterministicAgent):
        async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:
            self._body = "NEXT" if self.ask_calls else "Add an activity log?"
            return await super().ask(*msg, **kwargs)

    class Planner(_DeterministicAgent):
        async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:
            self.visible_inputs = [await kwargs["stream"].history.get_events(), msg]
            return await super().ask(*msg, **kwargs)

    interviewer = Interviewer("Interviewer", "")
    planner = Planner("Planner", "Plan complete")
    result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="SharedInterview", chat_id="shared-interview", app_id="test-app",
        agents={"Interviewer": interviewer, "Planner": planner},
        transition_rules=[
            {"source_agent": "Interviewer", "target_agent": "Planner", "transition_type": "condition", "condition_type": "context_equals", "condition_key": "ready", "condition_value": True},
            {"source_agent": "Interviewer", "target_agent": "user", "transition_type": "after_turn"},
            {"source_agent": "user", "target_agent": "Interviewer", "transition_type": "after_turn"},
            {"source_agent": "Planner", "target_agent": "terminate", "transition_type": "after_turn"},
        ],
        agent_text_context_deriver=lambda name, text: {"ready": text == "NEXT"} if name == "Interviewer" else {},
        initial_agent_name="Interviewer", initial_message="Build a customer registry.",
        idle_timeout_seconds=3,
    ))
    assert result.status is RunStatus.PAUSED
    try:
        continued = await result.live_run.continue_with_user_message("No activity log. Email is optional.")
        assert continued.status is RunStatus.COMPLETED, continued.error
        assert len(interviewer.ask_calls) == 2
        assert len(planner.ask_calls) == 1
        assert "No activity log. Email is optional." in repr(planner.visible_inputs)
        assert "Build a customer registry." in repr(planner.visible_inputs)
    finally:
        await result.live_run.close()


@pytest.mark.anyio
@pytest.mark.parametrize("timeout", [0.0, 0.05])
async def test_continuation_timeout_fails_and_closes_live_run(timeout: float) -> None:
    waiting = asyncio.Event()
    cancelled = asyncio.Event()

    class WaitingAgent(_DeterministicAgent):
        async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:
            if self.ask_calls:
                waiting.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return await super().ask(*msg, **kwargs)

    agent = WaitingAgent("Interviewer", "What should I build?")
    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="ContinuationTimeout",
            chat_id="timeout-chat",
            app_id="timeout-app",
            agents={"Interviewer": agent},
            transition_rules=[
                {"source_agent": "Interviewer", "target_agent": "user", "transition_type": "after_turn"},
                {"source_agent": "user", "target_agent": "Interviewer", "transition_type": "after_turn"},
            ],
            initial_agent_name="Interviewer",
            initial_message="Begin.",
            idle_timeout_seconds=2.0,
        )
    )
    assert result.status is RunStatus.PAUSED
    live_run = result.live_run
    assert live_run is not None
    live_run._idle_timeout_seconds = timeout
    try:
        continued = await asyncio.wait_for(live_run.continue_with_user_message("A tracker."), timeout=3.0)
        assert continued.status is RunStatus.FAILED
        assert continued.error == (
            f"workflow channel made no progress for {timeout} seconds (last progress: ag2.msg.text from user)"
        )
        assert continued.close_reason != "awaiting_user_input"
        assert continued.live_run is None
        assert live_run._closed
        if timeout:
            assert waiting.is_set()
            await asyncio.wait_for(cancelled.wait(), timeout=1.0)
        rejected = await live_run.continue_with_user_message("Try again.")
        assert rejected.error == "live_ag2_channel_closed"
        assert rejected.input_accepted is False
    finally:
        await live_run.close()


@pytest.mark.anyio
async def test_ag2_network_runner_hydrates_and_continues_same_channel_after_restart() -> None:
    store = MemoryKnowledgeStore()
    transition_rules = [
        {
            "source_agent": "ValueInterviewAgent",
            "target_agent": "user",
            "transition_type": "after_turn",
        },
        {
            "source_agent": "user",
            "target_agent": "terminate",
            "transition_type": "after_turn",
        },
    ]

    first = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="DurableResumeSmoke",
            chat_id="chat-durable-resume",
            app_id="app-durable-resume",
            agents={
                "ValueInterviewAgent": _DeterministicAgent(
                    "ValueInterviewAgent",
                    "Which audience should we target?",
                )
            },
            transition_rules=transition_rules,
            initial_agent_name="ValueInterviewAgent",
            initial_message="Start the interview.",
            knowledge_store=store,
            idle_timeout_seconds=10.0,
        )
    )
    assert first.status is RunStatus.PAUSED
    assert first.live_run is not None
    first_channel_id = first.channel_id
    first_wal_size = len(first.wal)
    await first.live_run.close()

    reconnected = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="DurableResumeSmoke",
            chat_id="chat-durable-resume",
            app_id="app-durable-resume",
            agents={
                "ValueInterviewAgent": _DeterministicAgent(
                    "ValueInterviewAgent",
                    "This reply must not start a fresh channel.",
                )
            },
            transition_rules=transition_rules,
            initial_agent_name="ValueInterviewAgent",
            initial_message=None,
            knowledge_store=store,
            resume_existing_only=True,
            resume_context_updates={"approved_audience": "founders"},
            idle_timeout_seconds=10.0,
        )
    )
    assert reconnected.status is RunStatus.PAUSED
    assert reconnected.channel_id == first_channel_id
    assert len(reconnected.wal) == first_wal_size + 1
    assert reconnected.context_variables["approved_audience"] == "founders"
    assert reconnected.live_run is not None
    await reconnected.live_run.close()

    continued = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="DurableResumeSmoke",
            chat_id="chat-durable-resume",
            app_id="app-durable-resume",
            agents={
                "ValueInterviewAgent": _DeterministicAgent(
                    "ValueInterviewAgent",
                    "This reply must not start a fresh channel.",
                )
            },
            transition_rules=transition_rules,
            initial_agent_name="ValueInterviewAgent",
            initial_message="Founders building agentic software.",
            knowledge_store=store,
            idle_timeout_seconds=10.0,
        )
    )
    assert continued.status is RunStatus.COMPLETED
    assert continued.channel_id == first_channel_id
    assert EV_CHANNEL_CLOSED in [entry["event_type"] for entry in continued.wal]


@pytest.mark.anyio
async def test_cold_resume_replays_stored_quality_and_user_choice_without_user_write_authority() -> None:
    policy = build_context_authority_policy(
        workflow_name="ReplayAuthoritySmoke",
        definitions={
            "app_validation_status": {
                "type": "string",
                "source": {"type": "state", "default": None},
                "writer_ids": ["transition_router"],
            },
            "revision_approved": {
                "type": "boolean",
                "source": {"type": "state", "default": False},
                "writer_ids": ["user_text_trigger"],
            },
        },
        transition_rules=[],
    )
    store = MemoryKnowledgeStore()
    transitions = [
        {"source_agent": "Worker", "target_agent": "user", "transition_type": "after_turn"},
        {"source_agent": "user", "target_agent": "terminate", "transition_type": "after_turn"},
    ]

    def request(
        message: str | None,
        *,
        persisted: dict[str, Any] | None = None,
        live: dict[str, Any] | None = None,
        authority_policy: Any = policy,
    ) -> AG2NetworkRunnerRequest:
        return AG2NetworkRunnerRequest(
            workflow_name="ReplayAuthoritySmoke",
            chat_id="chat-replay-authority",
            app_id="app-replay-authority",
            agents={"Worker": _DeterministicAgent("Worker", "Review")},
            transition_rules=transitions,
            initial_agent_name="Worker",
            initial_message=message,
            context_variables={"app_validation_status": "passed", "revision_approved": False},
            knowledge_store=store,
            idle_timeout_seconds=3.0,
            resume_existing_only=message is None,
            context_authority_policy=authority_policy,
            persisted_replay_context=persisted or {},
            resume_context_updates=live or {},
        )

    first = await AG2NetworkRunner().run(request("Start"))
    assert first.status is RunStatus.PAUSED
    assert first.live_run is not None
    await first.live_run.close()

    replayed = await AG2NetworkRunner().run(request(
        None,
        persisted={"app_validation_status": "passed", "revision_approved": True},
    ))
    assert replayed.status is RunStatus.PAUSED
    assert replayed.channel_id == first.channel_id
    assert replayed.context_variables["app_validation_status"] == "passed"
    assert replayed.context_variables["revision_approved"] is True
    assert replayed.live_run is not None
    await replayed.live_run.close()

    for rejected in (
        request(None, live={"app_validation_status": "failed"}),
        request(None, persisted={"app_validation_status": ["invalid"]}),
        request(None, persisted={"app_validation_status": "passed"}, authority_policy=None),
    ):
        result = await AG2NetworkRunner().run(rejected)
        assert result.status is RunStatus.FAILED
        assert result.live_run is None
        assert result.context_variables.get("app_validation_status") != "failed"


@pytest.mark.anyio
async def test_ag2_network_runner_commits_multiple_context_updates_and_deletes() -> None:
    context: dict[str, Any] = {"obsolete": "old", "route": "draft"}
    planner_agent = _ContextOperationAgent(
        "PlannerAgent",
        '{"plan_ready": true}',
        [
            ("set", "route", "review"),
            ("set", "phase", "final"),
            ("delete", "obsolete", None),
        ],
    )
    planner_agent._mozaiks_context_bridge = ContextVariablesBridge(context)
    review_agent = _DeterministicAgent("ReviewAgent", '{"worker_done": true}')

    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="ContextMutationSmoke",
            chat_id="chat-1",
            app_id="app-1",
            agents={
                "PlannerAgent": planner_agent,
                "ReviewAgent": review_agent,
            },
            transition_rules=[
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "ReviewAgent",
                    "transition_type": "condition",
                    "condition_type": "context_equals",
                    "condition_key": "obsolete",
                    "condition_value": None,
                },
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
                {
                    "source_agent": "ReviewAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="PlannerAgent",
            initial_message="Set route, phase, and delete obsolete.",
            context_variables=context,
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.COMPLETED
    assert result.context_variables["route"] == "review"
    assert result.context_variables["phase"] == "final"
    assert "obsolete" not in result.context_variables
    assert review_agent.ask_calls
    planner_packet = next(
        entry
        for entry in result.wal
        if entry["event_type"] == EV_PACKET
        and result.agent_name_by_id.get(entry["sender_id"]) == "PlannerAgent"
    )
    assert planner_packet["event_data"]["context_updates"] == {
        "set": {"route": "review", "phase": "final"},
        "delete": ["obsolete"],
    }
    assert planner_agent._mozaiks_context_bridge.consume_context_updates() == {
        "set": {},
        "delete": [],
    }


@pytest.mark.anyio
async def test_ag2_network_runner_leaves_noop_context_packet_unchanged() -> None:
    context: dict[str, Any] = {"route": "existing"}
    planner_agent = _DeterministicAgent("PlannerAgent", '{"plan_ready": true}')
    planner_agent._mozaiks_context_bridge = ContextVariablesBridge(context)

    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="ContextNoopSmoke",
            chat_id="chat-1",
            app_id="app-1",
            agents={"PlannerAgent": planner_agent},
            transition_rules=[
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="PlannerAgent",
            initial_message="Do not mutate context.",
            context_variables=context,
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.COMPLETED
    assert result.context_variables["route"] == "existing"
    planner_packet = next(
        entry
        for entry in result.wal
        if entry["event_type"] == EV_PACKET
        and result.agent_name_by_id.get(entry["sender_id"]) == "PlannerAgent"
    )
    assert planner_packet["event_data"]["context_updates"] == {
        "set": {},
        "delete": [],
    }
    assert planner_agent._mozaiks_context_bridge.consume_context_updates() == {
        "set": {},
        "delete": [],
    }


@pytest.mark.anyio
async def test_ag2_network_runner_fails_promptly_and_clears_pending_context_updates() -> None:
    context: dict[str, Any] = {}
    planner_agent = _FailingContextMutatingAgent(
        "PlannerAgent",
        {"route": "review"},
    )
    planner_agent._mozaiks_context_bridge = ContextVariablesBridge(context)

    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="FailureSmoke",
            chat_id="chat-1",
            app_id="app-1",
            agents={"PlannerAgent": planner_agent},
            transition_rules=[
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="PlannerAgent",
            initial_message="Fail after mutating local context.",
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.FAILED
    assert "AG2 turn failed for PlannerAgent: planned agent failure" == result.error
    assert planner_agent.ask_calls
    assert result.context_variables == {}
    assert result.agent_name_by_id
    assert not any(entry["event_type"] == EV_PACKET for entry in result.wal)
    assert planner_agent._mozaiks_context_bridge.to_dict() == {"route": "review"}
    assert planner_agent._mozaiks_context_bridge.consume_context_updates() == {
        "set": {},
        "delete": [],
    }


@pytest.mark.anyio
async def test_ag2_network_runner_reports_invalid_initial_agent() -> None:
    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="AlignmentSmoke",
            chat_id="chat-1",
            app_id="app-1",
            agents={"PlannerAgent": _DeterministicAgent("PlannerAgent", "{}")},
            transition_rules=[],
            initial_agent_name="MissingAgent",
            initial_message="Start.",
        )
    )

    assert result.status is RunStatus.FAILED
    assert "initial agent 'MissingAgent' is not registered" in str(result.error)


@pytest.mark.anyio
async def test_ag2_network_runner_fails_invalid_structured_output_contract() -> None:
    planner = _DeterministicAgent("PlannerAgent", '{"unexpected": true}')
    twin = _DeterministicAgent("PlannerAgent", '{"unexpected": true}')
    planner._mozaiks_correction_agent = twin  # the factory's tool-less twin
    result = await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name="AlignmentSmoke",
            chat_id="chat-1",
            app_id="app-1",
            agents={
                "PlannerAgent": planner,
            },
            transition_rules=[
                {
                    "source_agent": "PlannerAgent",
                    "target_agent": "terminate",
                    "transition_type": "after_turn",
                },
            ],
            initial_agent_name="PlannerAgent",
            initial_message="Plan.",
            structured_registry={"PlannerAgent": _PlannerOutput},
            idle_timeout_seconds=10.0,
        )
    )

    assert result.status is RunStatus.FAILED
    assert result.channel_id
    assert result.close_reason == "workflow_complete"
    assert "structured output validation failed for PlannerAgent" in str(result.error)
    # AG2-WP-007: one turn, then two bounded corrections by the tool-less twin.
    assert len(planner.ask_calls) == 1
    assert len(twin.ask_calls) == 2
    for call in twin.ask_calls:
        [request] = call["msg"]
        assert "could not be validated as _PlannerOutput" in request
        assert '{"unexpected": true}' in request
        assert [type(factory).__name__ for factory in call["kwargs"]["middleware"]] == ["Middleware"]


@pytest.mark.anyio
@pytest.mark.parametrize("persistence_failure", [None, "fetch", "persist"])
async def test_run_workflow_orchestration_uses_ag2_network_runner(
    monkeypatch: pytest.MonkeyPatch,
    persistence_failure: str | None,
) -> None:
    class _Persistence:
        def __init__(self) -> None:
            self.persisted_context: dict[str, Any] | None = None
            self.persisted_scope: tuple[str, str, str] | None = None
            self.fetched_scope: tuple[str, str, str] | None = None
            self.assistant_messages: list[dict[str, Any]] = []
            self.completed: list[tuple[str, str]] = []
            self.created_sessions: list[dict[str, Any]] = []

        async def load_run_events(self, *, chat_id: str, app_id: str) -> list[Any]:
            return []

        def project_run_events_to_messages(self, events: list[Any]) -> list[dict[str, Any]]:
            return []

        async def create_chat_session(self, **kwargs: Any) -> None:
            self.created_sessions.append(dict(kwargs))

        async def get_or_assign_cache_seed(self, chat_id: str, app_id: str) -> int:
            return 7

        async def fetch_chat_session_extra_context(
            self,
            *,
            chat_id: str,
            app_id: str,
            workflow_name: str,
            user_id: str,
        ) -> dict[str, Any]:
            self.fetched_scope = (chat_id, app_id, workflow_name)
            if persistence_failure == "fetch":
                raise RuntimeError("context fetch failed")
            return {}

        async def persist_context_variables(
            self,
            *,
            chat_id: str,
            app_id: str,
            workflow_name: str,
            variables: dict[str, Any],
        ) -> None:
            self.persisted_scope = (chat_id, app_id, workflow_name)
            self.persisted_context = dict(variables)
            if persistence_failure == "persist":
                raise RuntimeError("context update failed")

        async def append_run_assistant_message(self, **kwargs: Any) -> None:
            self.assistant_messages.append(dict(kwargs))

        async def assert_chat_resumable(self, chat_id: str, app_id: str) -> None:
            pass

        async def mark_chat_failed(self, chat_id: str, app_id: str) -> bool:
            self.failed = (chat_id, app_id)
            return True

        async def mark_chat_completed(self, chat_id: str, app_id: str) -> bool:
            self.completed.append((chat_id, app_id))
            return True

    class _Transport:
        def __init__(self) -> None:
            self.connections: dict[str, dict[str, Any]] = {}
            self.events: list[tuple[str, dict[str, Any]]] = []
            self.unregistered: list[str] = []

        async def send_event_to_ui(self, event: dict[str, Any], chat_id: str) -> None:
            self.events.append((chat_id, dict(event)))

        def unregister_derived_context_manager(self, chat_id: str) -> None:
            self.unregistered.append(chat_id)

    persistence = _Persistence()
    transport = _Transport()
    planner_agent = _DeterministicAgent("PlannerAgent", '{"plan_ready": true}')
    worker_agent = _DeterministicAgent("WorkerAgent", '{"worker_done": true}')
    observed_preload: dict[str, Any] = {}

    class _PreloadLifecycle:
        async def trigger_before_chat(self, *, context_variables: dict[str, Any]) -> None:
            context_variables["preload_status"] = "ready"
            context_variables["preload_summary"] = "App Intelligence preload loaded React and FastAPI evidence."
            context_variables["preloaded_context_ready"] = True

        async def execute_trigger(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    async def _get_transport() -> _Transport:
        return transport

    async def _agents_factory(workflow_name: str, context: Any, cache_seed: int) -> dict[str, Agent]:
        assert workflow_name == "AlignmentSmoke"
        assert cache_seed == 7
        observed_preload.update(dict(context))
        return {"PlannerAgent": planner_agent, "WorkerAgent": worker_agent}

    monkeypatch.setattr(orchestration_patterns_module, "AG2PersistenceManager", lambda: persistence)
    monkeypatch.setattr(simple_transport_module.SimpleTransport, "get_instance", staticmethod(_get_transport))
    monkeypatch.setattr(
        orchestration_patterns_module,
        "_load_workflow_config",
        lambda workflow_name: {
            "config": {
                "max_turns": 4,
                "workflow_startup_mode": "AgentDriven",
                "initial_agent": "PlannerAgent",
                "transition_graph": {
                    "transition_rules": [
                        {
                            "source_agent": "PlannerAgent",
                            "target_agent": "WorkerAgent",
                            "transition_type": "after_turn",
                        },
                        {
                            "source_agent": "WorkerAgent",
                            "target_agent": "terminate",
                            "transition_type": "after_turn",
                        },
                    ]
                },
            },
            "max_turns": 4,
            "workflow_startup_mode": "AgentDriven",
            "initial_agent_name": "PlannerAgent",
        },
    )
    monkeypatch.setattr(task_batches_module, "load_task_batches_config", lambda workflow_name: None)
    monkeypatch.setattr(structured_outputs_module, "load_workflow_structured_outputs", lambda workflow_name: ({}, {}))
    from mozaiksai.core.workflow.execution import lifecycle as lifecycle_module
    monkeypatch.setattr(lifecycle_module, "get_lifecycle_manager", lambda _workflow: _PreloadLifecycle())

    run_kwargs = {
        "workflow_name": "AlignmentSmoke",
        "app_id": "app-1",
        "chat_id": "chat-1",
        "user_id": "user-1",
        "initial_message": "Build the alignment smoke.",
        "agents_factory": _agents_factory,
        "context_factory": lambda: {"seed": "context"},
    }

    if persistence_failure is not None:
        expected_error = "context fetch failed" if persistence_failure == "fetch" else "context update failed"
        with pytest.raises(RuntimeError, match=expected_error):
            await run_workflow_orchestration(**run_kwargs)
        assert persistence.failed == ("chat-1", "app-1")
        assert persistence.completed == []
        assert persistence.fetched_scope == ("chat-1", "app-1", "AlignmentSmoke")
        if persistence_failure == "fetch":
            assert persistence.persisted_scope is None
        else:
            assert persistence.persisted_scope == ("chat-1", "app-1", "AlignmentSmoke")
        return

    result = await run_workflow_orchestration(**run_kwargs)

    assert result is not None
    assert result["run_completed"] is True
    assert result["ag2_channel_id"]
    assert result["ag2_close_reason"] == "workflow_complete"
    assert observed_preload["preload_status"] == "ready"
    assert observed_preload["preload_summary"] == "App Intelligence preload loaded React and FastAPI evidence."
    assert observed_preload["preloaded_context_ready"] is True
    assert planner_agent.ask_calls
    assert worker_agent.ask_calls
    assert [event["kind"] for _, event in transport.events].count("chat.text") == 2
    assert transport.events[-1][1]["kind"] == "run_complete"
    assert persistence.fetched_scope == ("chat-1", "app-1", "AlignmentSmoke")
    assert persistence.persisted_scope == ("chat-1", "app-1", "AlignmentSmoke")
    assert persistence.persisted_context is not None
    assert persistence.persisted_context["preload_status"] == "ready"
    assert persistence.completed == [("chat-1", "app-1")]
    assert [message["agent_name"] for message in persistence.assistant_messages] == [
        "PlannerAgent",
        "WorkerAgent",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(("tools", "idle_timeout_seconds"), [
    ([], DEFAULT_IDLE_TIMEOUT_SECONDS),
    ([{"tool_type": "UI_Tool", "function": "ask_user"}], float("inf")),
])
async def test_run_workflow_orchestration_resolves_user_reentry_to_next_agent(
    monkeypatch: pytest.MonkeyPatch,
    tools: list[dict[str, str]],
    idle_timeout_seconds: float,
) -> None:
    class _Persistence:
        def __init__(self) -> None:
            self.completed: list[tuple[str, str]] = []
            self.persisted_context: dict[str, Any] | None = None

        async def load_run_events(self, *, chat_id: str, app_id: str) -> list[Any]:
            return [TextInput("Approved, proceed.")]

        def project_run_events_to_messages(self, events: list[Any]) -> list[dict[str, Any]]:
            return [{"role": "user", "name": "user", "content": "Approved, proceed."}]

        async def create_chat_session(self, **kwargs: Any) -> None:
            return None

        async def get_or_assign_cache_seed(self, chat_id: str, app_id: str) -> int:
            return 7

        async def fetch_chat_session_extra_context(
            self,
            *,
            chat_id: str,
            app_id: str,
            workflow_name: str,
            user_id: str,
        ) -> dict[str, Any]:
            assert workflow_name == "AgentGenerator"
            return {
                "interview_complete": True,
                "workflow_review_approved": True,
                "workflow_review_revision_requested": False,
            }

        async def persist_context_variables(
            self,
            *,
            chat_id: str,
            app_id: str,
            workflow_name: str,
            variables: dict[str, Any],
        ) -> None:
            assert workflow_name == "AgentGenerator"
            self.persisted_context = dict(variables)

        async def append_run_assistant_message(self, **kwargs: Any) -> None:
            return None

        async def assert_chat_resumable(self, chat_id: str, app_id: str) -> None:
            pass

        async def mark_chat_failed(self, chat_id: str, app_id: str) -> bool:
            self.failed = (chat_id, app_id)
            return True

        async def mark_chat_completed(self, chat_id: str, app_id: str) -> bool:
            self.completed.append((chat_id, app_id))
            return True

    class _Transport:
        def __init__(self) -> None:
            self.connections: dict[str, dict[str, Any]] = {}
            self.events: list[tuple[str, dict[str, Any]]] = []

        async def send_event_to_ui(self, event: dict[str, Any], chat_id: str) -> None:
            self.events.append((chat_id, dict(event)))

        def unregister_derived_context_manager(self, chat_id: str) -> None:
            return None

    persistence = _Persistence()
    transport = _Transport()
    captured: dict[str, Any] = {}

    async def _get_transport() -> _Transport:
        return transport

    async def _agents_factory(workflow_name: str, context: Any, cache_seed: int) -> dict[str, Agent]:
        return {
            "InterviewAgent": _DeterministicAgent("InterviewAgent", "{}"),
            "PatternAgent": _DeterministicAgent("PatternAgent", "{}"),
            "PackBuildCoordinator": _DeterministicAgent("PackBuildCoordinator", "{}"),
        }

    async def _network_phase(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(
            status=RunStatus.COMPLETED,
            error=None,
            context_variables=kwargs["context_variables"],
            structured_outputs=[],
            wal=[],
            agent_name_by_id={},
            channel_id="channel-reentry",
            close_reason="workflow_complete",
        )

    monkeypatch.setattr(orchestration_patterns_module, "AG2PersistenceManager", lambda: persistence)
    monkeypatch.setattr(simple_transport_module.SimpleTransport, "get_instance", staticmethod(_get_transport))
    monkeypatch.setattr(orchestration_patterns_module, "_run_ag2_network_phase", _network_phase)
    monkeypatch.setattr(
        orchestration_patterns_module,
        "_load_workflow_config",
        lambda workflow_name: {
            "config": {
                "max_turns": 4,
                "workflow_startup_mode": "AgentDriven",
                "initial_agent": "InterviewAgent",
                "tools": tools,
                "transition_graph": {
                    "transition_rules": [
                        {
                            "source_agent": "user",
                            "target_agent": "InterviewAgent",
                            "transition_type": "condition",
                            "condition_type": "context_equals",
                            "condition_key": "interview_complete",
                            "condition_value": False,
                        },
                        {
                            "source_agent": "user",
                            "target_agent": "PackBuildCoordinator",
                            "transition_type": "condition",
                            "condition_type": "context_equals",
                            "condition_key": "workflow_review_approved",
                            "condition_value": True,
                        },
                    ]
                },
            },
            "max_turns": 4,
            "workflow_startup_mode": "AgentDriven",
            "initial_agent_name": "InterviewAgent",
        },
    )
    monkeypatch.setattr(task_batches_module, "load_task_batches_config", lambda workflow_name: None)
    monkeypatch.setattr(structured_outputs_module, "load_workflow_structured_outputs", lambda workflow_name: ({}, {}))

    run_kwargs = {
        "workflow_name": "AgentGenerator",
        "app_id": "app-1",
        "chat_id": "chat-reentry",
        "user_id": "user-1",
        "initial_agent_name_override": "user",
        "agents_factory": _agents_factory,
        "context_factory": lambda: create_context_container(
            initial={
                "interview_complete": False,
                "workflow_review_approved": False,
                "workflow_review_revision_requested": False,
            },
            authority_policy=build_context_authority_policy(
                workflow_name="AgentGenerator",
                definitions={
                    key: {
                        "type": "boolean",
                        "source": {"type": "state", "default": False},
                    }
                    for key in (
                        "interview_complete",
                        "workflow_review_approved",
                        "workflow_review_revision_requested",
                    )
                },
                transition_rules=[],
            ),
        ),
    }
    result = await run_workflow_orchestration(**run_kwargs)

    assert result is not None
    assert result["run_completed"] is True
    assert captured["initial_agent_name"] == "PackBuildCoordinator"
    assert captured["initial_message"] == "Approved, proceed."
    assert captured["idle_timeout_seconds"] == idle_timeout_seconds
    assert persistence.completed == [("chat-reentry", "app-1")]

    captured.clear()
    await run_workflow_orchestration(**run_kwargs, resume_existing_only=True)
    assert captured.get("resume_context_updates") is None
    assert captured["persisted_replay_context"] == {
        "interview_complete": True,
        "workflow_review_approved": True,
        "workflow_review_revision_requested": False,
    }

    # A model switch restores provider-bound clients without publishing a new
    # result or replacing the original context/interaction on a failed attempt.
    from unittest.mock import AsyncMock, Mock

    from mozaiksai.core.workflow.execution import lifecycle

    original_agent = object()
    transport.connections["chat-reentry"] = {"agents": original_agent}
    register_context = Mock()
    register_live = Mock()
    monkeypatch.setattr(transport, "register_derived_context_manager", register_context, raising=False)
    monkeypatch.setattr(transport, "register_live_ag2_workflow_run", register_live, raising=False)
    current_manager = Mock()
    monkeypatch.setattr(orchestration_patterns_module, "DerivedContextManager", lambda *_: current_manager)
    hooks = SimpleNamespace(trigger_before_chat=AsyncMock())
    monkeypatch.setattr(lifecycle, "get_lifecycle_manager", lambda _: hooks)
    old_events = list(transport.events)
    staged = SimpleNamespace(status=RunStatus.FAILED, live_run=None)
    monkeypatch.setattr(orchestration_patterns_module, "_run_ag2_network_phase", AsyncMock(return_value=staged))
    failed = await run_workflow_orchestration(**run_kwargs, resume_existing_only=True, rebind_model=True)
    assert failed["failed"]
    register_context.assert_not_called()
    register_live.assert_not_called()
    assert transport.connections["chat-reentry"]["agents"] is original_agent
    staged.status, staged.live_run = RunStatus.PAUSED, SimpleNamespace()
    restored = await run_workflow_orchestration(**run_kwargs, resume_existing_only=True, rebind_model=True)
    assert restored["awaiting_user_input"]
    register_live.assert_called_once_with("chat-reentry", staged.live_run)
    register_context.assert_called_once_with("chat-reentry", current_manager)
    assert transport.connections["chat-reentry"]["agents"] is not original_agent
    hooks.trigger_before_chat.assert_not_awaited()
    assert transport.events == old_events


@pytest.mark.anyio
@pytest.mark.parametrize(("entry", "batch_fails"), [
    ("planner", False), ("planner", True), ("interview", False), ("interview", True),
    ("admitted", False), ("admitted", True), ("missing_proof", False), ("changed_rows", False), ("changed_plan", False),
])
async def test_run_workflow_orchestration_executes_batches_at_the_declared_trigger(
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    batch_fails: bool,
) -> None:
    interview_first = entry != "planner"
    reuse = entry not in {"planner", "interview"}
    task = {
        "task_id": "module_contract", "execution_agent": "WorkerAgent", "task_prompt": "Build module contract.",
        "owned_paths": ["modules/campaigns/module.yaml"],
    }

    class _Persistence:
        def __init__(self) -> None:
            self.assistant_messages: list[dict[str, Any]] = []
            self.completed: list[tuple[str, str]] = []

        async def load_run_events(self, *, chat_id: str, app_id: str) -> list[Any]:
            return []

        def project_run_events_to_messages(self, events: list[Any]) -> list[dict[str, Any]]:
            return []

        async def create_chat_session(self, **kwargs: Any) -> None:
            return None

        async def get_or_assign_cache_seed(self, chat_id: str, app_id: str) -> int:
            return 7

        async def fetch_chat_session_extra_context(
            self,
            *,
            chat_id: str,
            app_id: str,
            workflow_name: str,
            user_id: str,
        ) -> dict[str, Any]:
            assert workflow_name == "TaskBatchAlignmentSmoke"
            return {"retry_plan_source": {
                "chat_id": "previous", "dispatch_sha256": task_batches_module.task_evidence_digest([task]),
                "plan_sha256": task_batches_module.task_evidence_digest({"title": "original"}),
            }} if reuse else {}

        async def persist_context_variables(
            self,
            *,
            chat_id: str,
            app_id: str,
            workflow_name: str,
            variables: dict[str, Any],
        ) -> None:
            assert workflow_name == "TaskBatchAlignmentSmoke"
            self.persisted_context = dict(variables)

        async def append_run_assistant_message(self, **kwargs: Any) -> None:
            self.assistant_messages.append(dict(kwargs))

        async def assert_chat_resumable(self, chat_id: str, app_id: str) -> None:
            pass

        async def mark_chat_failed(self, chat_id: str, app_id: str) -> bool:
            self.failed = (chat_id, app_id)
            return True

        async def mark_chat_completed(self, chat_id: str, app_id: str) -> bool:
            self.completed.append((chat_id, app_id))
            return True

    class _Transport:
        def __init__(self) -> None:
            self.connections: dict[str, dict[str, Any]] = {}
            self.events: list[tuple[str, dict[str, Any]]] = []

        async def send_event_to_ui(self, event: dict[str, Any], chat_id: str) -> None:
            self.events.append((chat_id, dict(event)))

        def unregister_derived_context_manager(self, chat_id: str) -> None:
            return None

        async def send_tool_call_event(self, **kwargs: Any) -> None:
            self.events.append((kwargs["chat_id"], dict(kwargs["payload"])))

    class _ContextAwareAgent(Agent):
        def __init__(self, name: str, body_factory) -> None:
            super().__init__(name, prompt=f"{name} deterministic test agent")
            self._body_factory = body_factory
            self.context_seen: list[dict[str, Any]] = []

        async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:  # type: ignore[override]
            dependencies = kwargs.get("dependencies") or {}
            state = dependencies.get(CHANNEL_STATE_DEP)
            context = dict(getattr(state, "context_vars", {}) or {})
            self.context_seen.append(context)
            return _Reply(json.dumps(self._body_factory(context)))

    persistence = _Persistence()
    transport = _Transport()
    planner_agent = _ContextAwareAgent(
        "PlannerAgent",
        lambda _context: {"DecompositionPlan": {"tasks": [task]}},
    )
    def _worker_reply(context):
        if batch_fails:
            raise ValueError("required worker failed")
        return {
            "task_id": context["current_task_id"],
            "summary": "Worker used AG2 task lifecycle context.",
            "owned_paths": context["current_task"]["owned_paths"],
            "agent_message": "Worker done.",
        }

    worker_agent = _ContextAwareAgent(
        "WorkerAgent",
        _worker_reply,
    )
    synthesis_agent = _ContextAwareAgent(
        "SynthesisAgent",
        lambda context: {
            "agent_message": "Synthesis done.",
            "result": context["runtime_tasks_results"]["module_contract"]["summary"],
        },
    )

    async def _get_transport() -> _Transport:
        return transport

    async def _agents_factory(workflow_name: str, context: Any, cache_seed: int) -> dict[str, Agent]:
        agents = {
            "PlannerAgent": planner_agent,
            "WorkerAgent": worker_agent,
            "SynthesisAgent": synthesis_agent,
        }
        if interview_first:
            agents["InterviewAgent"] = _DeterministicAgent("InterviewAgent", "Confirmed scope.")
        bridge = ContextVariablesBridge({})
        for agent in agents.values():
            if not hasattr(agent, "_mozaiks_context_bridge"):
                agent._mozaiks_context_bridge = bridge
        return agents

    monkeypatch.setattr(orchestration_patterns_module, "AG2PersistenceManager", lambda: persistence)
    monkeypatch.setattr(simple_transport_module.SimpleTransport, "get_instance", staticmethod(_get_transport))
    monkeypatch.setattr(
        orchestration_patterns_module,
        "_load_workflow_config",
        lambda workflow_name: {
            "config": {
                "max_turns": 4,
                "workflow_startup_mode": "AgentDriven",
                "initial_agent": "InterviewAgent" if interview_first else "PlannerAgent",
                "transition_graph": {
                    "transition_rules": [
                        {
                            "source_agent": "InterviewAgent",
                            "target_agent": "PlannerAgent",
                            "transition_type": "after_turn",
                        },
                        {
                            "source_agent": "PlannerAgent",
                            "target_agent": "SynthesisAgent",
                            "transition_type": "condition",
                            "condition_type": "context_equals",
                            "condition_key": "runtime_tasks_status",
                            "condition_value": "completed",
                        },
                        {
                            "source_agent": "PlannerAgent",
                            "target_agent": "terminate",
                            "transition_type": "after_turn",
                            "termination_reason": "workflow_failed",
                        },
                        {
                            "source_agent": "SynthesisAgent",
                            "target_agent": "terminate",
                            "transition_type": "after_turn",
                        },
                    ]
                },
            },
            "max_turns": 4,
            "workflow_startup_mode": "AgentDriven",
            "initial_agent_name": "InterviewAgent" if interview_first else "PlannerAgent",
        },
    )
    monkeypatch.setattr(
        task_batches_module,
        "load_task_batches_config",
        lambda workflow_name: parse_task_batches_config(
            {
                "version": 1,
                "conveyors": [
                    {
                        "id": "runtime_tasks",
                        "decomposition_agent": "PlannerAgent",
                        "execution_agents": ["WorkerAgent"],
                    }
                ],
            }
        ),
    )
    monkeypatch.setattr(structured_outputs_module, "load_workflow_structured_outputs", lambda workflow_name: ({}, {}))

    if reuse:
        from unittest.mock import AsyncMock

        batches = task_batches_module.load_task_batches_config("TaskBatchAlignmentSmoke")
        batches.batches[0].source.kind = "context_variable"
        batches.batches[0].source.path = "admitted_tasks"
        batches.batches[0].recovery = task_batches_module.TaskBatchRecovery(
            trigger_agent="RecoveryAgent", request_key="repair", outcome_key="outcome", status_key="repair_status",
            input_keys=["admitted_plan"],
        )
        monkeypatch.setattr(task_batches_module, "load_task_batches_config", lambda _: batches)

        async def readmit(*, context_variables):
            context_variables.set("admitted_tasks", [dict(task, task_prompt="changed")] if entry == "changed_rows" else [task])
            context_variables.set("admitted_plan", {"title": "changed" if entry == "changed_plan" else "original"})
            if entry == "missing_proof":
                context_variables.set("_mozaiks_admitted_task_batch_start", {"trigger_agent": "PlannerAgent"})
                return
            task_batches_module.admit_task_batch_start(
                context_variables, workflow_name="TaskBatchAlignmentSmoke", trigger_agent="PlannerAgent", plan_context_key="admitted_plan",
            )

        monkeypatch.setattr("mozaiksai.core.workflow.execution.lifecycle.get_lifecycle_manager", lambda _: SimpleNamespace(
            trigger_before_chat=readmit, execute_trigger=AsyncMock(),
        ))

    run = run_workflow_orchestration(
        workflow_name="TaskBatchAlignmentSmoke",
        app_id="app-1",
        chat_id="chat-1",
        user_id="user-1",
        initial_message="Build a campaign module.",
        agents_factory=_agents_factory,
        context_factory=create_context_container if reuse else lambda: {},
    )

    if entry == "missing_proof":
        with pytest.raises(ValueError, match="requires re-admission"):
            await run
        assert not worker_agent.context_seen and not planner_agent.context_seen and not persistence.completed
        return
    result = await run
    assert result is not None
    if reuse:
        assert not planner_agent.context_seen
        assert all(message["agent_name"] != "InterviewAgent" for message in persistence.assistant_messages)
    if entry in {"changed_rows", "changed_plan"}:
        assert result["failed"] and not worker_agent.context_seen and not synthesis_agent.context_seen
        assert not persistence.completed
        return
    if batch_fails:
        assert result["run_completed"] is False
        assert result["failed"] is True
        assert not synthesis_agent.context_seen
        assert not persistence.completed
        assert persistence.persisted_context["runtime_tasks_status"] == "failed"
        failure = persistence.persisted_context["runtime_tasks_results"]["_failed"]["module_contract"]
        assert "AG2 task lifecycle failed for task 'module_contract'" in failure["error"]
        assert any(event.get("phase") == "failed" for _, event in transport.events)
        return
    assert result["run_completed"] is True
    assert worker_agent.context_seen[0]["current_task_id"] == "module_contract"
    assert synthesis_agent.context_seen[0]["runtime_tasks_status"] == "completed"
    assert synthesis_agent.context_seen[0]["runtime_tasks_results"]["module_contract"]["summary"] == (
        "Worker used AG2 task lifecycle context."
    )
    prior = [] if reuse else (["InterviewAgent"] if interview_first else []) + ["PlannerAgent"]
    assert [message["agent_name"] for message in persistence.assistant_messages] == [*prior, "SynthesisAgent"]
    assert persistence.completed == [("chat-1", "app-1")]


@pytest.mark.anyio
async def test_task_batch_interview_retains_the_declared_ag2_pause_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Persistence:
        def __init__(self) -> None:
            self.assistant_messages: list[dict[str, Any]] = []

        async def load_run_events(self, *, chat_id: str, app_id: str) -> list[Any]:
            return []

        def project_run_events_to_messages(self, events: list[Any]) -> list[dict[str, Any]]:
            return []

        async def create_chat_session(self, **kwargs: Any) -> None:
            return None

        async def get_or_assign_cache_seed(self, chat_id: str, app_id: str) -> int:
            return 7

        async def fetch_chat_session_extra_context(
            self,
            *,
            chat_id: str,
            app_id: str,
            workflow_name: str,
            user_id: str,
        ) -> dict[str, Any]:
            assert workflow_name == "AgentGenerator"
            return {}

        async def persist_context_variables(
            self,
            *,
            chat_id: str,
            app_id: str,
            workflow_name: str,
            variables: dict[str, Any],
        ) -> None:
            assert workflow_name == "AgentGenerator"
            return None

        async def append_run_assistant_message(self, **kwargs: Any) -> None:
            self.assistant_messages.append(dict(kwargs))

        async def assert_chat_resumable(self, chat_id: str, app_id: str) -> None:
            pass

        async def mark_chat_failed(self, chat_id: str, app_id: str) -> bool:
            self.failed = (chat_id, app_id)
            return True

        async def mark_chat_completed(self, chat_id: str, app_id: str) -> bool:
            raise AssertionError("paused workflow must not be marked completed")

    class _Transport:
        def __init__(self) -> None:
            self.connections: dict[str, dict[str, Any]] = {}
            self.events: list[tuple[str, dict[str, Any]]] = []

        async def send_event_to_ui(self, event: dict[str, Any], chat_id: str) -> None:
            self.events.append((chat_id, dict(event)))

        def unregister_derived_context_manager(self, chat_id: str) -> None:
            return None

    persistence = _Persistence()
    transport = _Transport()
    network_calls: list[dict[str, Any]] = []

    async def _get_transport() -> _Transport:
        return transport

    async def _agents_factory(workflow_name: str, context: Any, cache_seed: int) -> dict[str, Agent]:
        return {
            "InterviewAgent": _DeterministicAgent("InterviewAgent", "{}"),
            "PackBuildCoordinator": _DeterministicAgent("PackBuildCoordinator", "{}"),
        }

    async def _network_phase(**kwargs: Any) -> SimpleNamespace:
        network_calls.append(dict(kwargs))
        return SimpleNamespace(
            status=RunStatus.PAUSED,
            error=None,
            context_variables=kwargs["context_variables"],
            structured_outputs=[],
            wal=[],
            agent_name_by_id={},
            channel_id="channel-preface",
            close_reason="awaiting_user_input",
            live_run=None,
        )

    async def _noop_task_batches(**kwargs: Any) -> None:
        return None

    monkeypatch.setattr(orchestration_patterns_module, "AG2PersistenceManager", lambda: persistence)
    monkeypatch.setattr(simple_transport_module.SimpleTransport, "get_instance", staticmethod(_get_transport))
    monkeypatch.setattr(orchestration_patterns_module, "_run_ag2_network_phase", _network_phase)
    monkeypatch.setattr(task_batches_module, "execute_task_batches_for_trigger", _noop_task_batches)
    monkeypatch.setattr(
        orchestration_patterns_module,
        "_load_workflow_config",
        lambda workflow_name: {
            "config": {
                "max_turns": 4,
                "workflow_startup_mode": "AgentDriven",
                "initial_agent": "InterviewAgent",
                "transition_graph": {
                    "transition_rules": [
                        {
                            "source_agent": "InterviewAgent",
                            "target_agent": "user",
                            "transition_type": "after_turn",
                        },
                        {
                            "source_agent": "user",
                            "target_agent": "PackBuildCoordinator",
                            "transition_type": "condition",
                            "condition_type": "context_equals",
                            "condition_key": "workflow_review_approved",
                            "condition_value": True,
                        },
                    ]
                },
            },
            "max_turns": 4,
            "workflow_startup_mode": "AgentDriven",
            "initial_agent_name": "InterviewAgent",
        },
    )
    monkeypatch.setattr(
        task_batches_module,
        "load_task_batches_config",
        lambda workflow_name: parse_task_batches_config(
            {
                "version": 1,
                "batches": [
                    {
                        "id": "workflow_generation_tasks",
                        "trigger_agent": "PackBuildCoordinator",
                        "source": {
                            "kind": "context_variable",
                            "path": "workflows_spec",
                            "task_model": "WorkflowInPack",
                        },
                        "worker": {
                            "mode": "ag2_agent",
                            "agent_field": "initial_agent",
                            "prompt_field": "initial_message",
                        },
                        "execution": {"concurrency": 1},
                        "result": {
                            "context_key": "workflow_bundle_results",
                            "status_key": "workflow_bundle_status",
                            "merge_strategy": "collect_task_outputs",
                        },
                    }
                ],
            }
        ),
    )
    monkeypatch.setattr(structured_outputs_module, "load_workflow_structured_outputs", lambda workflow_name: ({}, {}))

    result = await run_workflow_orchestration(
        workflow_name="AgentGenerator",
        app_id="app-1",
        chat_id="chat-preface",
        user_id="user-1",
        initial_message="Build a workflow.",
        agents_factory=_agents_factory,
        context_factory=lambda: {},
    )

    assert result is not None
    assert result["awaiting_user_input"] is True
    assert result["run_completed"] is False
    assert len(network_calls) == 1
    assert network_calls[0]["initial_agent_name"] == "InterviewAgent"
    assert network_calls[0]["transition_rules"][0]["target_agent"] == "user"


@pytest.mark.anyio
@pytest.mark.parametrize("old_text", [
    "earlier plain-text reply",
    '{"agent_message":"old","action_id":"manage_customer_plans"}',
    '{"agent_message":"old","action_id":"confirm_recommended_workflow"}',
])
@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("scoped_store", [False, True])
async def test_cold_advisor_reopen_treats_prior_replies_as_history(old_text, valid, scoped_store):
    from mozaiksai.core.workflow.outputs.structured import get_structured_outputs_for_workflow
    from tests.test_ag2_knowledge_store import _Collection, _store

    old = _DeterministicAgent("AdvisorAgent", old_text)
    store = _store(_Collection(heads=True), _Collection(), app_id="studio", chat_id="advisor-old") if scoped_store else (
        MemoryKnowledgeStore()
    )
    request = AG2NetworkRunnerRequest(
        workflow_name="StudioAdvisor", chat_id="advisor-old", app_id="studio", knowledge_store=store,
        initial_agent_name="AdvisorAgent", initial_message="question", idle_timeout_seconds=4.0,
        agents={"AdvisorAgent": old},
        transition_rules=[
            {"source_agent": "AdvisorAgent", "target_agent": "user", "transition_type": "after_turn"},
            {"source_agent": "user", "target_agent": "AdvisorAgent", "transition_type": "after_turn"},
        ],
    )
    original = await AG2NetworkRunner().run(request)
    try:
        assert original.status is RunStatus.PAUSED
        assert len(old.ask_calls) == 1
    finally:
        await original.live_run.close()
    answer = '{"agent_message":"fresh","action_id":null}' if valid else '{"unexpected":true}'
    current = _DeterministicAgent("AdvisorAgent", answer)
    registry = get_structured_outputs_for_workflow("StudioAdvisor")
    assert "AdvisorAgent" in registry
    reopened = await AG2NetworkRunner().run(replace(
        request, initial_message=None, resume_existing_only=True,
        agents={"AdvisorAgent": current}, structured_registry=registry,
    ))
    try:
        assert reopened.status is RunStatus.PAUSED, reopened.error
        assert reopened.channel_id == original.channel_id
        assert reopened.wal[:len(original.wal)] == original.wal
        assert not current.ask_calls and not reopened.structured_outputs
        assert reopened.committed_input_id is None
        result = await reopened.live_run.continue_with_user_message("another question")
        if valid and scoped_store:
            assert result.committed_input_id == result.wal[0]["envelope_id"]
        else:
            assert result.committed_input_id is None
        assert len(current.ask_calls) == 1
        if valid:
            assert result.status is RunStatus.PAUSED, result.error
            assert len(result.structured_outputs) == 1
            assert "fresh" in str(result.structured_outputs)
        else:
            assert result.status is RunStatus.FAILED
            assert result.error and not result.structured_outputs
    finally:
        if reopened.live_run is not None:
            await reopened.live_run.close()
