from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.tokens.guard import TokenUsageDecision, TokenUsageDenied
from tests import test_studio_overview_handoff as overview_fixture
from tests.import_utils import import_module_directly

_bridge_mod = import_module_directly("mozaiksai.core.transport.workflow_bridge")
_ag2_mod = import_module_directly("mozaiksai.core.adapters.ag2_orchestration")

WorkflowBridgeMixin = _bridge_mod.WorkflowBridgeMixin


@pytest.fixture
def background_run(monkeypatch):
    persistence = _FakePersistenceManager()
    transport = _DummyTransport(persistence)
    transport._workflow_spawn_semaphore = asyncio.Semaphore(1)
    adapter = _FakeAdapter()
    adapter.run = AsyncMock(return_value=SimpleNamespace(status=RunStatus.COMPLETED))
    dispatcher = SimpleNamespace(emit=AsyncMock())
    completed = Mock()
    events_module = import_module_directly("mozaiksai.core.events.unified_event_dispatcher")
    monkeypatch.setattr(events_module, "get_event_dispatcher", lambda: dispatcher)
    monkeypatch.setattr(_bridge_mod.session_registry, "complete_workflow", completed)
    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _name: {})
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: adapter)
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", AsyncMock(return_value={}))

    async def run():
        result = await transport._run_workflow_background(
            chat_id="chat-1", workflow_name="ValueEngine", app_id="app-1",
            user_id="user-1", ws_id=42, initial_message="Continue",
        )
        await asyncio.sleep(0)
        return result

    return SimpleNamespace(
        persistence=persistence, transport=transport, adapter=adapter,
        dispatcher=dispatcher, completed=completed, run=run,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", [1, 2])
async def test_background_terminal_rejection_preserves_error_without_completion(background_run, terminal_status):
    from mozaiksai.core.data.models import WorkflowStatus

    background_run.persistence.status = terminal_status

    result = await background_run.run()

    assert result == {
        "status": "error", "chat_id": "chat-1", "route": "terminal_session",
        "run_status": str(WorkflowStatus(terminal_status)),
        "error_code": "WORKFLOW_SESSION_TERMINAL",
    }
    background_run.dispatcher.emit.assert_awaited_once_with(
        "runtime.process_completed",
        {
            "chat_id": "chat-1", "workflow_name": "ValueEngine", "app_id": "app-1",
            "user_id": "user-1", "status": "failed", "route": "terminal_session",
            "run_status": result["run_status"], "error_code": "WORKFLOW_SESSION_TERMINAL",
        },
    )
    background_run.completed.assert_not_called()
    background_run.adapter.run.assert_not_awaited()
    assert background_run.persistence.completed == []
    assert background_run.persistence.status == terminal_status


@pytest.mark.asyncio
@pytest.mark.parametrize("run_status", list(RunStatus))
async def test_accepted_execution_leaves_the_outcome_event_to_its_run_complete_envelope(
    background_run, run_status
):
    """An accepted run must not be announced twice.

    Every accepted execution sends one run_complete envelope, and
    ``SimpleTransport.send_event_to_ui`` dispatches ``runtime.process_completed``
    from it. A second emission here made the journey handoff run twice and the
    duplicate start was refused as CHAT_LOCK_BUSY.
    """
    background_run.adapter.run.return_value = SimpleNamespace(status=run_status)

    result = await background_run.run()

    assert result["status"] == "success"
    assert result["run_status"] == run_status.value
    background_run.adapter.run.assert_awaited_once()
    background_run.dispatcher.emit.assert_not_awaited()
    if run_status == RunStatus.COMPLETED:
        background_run.completed.assert_called_once_with(42, "chat-1")
    else:
        background_run.completed.assert_not_called()


@pytest.mark.asyncio
async def test_background_execution_error_is_not_completion(background_run):
    background_run.adapter.run.side_effect = RuntimeError("execution refused")

    result = await background_run.run()

    assert result["status"] == "error"
    background_run.dispatcher.emit.assert_awaited_once_with(
        "runtime.process_completed",
        {
            "chat_id": "chat-1", "workflow_name": "ValueEngine", "app_id": "app-1",
            "user_id": "user-1", "status": "failed", "message": "Workflow execution failed",
        },
    )
    background_run.completed.assert_not_called()


class _LiveRunResult:
    def __init__(self, *, status: object) -> None:
        self.status = status
        self.agent_name_by_id = {"agent-1": "ValueInterviewAgent"}
        self.wal = [
            {
                "event_type": "ag2.packet",
                "sender_id": "agent-1",
                "envelope_id": "packet-1",
                "event_data": {"body": "I would start with founder validation."},
            }
        ]
        self.context_variables = {"target_user": "founders"}
        self.channel_id = "channel-1"
        self.close_reason = "awaiting_user_input"
        self.error = None


class _FakeLiveRun:
    def __init__(self, *, result: _LiveRunResult) -> None:
        self.result = result
        self.continued: list[dict[str, object]] = []

    async def continue_with_user_message(self, message: str, **kwargs):
        self.continued.append({"message": message, **kwargs})
        return self.result

    async def end_if_closed(self):
        return None


class _FakePersistenceManager:
    def __init__(self) -> None:
        self.run_user_messages: list[dict[str, object]] = []
        self.run_assistant_messages: list[dict[str, object]] = []
        self.persisted_context: list[dict[str, object]] = []
        self.completed: list[dict[str, str]] = []
        self.failed: list[dict[str, str]] = []
        self.status = 0
        self.resumable_run = False

    async def chat_has_resumable_run(
        self,
        chat_id: str,
        app_id: str,
        workflow_name: str | None = None,
    ) -> bool:
        return self.resumable_run

    async def assert_chat_resumable(self, chat_id: str, app_id: str) -> None:
        from mozaiksai.core.data.models import WorkflowStatus
        from mozaiksai.core.data.persistence.persistence_manager import ChatSessionTerminalError

        if self.status:
            raise ChatSessionTerminalError(WorkflowStatus(self.status))

    async def mark_chat_failed(self, chat_id: str, app_id: str) -> bool:
        self.failed.append({"chat_id": chat_id, "app_id": app_id})
        self.status = 2
        return True

    async def append_run_user_message(self, **kwargs):
        self.run_user_messages.append(kwargs)

    async def append_run_assistant_message(self, **kwargs):
        self.run_assistant_messages.append(kwargs)

    async def persist_context_variables(self, **kwargs):
        self.persisted_context.append(kwargs)

    async def mark_chat_completed(self, chat_id: str, app_id: str) -> bool:
        self.completed.append({"chat_id": chat_id, "app_id": app_id})
        return True


class _FakeAdapter:
    def __init__(self) -> None:
        self.run_requests: list[object] = []
        self.resume_requests: list[object] = []

    async def run(self, request):
        self.run_requests.append(request)
        return SimpleNamespace(status=SimpleNamespace(value="completed"))

    async def resume(self, request):
        self.resume_requests.append(request)
        return SimpleNamespace(status=SimpleNamespace(value="completed"))


class _DummyTransport(WorkflowBridgeMixin):
    def __init__(self, persistence_manager: _FakePersistenceManager) -> None:
        self._workflow_spawn_semaphore = None
        self._background_tasks = {}
        self.connections = {}
        self._derived_context_managers = {}
        self._persistence_manager = persistence_manager
        self.persisted_messages: list[dict[str, str | None]] = []
        self.errors: list[dict[str, str | None]] = []
        self.sent_ui_events: list[dict[str, object]] = []
        self._live_ag2_workflow_runs: dict[str, object] = {}

    def _get_or_create_persistence_manager(self):
        return self._persistence_manager

    async def process_incoming_user_message(
        self,
        *,
        chat_id: str,
        user_id: str | None,
        content: str,
        source: str = "http",
    ) -> None:
        self.persisted_messages.append(
            {
                "chat_id": chat_id,
                "user_id": user_id,
                "content": content,
                "source": source,
            }
        )

    async def send_error(
        self,
        error_message: str,
        error_code: str,
        chat_id: str,
        extra_data: dict | None = None,
    ) -> None:
        self.errors.append(
            {
                "error_message": error_message,
                "error_code": error_code,
                "chat_id": chat_id,
                "extra_data": extra_data,
            }
        )

    async def send_event_to_ui(self, event: dict[str, object], chat_id: str | None = None) -> None:
        self.sent_ui_events.append({"chat_id": chat_id, "event": event})
        if event.get("kind") == "run_complete" and chat_id:
            self.connections.setdefault(chat_id, {})["ui_run_complete_sent"] = True

    def register_live_ag2_workflow_run(self, chat_id: str, live_run: object) -> None:
        self._live_ag2_workflow_runs[chat_id] = live_run

    def get_live_ag2_workflow_run(self, chat_id: str) -> object | None:
        return self._live_ag2_workflow_runs.get(chat_id)

    def pop_live_ag2_workflow_run(self, chat_id: str) -> object | None:
        return self._live_ag2_workflow_runs.pop(chat_id, None)


@pytest.mark.asyncio
async def test_handle_user_input_from_api_starts_new_run_and_persists_user_message(monkeypatch) -> None:
    persistence_manager = _FakePersistenceManager()
    adapter = _FakeAdapter()
    transport = _DummyTransport(persistence_manager)

    async def _noop_apply_context_updates(**_kwargs):
        return {}

    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _workflow_name: {})
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: adapter)
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", _noop_apply_context_updates)

    result = await transport.handle_user_input_from_api(
        chat_id="chat-1",
        user_id="user-1",
        workflow_name="AppGenerator",
        message="Proceed with the refinement.",
        app_id="app-1",
    )

    assert result["status"] == "success"
    assert len(adapter.run_requests) == 1
    assert adapter.resume_requests == []
    assert transport.persisted_messages == [
        {
            "chat_id": "chat-1",
            "user_id": "user-1",
            "content": "Proceed with the refinement.",
            "source": "http",
        }
    ]
    assert persistence_manager.run_user_messages == [
        {
            "chat_id": "chat-1",
            "app_id": "app-1",
            "content": "Proceed with the refinement.",
            "metadata": {"source": "workflow_user", "user_id": "user-1"},
        }
    ]
    assert transport.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_change", [False, "warm", "cold"], ids=["restart", "change-model", "restart-after-change"])
