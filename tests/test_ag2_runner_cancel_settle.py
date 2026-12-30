"""A cancelled AG2 channel wait must end, even when Python drops the cancellation.

Before Python 3.12, ``asyncio.wait_for`` drops a cancellation that arrives in
the same loop tick as the item it awaits (CPython gh-86296). AG2's
``HumanClient.wait_for_channel_event`` awaits ``asyncio.wait_for``, and a failed
agent turn posts its envelope to that inbox in the same tick the runner learns
of the failure, so awaiting one cancellation hung failed runs on Python 3.11.
These tests simulate the dropped cancellation directly, so they hold on every
Python version.
"""

from __future__ import annotations

import asyncio
import gc
import logging

import pytest

from mozaiksai.core.adapters import ag2_network_runner as runner


async def _drops_first_cancel(gate: asyncio.Event) -> str:
    """Behaves like a pre-3.12 wait_for whose item arrived with the cancel."""
    try:
        await gate.wait()
    except asyncio.CancelledError:
        pass  # the cancellation is lost; the wait carries on
    await gate.wait()
    return "late item"


async def _never_stops(gate: asyncio.Event) -> None:
    while True:
        try:
            await gate.wait()
            return
        except asyncio.CancelledError:
            continue


@pytest.mark.asyncio
async def test_a_dropped_cancellation_is_settled_by_cancelling_again() -> None:
    gate = asyncio.Event()
    task = asyncio.create_task(_drops_first_cancel(gate))
    await asyncio.sleep(0)

    await asyncio.wait_for(runner._cancel_and_settle(task), timeout=2)

    assert task.done() and task.cancelled()


@pytest.mark.asyncio
async def test_one_cancel_then_gather_would_hang_on_a_dropped_cancellation() -> None:
    # The pattern the runner used before: cancel once, then wait for the task.
    gate = asyncio.Event()
    task = asyncio.create_task(_drops_first_cancel(gate))
    await asyncio.sleep(0)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=0.3)
    assert not done
    gate.set()
    assert await task == "late item"


@pytest.mark.asyncio
async def test_a_wait_that_never_stops_is_detached_at_the_bound(monkeypatch, caplog) -> None:
    monkeypatch.setattr(runner, "_CANCEL_SETTLE_SECONDS", 0.3)
    gate = asyncio.Event()
    task = asyncio.create_task(_never_stops(gate))
    await asyncio.sleep(0)

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        await asyncio.wait_for(runner._cancel_and_settle(task), timeout=2)

    assert not task.done()
    assert "did not stop after cancellation" in caplog.text
    gate.set()
    await asyncio.wait_for(task, timeout=1)


@pytest.mark.asyncio
async def test_a_cancelled_caller_propagates_and_leaves_no_unobserved_wait() -> None:
    # The run is cancelled while it is settling a wait that dropped a cancellation.
    loop = asyncio.get_running_loop()
    reported: list[str] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(str(context.get("message"))))
    gate = asyncio.Event()

    async def ignores_cancellation_then_fails() -> None:
        while not gate.is_set():
            try:
                await gate.wait()
            except asyncio.CancelledError:
                continue
        raise RuntimeError("late failure")

    try:
        child = asyncio.create_task(ignores_cancellation_then_fails())
        await asyncio.sleep(0)
        settle = asyncio.create_task(runner._cancel_and_settle(child))
        for _ in range(3):
            await asyncio.sleep(0)
        assert not settle.done() and not child.done()

        settle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await settle

        gate.set()
        await asyncio.wait({child}, timeout=1)
        assert child.done() and not child.cancelled()
        del child
        gc.collect()
        assert not [message for message in reported if "never retrieved" in message]
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
async def test_a_cancelled_caller_cancels_the_wait_again() -> None:
    gate = asyncio.Event()
    child = asyncio.create_task(_drops_first_cancel(gate))
    await asyncio.sleep(0)
    settle = asyncio.create_task(runner._cancel_and_settle(child))
    for _ in range(3):
        await asyncio.sleep(0)
    assert not child.done()

    settle.cancel()
    with pytest.raises(asyncio.CancelledError):
        await settle

    await asyncio.wait({child}, timeout=1)
    assert child.cancelled()


@pytest.mark.asyncio
async def test_finished_and_missing_tasks_are_settled_without_waiting() -> None:
    async def fails() -> None:
        raise RuntimeError("turn failed")

    async def returns() -> str:
        return "ok"

    failed = asyncio.create_task(fails())
    returned = asyncio.create_task(returns())
    await asyncio.wait({failed, returned})

    await asyncio.wait_for(runner._cancel_and_settle(failed, returned, None), timeout=1)

    assert failed.done() and returned.done()
