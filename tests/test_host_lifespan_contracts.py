"""Hosts must start and stop through their lifespan context.

Asserted against the composed app objects rather than the text of the host
modules. A source scan only catches the spellings it was told to look for, and
it pins code to a file: moving a host breaks the test, while a handler
registered by any other syntax slips through.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mozaiksai.core import capabilities
from mozaiksai.hosts import platform as platform_host
from mozaiksai.hosts import runtime as runtime_host

HOSTS = (("runtime", runtime_host), ("platform", platform_host))
HOST_IDS = [name for name, _ in HOSTS]


@pytest.mark.parametrize("name,module", HOSTS, ids=HOST_IDS)
def test_host_registers_no_startup_or_shutdown_event_handlers(name, module) -> None:
    router = module.app.router

    assert router.on_startup == [], (
        f"{name} host registered startup event handlers: "
        f"{[getattr(handler, '__name__', handler) for handler in router.on_startup]}"
    )
    assert router.on_shutdown == [], (
        f"{name} host registered shutdown event handlers: "
        f"{[getattr(handler, '__name__', handler) for handler in router.on_shutdown]}"
    )


@pytest.mark.parametrize("name,module", HOSTS, ids=HOST_IDS)
def test_host_has_a_lifespan_context(name, module) -> None:
    assert module.app.router.lifespan_context is not None, (
        f"{name} host has no lifespan context, so its startup and shutdown "
        "work would never run"
    )


@pytest.mark.asyncio
async def test_shutdown_drains_accepted_response_then_joins_only_owned_turns(monkeypatch) -> None:
    # Exercise the actual host and transport shutdown without registering
    # another singleton or connecting an external database.
    transport = object.__new__(runtime_host.SimpleTransport)
    transport._background_tasks = {}
    transport._ui_tool_metadata = {}
    transport._resolved_tool_call_ids = {}
    key = ("owned", "approval")
    waiter = asyncio.get_running_loop().create_future()
    transport.pending_tool_call_responses = {key: waiter}
    entered, commit = asyncio.Event(), asyncio.Event()
    releasing = [asyncio.Event(), asyncio.Event()]
    order = []

    async def save(**kwargs):
        entered.set()
        await commit.wait()
        order.append("saved")

    async def turn(index):
        try:
            await asyncio.Future()
        finally:
            order.append(("cancel", waiter.done()))
            releasing[index].set()
            # Serial cancel-and-join would deadlock here.
            await releasing[1 - index].wait()
            order.append("released")

    async def close_run():
        order.append("ag2")

    async def shutdown():
        transport._background_tasks["caller"] = asyncio.current_task()
        await runtime_host._runtime_shutdown()

    transport._finalize_tool_call_response = save
    transport._live_ag2_workflow_runs = {"paused": SimpleNamespace(close=close_run)}
    monkeypatch.setattr(runtime_host, "simple_transport", transport)
    monkeypatch.setattr(runtime_host, "mongo_client", object())
    monkeypatch.setattr(runtime_host, "close_mongo_client", lambda: order.append("mongo"))
    monkeypatch.setattr(capabilities, "close_general_capability_service", AsyncMock())
    unrelated = asyncio.create_task(asyncio.Event().wait())
    first = asyncio.create_task(turn(0))
    second = asyncio.create_task(turn(1))
    transport._background_tasks.update(owned=first, other=second)
    decision = {"approved": True}
    request = asyncio.create_task(transport._accept_tool_call_response(key, decision, {}, waiter))
    tasks = [unrelated, first, second, request]
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            closing = asyncio.create_task(shutdown())
            tasks.append(closing)
            await asyncio.sleep(0)
            assert not closing.done() and not first.cancelling() and not second.cancelling()
            commit.set()
            await closing
        assert waiter.result() == decision
        assert first.done() and second.done() and not unrelated.done()
        assert order == ["saved", ("cancel", True), ("cancel", True), "released", "released", "ag2", "mongo"]
    finally:
        commit.set()
        for event in releasing:
            event.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