async def test_handle_user_input_from_api_resumes_persisted_session_after_restart(monkeypatch, model_change) -> None:
    persistence_manager = _FakePersistenceManager()
    persistence_manager.resumable_run = True
    adapter = _FakeAdapter()
    transport = _DummyTransport(persistence_manager)
    live_run = _FakeLiveRun(result=_LiveRunResult(status=RunStatus.PAUSED))
    if model_change:
        from mozaiksai.core.data.persistence.persistence_manager import ChatModelPreference
        persistence_manager.assert_chat_resumable = AsyncMock(return_value=ChatModelPreference(None, True))
        persistence_manager.finish_chat_model_rebind = AsyncMock()
    if model_change == "warm":
        # Resetting to the workflow default still requires provider-specific agents.
        previous = SimpleNamespace(workflow_model="openai:previous", can_rebind_model=AsyncMock(return_value=True))
        transport.register_live_ag2_workflow_run("chat-1", previous)

    async def _restore_channel(request):
        adapter.resume_requests.append(request)
        assert persistence_manager.run_user_messages == []
        assert transport.persisted_messages == []
        transport.register_live_ag2_workflow_run("chat-1", live_run)
        return SimpleNamespace(status=RunStatus.PAUSED)

    context_updates = AsyncMock(return_value={"target_user": "founders"})
    monkeypatch.setattr(adapter, "resume", _restore_channel)
    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _workflow_name: {})
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: adapter)
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", context_updates)

    result = await transport.handle_user_input_from_api(
        chat_id="chat-1",
        user_id="user-1",
        workflow_name="ExistingAppDiscovery",
        message="Yes, the indexed readout matches the current app. NEXT",
        app_id="app-1",
    )

    assert result["status"] == "success"
    assert result["route"] == "live_ag2_network"
    assert adapter.run_requests == []
    assert len(adapter.resume_requests) == 1
    assert adapter.resume_requests[0].extra == ({"rebind_model": True} if model_change else {})
    if model_change:
        persistence_manager.finish_chat_model_rebind.assert_awaited_once_with("chat-1", "app-1", None)
    assert live_run.continued == [{
        "message": "Yes, the indexed readout matches the current app. NEXT",
        "context_updates": {"target_user": "founders"},
    }]
    context_updates.assert_awaited_once()
    assert persistence_manager.run_user_messages == [
        {
            "chat_id": "chat-1",
            "app_id": "app-1",
            "content": "Yes, the indexed readout matches the current app. NEXT",
            "metadata": {"source": "workflow_user", "user_id": "user-1"},
        }
    ]
    assert transport.persisted_messages == [
        {
            "chat_id": "chat-1",
            "user_id": "user-1",
            "content": "Yes, the indexed readout matches the current app. NEXT",
            "source": "http",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("durable,idle,rebuild_ok", [(False, True, True), (True, False, True), (True, True, False)])
async def test_unsafe_model_switch_keeps_original_channel_and_does_not_run(monkeypatch, durable, idle, rebuild_ok):
    persistence = _FakePersistenceManager()
    persistence.resumable_run = durable
    transport = _DummyTransport(persistence)
    original = SimpleNamespace(workflow_model="openai:previous", can_rebind_model=AsyncMock(return_value=idle))
    transport.register_live_ag2_workflow_run("chat-1", original)
    adapter = _FakeAdapter()
    adapter.resume = AsyncMock(return_value=SimpleNamespace(status=RunStatus.FAILED))
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: adapter)
    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _name: {})

    result = await transport.handle_user_input_from_api("chat-1", "user", "MyWorkflow", "Continue", "app")

    assert result["error_code"] == "WORKFLOW_MODEL_UNAVAILABLE"
    assert transport.get_live_ag2_workflow_run("chat-1") is original
    assert not adapter.run_requests
    assert adapter.resume.await_count == (0 if rebuild_ok else 1)
    assert not transport.persisted_messages
    assert not persistence.failed


