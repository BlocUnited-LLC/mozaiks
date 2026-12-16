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
