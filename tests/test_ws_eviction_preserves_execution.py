"""Evicting a stale WebSocket releases only that socket's resources.

When a client reconnects, double-navigates, or races a sequence transition, a
second WebSocket arrives for the same chat_id. ``handle_websocket`` evicts the
stale connection so the old receive loop's ``finally`` cannot delete the new
slot. A paused workflow behind the chat lives in the transport's live AG2 run
registry, which connection cleanup does not touch; see issue #576.
"""

from __future__ import annotations

import asyncio

import pytest

from mozaiksai.core.transport.simple_transport import SimpleTransport


class _ClosedWebSocket:
    """A socket the client has already gone away from."""

    def __init__(self) -> None:
        self.close_calls: list[int] = []

    async def close(self, code: int = 1000) -> None:
        self.close_calls.append(code)

    async def send_json(self, payload: dict) -> None:  # pragma: no cover - must not be reached
        raise RuntimeError("Unexpected ASGI message 'websocket.send', after sending 'websocket.close'")


def _transport() -> SimpleTransport:
    return SimpleTransport.__new__(SimpleTransport)


def _seed(transport: SimpleTransport, chat_id: str, ws: object, ws_id: int) -> None:
    transport.connections = {chat_id: {"websocket": ws, "ws_id": ws_id, "active": True}}
    transport._message_queues = {chat_id: []}
    transport._heartbeat_tasks = {}
    transport._live_ag2_workflow_runs = {}


async def _stop_heartbeat(_chat_id: str) -> None:
    return None


@pytest.mark.asyncio
async def test_eviction_releases_socket_scoped_resources_and_keeps_the_live_run() -> None:
    transport = _transport()
    chat_id = "chat-evict"
    _seed(transport, chat_id, _ClosedWebSocket(), ws_id=222)
    transport._message_queues[chat_id] = [{"type": "chat.message", "data": {}}]
    stopped: list[str] = []

    async def _stop(cid: str) -> None:
        stopped.append(cid)

    transport._stop_heartbeat = _stop  # type: ignore[method-assign]
    live_run = object()
    transport.register_live_ag2_workflow_run(chat_id, live_run)

    await transport._cleanup_connection(chat_id)

    assert chat_id not in transport.connections, "the dead socket must be released"
    assert chat_id not in transport._message_queues, "its queued messages must not be replayed"
    assert stopped == [chat_id], "its heartbeat must stop"
    assert transport.get_live_ag2_workflow_run(chat_id) is live_run


@pytest.mark.asyncio
async def test_guarded_cleanup_after_takeover_leaves_the_new_owner_alone() -> None:
    """The existing ws_id guard must keep working."""
    transport = _transport()
    chat_id = "chat-raced"
    _seed(transport, chat_id, _ClosedWebSocket(), ws_id=999)
    transport._stop_heartbeat = _stop_heartbeat  # type: ignore[method-assign]

    # The losing socket's finally-block cleanup arrives after a new owner took
    # the slot; it must not touch anything.
    await transport._cleanup_connection(chat_id, ws_id=444)

    assert chat_id in transport.connections
    assert transport._message_queues == {chat_id: []}


def test_asyncio_marker_available() -> None:
    assert asyncio.iscoroutinefunction(SimpleTransport._cleanup_connection)