@pytest.mark.asyncio
async def test_removed_model_is_recoverable_before_user_input_is_admitted(monkeypatch):
    from mozaiksai.core.data.persistence.persistence_manager import ChatModelPreference
    from mozaiksai.core.workflow import llm_config

    persistence = _FakePersistenceManager()
    persistence.assert_chat_resumable = AsyncMock(return_value=ChatModelPreference("openai:removed", False))
    transport = _DummyTransport(persistence)
    monkeypatch.setattr(llm_config, "workflow_model_catalog", AsyncMock(return_value=(None, {})))
    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _name: {})

    result = await transport.handle_user_input_from_api("chat-1", "user", "MyWorkflow", "Continue", "app")

    assert result["error_code"] == "WORKFLOW_MODEL_UNAVAILABLE"
    assert not transport.persisted_messages
    assert not persistence.failed


@pytest.mark.asyncio
async def test_background_model_rejection_leaves_journey_and_input_untouched(background_run, monkeypatch):
    from mozaiksai.core.data.persistence.persistence_manager import ChatModelPreference
    from mozaiksai.core.workflow import llm_config

    background_run.persistence.assert_chat_resumable = AsyncMock(return_value=ChatModelPreference("removed:model", True))
    monkeypatch.setattr(llm_config, "workflow_model_catalog", AsyncMock(return_value=(None, {})))
    result = await background_run.run()

    assert result["error_code"] == "WORKFLOW_MODEL_UNAVAILABLE"
    background_run.dispatcher.emit.assert_not_awaited()
    background_run.adapter.run.assert_not_awaited()
    assert not background_run.persistence.run_user_messages
    assert not background_run.persistence.failed


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_status", [RunStatus.FAILED, RunStatus.COMPLETED, RunStatus.PAUSED])
async def test_recovery_without_waiting_channel_refuses_new_message(monkeypatch, recovery_status) -> None:
    persistence = _FakePersistenceManager()
    persistence.resumable_run = True
    transport = _DummyTransport(persistence)
    adapter = _FakeAdapter()
    adapter.resume = AsyncMock(return_value=SimpleNamespace(status=recovery_status))
    context_updates = AsyncMock(return_value={})
    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _name: {})
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: adapter)
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", context_updates)

    result = await transport.handle_user_input_from_api(
        chat_id="chat-1", user_id="user-1", workflow_name="ValueEngine",
        message="Do not lose this reply", app_id="app-1",
    )

    assert result["status"] == "error"
    assert result["error_code"] == "WORKFLOW_EXECUTION_FAILED"
    adapter.resume.assert_awaited_once()
    assert adapter.run_requests == []
    assert persistence.run_user_messages == []
    assert transport.persisted_messages == []
    context_updates.assert_not_awaited()
    assert transport.errors[-1]["error_code"] == "WORKFLOW_EXECUTION_FAILED"


