"""A journey-spawned run waiting for a person must not hold the parallel-workflow cap.

Live builds 78 and 79 (#1198) stalled at ThemeCapture, the first spawned step,
and never ran an agent turn. The four builds before them had each ended on
AppGenerator's AppWorkbench, a UI tool that waits for the person, and so held
all four slots of MOZAIKS_MAX_PARALLEL_WORKFLOWS for as long as the server ran.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from unittest.mock import Mock

import pytest

from mozaiksai.core.transport.ui_tools import UIToolsMixin
from tests.import_utils import import_module_directly

_bridge_mod = import_module_directly("mozaiksai.core.transport.workflow_bridge")


class _Transport(_bridge_mod.WorkflowBridgeMixin, UIToolsMixin):
    """The two SimpleTransport mixins this change joins, with the run stubbed."""

    _instance = None

    def __init__(self, cap: int) -> None:
        self._workflow_spawn_semaphore = asyncio.Semaphore(cap)
        self.pending_tool_call_responses = {}
        self._buffered_tool_call_responses = {}
        self._ui_tool_metadata = {}
        self._resolved_tool_call_ids = {}
        self._derived_context_managers = {}
        self.connections = {}
        self._background_tasks = {}
        self.started: list[str] = []
        type(self)._instance = self

    @classmethod
    async def get_instance(cls):
        return cls._instance

    async def send_event_to_ui(self, event, chat_id=None):
        return None

    async def _persist_ui_tool_state(self, **kwargs):
        return None

    async def handle_user_input_from_api(self, *, chat_id, workflow_name, **_kwargs):
        self.started.append(chat_id)
        if workflow_name == "AppGenerator":
            # The run's last tool waits for the person, as AppWorkbench does.
            await type(self).wait_for_tool_call_response(f"workbench-{chat_id}", timeout=None, chat_id=chat_id)
        return {"status": "success", "run_status": "completed"}


def _spawn(transport: _Transport, chat_id: str, workflow_name: str) -> asyncio.Task:
    return asyncio.create_task(
        transport._run_workflow_background(
            chat_id=chat_id, workflow_name=workflow_name, app_id="app-1", user_id="user-1", ws_id=1,
        )
    )


async def _until(condition, *, timeout: float = 1.0) -> None:
    async def _poll():
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout)


async def _assert_free_slots(semaphore: asyncio.Semaphore, count: int) -> None:
    """Exactly ``count`` slots are free: never fewer (a leak), never more (a double release)."""
    for _ in range(count):
        await asyncio.wait_for(semaphore.acquire(), 0.5)
    assert semaphore.locked()
    for _ in range(count):
        semaphore.release()


@pytest.mark.asyncio
async def test_a_build_waiting_on_its_final_screen_does_not_block_the_next_build() -> None:
    transport = _Transport(cap=1)

    waiting = _spawn(transport, "build-1", "AppGenerator")
    await _until(lambda: ("build-1", "workbench-build-1") in transport.pending_tool_call_responses)
    following = _spawn(transport, "build-2", "ThemeCapture")

    # The second build starts and finishes while the first waits for its person.
    await asyncio.wait_for(following, 1.0)
    assert transport.started == ["build-1", "build-2"]
    assert not waiting.done()

    transport.pending_tool_call_responses[("build-1", "workbench-build-1")].set_result({"status": "closed"})
    await asyncio.wait_for(waiting, 1.0)
    await _assert_free_slots(transport._workflow_spawn_semaphore, 1)
    assert transport._spawn_permits() == {}


@pytest.mark.asyncio
async def test_a_run_that_never_waits_returns_its_slot_exactly_once() -> None:
    transport = _Transport(cap=2)

    await asyncio.wait_for(_spawn(transport, "chat-1", "ThemeCapture"), 1.0)
    await asyncio.wait_for(_spawn(transport, "chat-2", "ThemeCapture"), 1.0)

    await _assert_free_slots(transport._workflow_spawn_semaphore, 2)
    assert transport._spawn_permits() == {}


@pytest.mark.asyncio
async def test_a_response_already_waiting_keeps_the_slot(caplog) -> None:
    """With the reply already buffered there is no wait, so the slot stays with the run."""
    transport = _Transport(cap=1)
    transport._buffered_tool_call_responses[("build-1", "workbench-build-1")] = {"status": "closed"}

    with caplog.at_level(logging.INFO):
        await asyncio.wait_for(_spawn(transport, "build-1", "AppGenerator"), 1.0)

    assert "WORKFLOW_SPAWN_PERMIT_RELEASED" not in caplog.text
    await _assert_free_slots(transport._workflow_spawn_semaphore, 1)


@pytest.mark.asyncio
async def test_release_frees_a_held_slot_once_and_ignores_other_chats(caplog) -> None:
    transport = _Transport(cap=1)

    with caplog.at_level(logging.INFO):
        async with transport._hold_spawn_permit("chat-1"):
            assert transport._workflow_spawn_semaphore.locked()
            assert transport.release_spawn_permit("other-chat") is False
            assert transport.release_spawn_permit(None) is False
            assert transport._workflow_spawn_semaphore.locked()
            assert transport.release_spawn_permit("chat-1") is True
            assert transport.release_spawn_permit("chat-1") is False
            await _assert_free_slots(transport._workflow_spawn_semaphore, 1)

    assert caplog.text.count("WORKFLOW_SPAWN_PERMIT_RELEASED chat=chat-1 reason=awaiting_ui_response") == 1
    # Leaving the run after an early release does not free a second slot.
    await _assert_free_slots(transport._workflow_spawn_semaphore, 1)
    assert transport._spawn_permits() == {}


@pytest.mark.asyncio
async def test_a_slot_is_freed_on_the_loop_that_owns_it() -> None:
    """UI tool waits can run on another loop or thread; asyncio objects are not thread-safe."""
    owner = asyncio.get_running_loop()
    semaphore, other_loop = Mock(), Mock()

    _bridge_mod._SpawnPermit(semaphore, owner).release()
    semaphore.release.assert_called_once_with()

    semaphore.reset_mock()
    from_thread = _bridge_mod._SpawnPermit(semaphore, other_loop)
    worker = threading.Thread(target=from_thread.release)
    worker.start()
    worker.join(1.0)
    semaphore.release.assert_not_called()
    other_loop.call_soon_threadsafe.assert_called_once_with(semaphore.release)