@pytest.mark.asyncio
async def test_explicit_recovery_without_text_does_not_deliver_input(monkeypatch) -> None:
    persistence = _FakePersistenceManager()
    transport = _DummyTransport(persistence)
    adapter = _FakeAdapter()
    adapter.resume = AsyncMock(return_value=SimpleNamespace(status=RunStatus.PAUSED))
    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _name: {})
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: adapter)

    result = await transport.handle_user_input_from_api(
        chat_id="chat-1", user_id="user-1", workflow_name="ValueEngine",
        message=None, app_id="app-1", initial_agent_name_override="ValueInterviewAgent",
    )

    assert result["status"] == "success"
    assert result["route"] == "workflow_resume"
    adapter.resume.assert_awaited_once()
    assert adapter.run_requests == []
    assert persistence.run_user_messages == []
    assert transport.persisted_messages == []


@pytest.mark.asyncio
async def test_handle_user_input_from_api_prefers_live_ag2_network_channel(monkeypatch) -> None:
    persistence_manager = _FakePersistenceManager()
    transport = _DummyTransport(persistence_manager)
    live_run = _FakeLiveRun(result=_LiveRunResult(status=RunStatus.PAUSED))
    transport.register_live_ag2_workflow_run("chat-1", live_run)

    async def _context_updates(**_kwargs):
        return {"target_user": "founders"}

    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _workflow_name: {})
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", _context_updates)

    result = await transport.handle_user_input_from_api(
        chat_id="chat-1",
        user_id="user-1",
        workflow_name="ValueEngine",
        message="founders validating launch demand",
        app_id="app-1",
    )

    assert result["status"] == "success"
    assert result["route"] == "live_ag2_network"
    assert live_run.continued == [
        {
            "message": "founders validating launch demand",
            "context_updates": {"target_user": "founders"},
        }
    ]
    assert persistence_manager.run_user_messages == [
        {
            "chat_id": "chat-1",
            "app_id": "app-1",
            "content": "founders validating launch demand",
            "metadata": {"source": "workflow_user", "user_id": "user-1"},
        }
    ]
    assert persistence_manager.run_assistant_messages == [
        {
            "chat_id": "chat-1",
            "app_id": "app-1",
            "content": "I would start with founder validation.",
            "agent_name": "ValueInterviewAgent",
            "idempotency_key": "wal:channel-1:packet-1:text",
            "metadata": {"source": "ag2_network_wal", "channel_id": "channel-1"},
        }
    ]
    assert persistence_manager.persisted_context == [
        {
            "chat_id": "chat-1",
            "app_id": "app-1",
            "workflow_name": "ValueEngine",
            "variables": {"target_user": "founders"},
        }
    ]
    assert transport.get_live_ag2_workflow_run("chat-1") is live_run
    assert [entry["event"]["kind"] for entry in transport.sent_ui_events] == [
        "chat.text",
        "awaiting_reply",
        "run_complete",
    ]


@pytest.mark.asyncio
async def test_live_ag2_context_persistence_failure_propagates(monkeypatch) -> None:
    class _FailingPersistenceManager(_FakePersistenceManager):
        async def persist_context_variables(self, **kwargs):
            self.persisted_context.append(kwargs)
            raise RuntimeError("context update failed")

    persistence_manager = _FailingPersistenceManager()
    transport = _DummyTransport(persistence_manager)
    live_run = _FakeLiveRun(result=_LiveRunResult(status=RunStatus.PAUSED))

    async def _context_updates(**_kwargs):
        return {}

    monkeypatch.setattr(transport, "_apply_user_text_context_updates", _context_updates)

    with pytest.raises(RuntimeError, match="context update failed"):
        await transport._continue_live_ag2_workflow_run(
            live_run=live_run,
            chat_id="chat-1",
            user_id="user-1",
            workflow_name="ValueEngine",
            message="continue",
            app_id="app-1",
        )

    assert persistence_manager.persisted_context == [
        {
            "chat_id": "chat-1",
            "app_id": "app-1",
            "workflow_name": "ValueEngine",
            "variables": {"target_user": "founders"},
        }
    ]


@pytest.mark.asyncio
async def test_user_text_context_fetch_failure_propagates() -> None:
    class _FailingFetchPersistenceManager(_FakePersistenceManager):
        async def fetch_chat_session_extra_context(self, **_kwargs):
            raise RuntimeError("context fetch failed")

    transport = _DummyTransport(_FailingFetchPersistenceManager())

    with pytest.raises(RuntimeError, match="context fetch failed"):
        await transport._apply_user_text_context_updates(
            chat_id="chat-1",
            workflow_name="ValueEngine",
            app_id="app-1",
            user_input="continue",
        )


@pytest.mark.asyncio
async def test_user_text_context_update_failure_propagates() -> None:
    class _FailingUpdatePersistenceManager(_FakePersistenceManager):
        async def persist_context_variables(self, **kwargs):
            self.persisted_context.append(kwargs)
            raise RuntimeError("context update failed")

    class _DerivedContextManager:
        def apply_user_text(self, _candidate: str) -> dict[str, str]:
            return {"target_user": "founders"}

    persistence_manager = _FailingUpdatePersistenceManager()
    transport = _DummyTransport(persistence_manager)
    transport._derived_context_managers["chat-1"] = _DerivedContextManager()

    with pytest.raises(RuntimeError, match="context update failed"):
        await transport._apply_user_text_context_updates(
            chat_id="chat-1",
            workflow_name="ValueEngine",
            app_id="app-1",
            user_input="founders",
        )

    assert persistence_manager.persisted_context == [
        {
            "chat_id": "chat-1",
            "app_id": "app-1",
            "workflow_name": "ValueEngine",
            "variables": {"target_user": "founders"},
        }
    ]


@pytest.mark.asyncio
async def test_handle_user_input_from_api_emits_synthetic_run_complete_for_completed_run(monkeypatch) -> None:
    persistence_manager = _FakePersistenceManager()
    adapter = _FakeAdapter()
    transport = _DummyTransport(persistence_manager)
    transport.connections["chat-1"] = {}

    async def _noop_apply_context_updates(**_kwargs):
        return {}

    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _workflow_name: {})
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: adapter)
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", _noop_apply_context_updates)

    result = await transport.handle_user_input_from_api(
        chat_id="chat-1",
        user_id="user-1",
        workflow_name="AppGenerator",
        message="Proceed with the refinement.",
        app_id="app-1",
    )

    assert result["status"] == "success"
    assert transport.sent_ui_events == [
        {
            "chat_id": "chat-1",
            "event": {
                "kind": "run_complete",
                "agent": "AppGenerator",
                "chat_id": "chat-1",
                "status": 1,
                "reason": "finished",
                "awaiting_user_input": False,
                "metadata": {"source": "workflow_bridge.synthetic_completion"},
            },
        }
    ]


@pytest.mark.asyncio
async def test_handle_user_input_from_api_skips_synthetic_run_complete_when_already_sent(monkeypatch) -> None:
    persistence_manager = _FakePersistenceManager()
    adapter = _FakeAdapter()
    transport = _DummyTransport(persistence_manager)
    transport.connections["chat-1"] = {"ui_run_complete_sent": True}

    async def _noop_apply_context_updates(**_kwargs):
        return {}

    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _workflow_name: {})
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: adapter)
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", _noop_apply_context_updates)

    result = await transport.handle_user_input_from_api(
        chat_id="chat-1",
        user_id="user-1",
        workflow_name="AppGenerator",
        message="Proceed with the refinement.",
        app_id="app-1",
    )

    assert result["status"] == "success"
    assert transport.sent_ui_events == []


@pytest.mark.asyncio
async def test_handle_user_input_from_api_surfaces_token_denial_with_structured_metadata(monkeypatch) -> None:
    """TokenUsageDenied must surface as INSUFFICIENT_TOKENS, not WORKFLOW_EXECUTION_FAILED."""
    persistence_manager = _FakePersistenceManager()
    transport = _DummyTransport(persistence_manager)

    class _DenyingAdapter:
        async def run(self, request):
            raise TokenUsageDenied(
                TokenUsageDecision(
                    allowed=False,
                    reason="insufficient_balance",
                    error_code="INSUFFICIENT_TOKENS",
                    wallet_id="ai_tokens",
                    balance=0,
                    required_tokens=1,
                    recovery_action="top_up_tokens",
                    billing_route="/billing",
                )
            )

        async def resume(self, request):
            return SimpleNamespace(status=SimpleNamespace(value="completed"))

    async def _noop_apply_context_updates(**_kwargs):
        return {}

    monkeypatch.setattr(_bridge_mod, "get_workflow_lifecycle_hooks", lambda _workflow_name: {})
    monkeypatch.setattr(_ag2_mod, "get_ag2_adapter", lambda: _DenyingAdapter())
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", _noop_apply_context_updates)

    result = await transport.handle_user_input_from_api(
        chat_id="chat-deny",
        user_id="user-1",
        workflow_name="AppGenerator",
        message="Run the AI workflow.",
        app_id="app-1",
    )

    assert result["status"] == "error"
    assert result["message"] == "Insufficient token balance"
    assert len(transport.errors) == 1
    err = transport.errors[0]
    assert err["error_code"] == "INSUFFICIENT_TOKENS"
    assert err["chat_id"] == "chat-deny"
    assert err["extra_data"] is not None
    assert err["extra_data"].get("error_code") == "INSUFFICIENT_TOKENS"
    assert err["extra_data"].get("wallet_id") == "ai_tokens"
    assert err["extra_data"].get("recovery_action") == "top_up_tokens"
    assert err["extra_data"].get("billing_route") == "/billing"



# Use the real protected session and host inputs, with no provider or host registration.
bridge, case = overview_fixture.bridge, overview_fixture.case
review, owner, source = overview_fixture.review, overview_fixture.owner, overview_fixture.source


def _advisor_reply():
    from mozaiksai.core.adapters.ag2_network_runner import AG2NetworkRunnerResult

    data = {"agent_message": "Review this rebuild.", "action_id": "confirm_recommended_workflow"}
    result = AG2NetworkRunnerResult(
        status=RunStatus.PAUSED, close_reason="awaiting_user_input", app_id="host", chat_id="advisor",
        workflow_name="StudioAdvisor", channel_id="channel", committed_input_id="sent", input_accepted=True,
        context_variables={"project_verified": True, "project_registry_id": "registry"},
        structured_outputs=[{"agent": "AdvisorAgent", "model_name": "AdvisorReply", "structured_data": data}],
        agent_name_by_id={"u": "user", "f": "ProjectFactsAgent", "a": "AdvisorAgent"},
    )
    for sender, identity, parent, body in [
        ("u", "sent", None, {"text": "Private detail"}),
        ("f", "facts", "sent", {"body": "facts"}),
        ("a", "reply", "facts", {"body": dict(data)}),
    ]:
        result.wal.append({
            "event_type": "ag2.msg.text" if sender == "u" else "ag2.packet", "event_data": body,
            "channel_id": "channel", "sender_id": sender, "envelope_id": identity, "causation_id": parent,
        })
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "reopen", "channel", "reply", "old_facts", "old_user", "older_output", "revoked", "unverified", "duplicate",
])
async def test_no_review_from_unauthorized_or_uncommitted_advisor_reply(bridge, fault):
    from mozaiksai.core.session.overview import committed_overview_turn

    result = _advisor_reply()
    if fault == "reopen":
        result.committed_input_id = None
    elif fault == "channel":
        result.wal[-1]["channel_id"] = "other"
    elif fault == "reply":
        result.wal[-1]["event_data"]["body"] = {"action_id": "confirm_recommended_workflow"}
    elif fault == "old_facts":
        result.wal[-1]["causation_id"] = "other"
    elif fault == "old_user":
        result.wal[1]["causation_id"] = "other"
    elif fault == "older_output":
        result.structured_outputs[0]["structured_data"]["agent_message"] = "Old message."
    elif fault == "revoked":
        bridge.case.chats["advisor"]["user_id"] = "other"
    elif fault == "unverified":
        result.context_variables["project_verified"] = False
    elif fault == "duplicate":
        result.wal.append(result.wal[-1])
    assert await committed_overview_turn(
        result, **bridge.case.args, chat_id="advisor", message="Private detail", persistence=bridge.case.router._persistence,
    ) is None
    assert not bridge.case.sessions._docs and not bridge.case.allocations


@pytest.mark.asyncio
async def test_fresh_advisor_turn_and_protection_share_one_write(bridge, monkeypatch):
    from dataclasses import replace

    from mozaiksai.core.dashboard.actions import OverviewUnavailable
    from mozaiksai.core.session.overview import committed_overview_turn

    c = bridge.case
    pm = _FakePersistenceManager()
    monkeypatch.setattr(pm, "_coll", c.router._persistence._coll, raising=False)
    transport = _DummyTransport(pm)
    monkeypatch.setattr(transport, "_apply_user_text_context_updates", AsyncMock(return_value={}))
    live = _FakeLiveRun(result=_advisor_reply())
    transport.register_live_ag2_workflow_run("advisor", live)
    message = "Private detail"
    turn = await committed_overview_turn(
        live.result, **c.args, chat_id="advisor", message=message, persistence=pm,
    )
    admission = bridge.admission()
    bound = await replace(bridge.handoff, change_id="change")._load(
        bridge.owner, "dashboard", "confirm_recommended_workflow",
    )

    async def write(current):
        await c.router.persist_revision_intent(
            trigger=admission.trigger, decision=admission.decision, pending_harness_decision=admission.pending,
            overview_scope=bound.scope, overview_turn=current,
        )

    for invalid in (replace(turn, question="other"), replace(turn, chat_id="other"), replace(turn, user_id="other")):
        with pytest.raises(OverviewUnavailable):
            await write(invalid)
    assert not c.sessions._docs
    original = c.sessions.insert_one

    async def lost_ack(document):
        await original(document)
        raise ConnectionError("post-commit")

    monkeypatch.setattr(c.sessions, "insert_one", lost_ack)
    transport.on_committed_overview_turn = AsyncMock(side_effect=write)
    result = await transport.handle_user_input_from_api(
        **c.args, chat_id="advisor", message=message, workflow_name="StudioAdvisor",
    )
    assert result["status"] == "success" and result["input_accepted"] is True
    assert result["run_status"] == "paused" and result["overview_outcome"] == "unconfirmed"
    assert not pm.failed and not transport.errors and len(live.continued) == 1
    # The durable trace is distinct from the single user-visible message.
    visible = [e["event"]["content"] for e in transport.sent_ui_events
               if e["event"].get("agent") == "AdvisorAgent" and e["event"].get("kind") == "chat.text"]
    assert visible == ["Review this rebuild."], visible
    assert sum(m["idempotency_key"] == "wal:channel:reply:text" for m in pm.run_assistant_messages) == 1
    transport.on_committed_overview_turn.assert_awaited_once_with(turn)
    assert turn.key == "advisor:channel:AdvisorAgent:facts"
    row = c.sessions._docs[c.review.session_id]
    assert list(row["overview_turns"].values()) == ["change"]
    proof = row["overview_guard"]["turn"]
    assert (proof["human"], proof["facts"], proof["reply"]) == ("sent", "facts", "reply")
    assert message not in str(proof)
    with pytest.raises(ValueError):
        await write(turn)
    view = await bridge.handoff.read()
    choice = overview_fixture.OverviewSelection(action_id=view["action_id"], version=view["version"])
    assert await bridge.handoff.answer(choice, accepted=False) == {"state": "idle"}
    # Another decision ID for the same committed human input cannot revive a dismissed suggestion.
    c.changes["another"] = c.changes["change"].model_copy(update={"id": "another"}, deep=True)
    admission.pending.decision_id = admission.pending.change_request_id = "another"
    admission.pending.trigger_payload["change_request_id"] = "another"
    admission.decision.context_seed["change_request_id"] = "another"
    with pytest.raises(ValueError, match="Session changed"):
        await write(turn)
    assert not c.allocations and (await bridge.handoff.read())["state"] == "idle"
    # A foreign row with the same key must not be adopted by this target.
    fresh = replace(turn, human="new", facts="new-facts", reply="new-reply")
    target = row["target_app_id"]
    row["target_app_id"] = "foreign"
    with pytest.raises(ValueError):
        await write(fresh)
    row["target_app_id"] = target
    assert "overview_guard" not in row
    await write(fresh)
    assert sorted(row["overview_turns"].values()) == ["another", "change"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mongo", [False, True], ids=["collection", "mongo"])
async def test_competing_fresh_advisor_proposals_have_one_winner(bridge, monkeypatch, mongo):
    import os
    from dataclasses import replace
    from datetime import UTC, datetime
    from uuid import uuid4

    from motor.motor_asyncio import AsyncIOMotorClient

    from mozaiksai.core.session.overview import committed_overview_turn

    c = bridge.case
    client = None
    coll = c.sessions
    if mongo:
        uri = os.getenv("MONGO_URI")
        if not uri:
            if os.getenv("MOZAIKS_REQUIRE_REAL_MONGO"):
                pytest.fail("Real Mongo required")
            pytest.skip("MONGO_URI is not configured")
        client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=1500)
        db = client["overview_turn_" + uuid4().hex]
        coll = db.SessionRouterState
        c.router._persistence._named["SessionRouterState"] = coll
    try:
        scope = (await replace(bridge.handoff, change_id="change")._load(
            bridge.owner, "dashboard", "confirm_recommended_workflow",
        )).scope
        sid = c.review.session_id
        await coll.insert_one({
            "_id": sid, **c.args, "target_app_id": scope.binding.target_app_id, "updated_at": datetime.now(UTC),
            "pending_harness_decision": None, "pending_transition_id": None,
        })
        turn = await committed_overview_turn(
            _advisor_reply(), **c.args, chat_id="advisor", message="Private detail", persistence=c.router._persistence,
        )
        assert turn is not None
        barrier = asyncio.Barrier(2)
        update = coll.update_one

        async def contend(*args, **kwargs):
            await asyncio.wait_for(barrier.wait(), timeout=5)
            return await update(*args, **kwargs)

        monkeypatch.setattr(coll, "update_one", contend)

        async def propose():
            admitted = bridge.admission()
            await c.router.persist_revision_intent(
                trigger=admitted.trigger, decision=admitted.decision, pending_harness_decision=admitted.pending,
                overview_scope=scope, overview_turn=turn,
            )

        outcomes = await asyncio.gather(propose(), propose(), return_exceptions=True)
        assert outcomes.count(None) == 1 and sum(isinstance(r, ValueError) for r in outcomes) == 1
        saved = await coll.find_one({"_id": sid})
        assert list(saved["overview_turns"].values()) == ["change"]
        assert saved["overview_guard"]["turn"]["human"] == turn.human
        assert saved["pending_harness_decision"]["decision_id"] == "change"
        assert not c.allocations
    finally:
        if client is not None:
            await client.drop_database(db.name)
            client.close()
