"""AG2-WP-007 for task workers: a malformed structured reply is corrected inside the attempt.

Live batch run 61 (mozaiks#1198, maintenance requests): a module contract task's
one bounded correction fixed its real error (a nullable request property), then
its reply wrapped one list entry under its own name,
``{"is_occupied": {"name": "is_occupied", ...}}``. AG2TaskBatchRunner validated
the body, failed the attempt, and the task had no attempt left. Channel turns
already ask the agent's tool-less twin to correct such a reply; task workers
now do too.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from ag2 import Agent
from pydantic import BaseModel, ConfigDict

from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunner
from mozaiksai.core.adapters.structured_reply_correction import (
    STRUCTURED_REPLY_CORRECTIONS,
    RefuseToolsDuringCorrection,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow.context.context_utils import TaskBatchEnvelope
from tests.test_task_batch_contracts import _Reply, _runner_request


class _Property(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    type: str
    required: bool


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items_properties: list[_Property]


_VALID = json.dumps({"items_properties": [
    {"name": "room", "type": "string", "required": True},
    {"name": "is_occupied", "type": "boolean", "required": False},
]})
# Run 61's slip: one entry keyed by its own name.
_WRAPPED = json.dumps({"items_properties": [
    {"name": "room", "type": "string", "required": True},
    {"is_occupied": {"name": "is_occupied", "type": "boolean", "required": False}},
]})


class _Twin:
    def __init__(self, *bodies: str, hang: bool = False) -> None:
        self.bodies = list(bodies)
        self.hang = hang
        self.calls: list[dict[str, Any]] = []

    async def ask(self, message: str, **kwargs: Any) -> _Reply:
        self.calls.append({"message": message, **kwargs})
        if self.hang:
            await asyncio.sleep(60)
        return _Reply(self.bodies.pop(0))


class _Worker(Agent):
    def __init__(self, body: str, twin: _Twin | None) -> None:
        super().__init__("WorkerAgent", prompt="deterministic test worker")
        self.body = body
        self.asks = 0
        if twin is not None:
            self._mozaiks_correction_agent = twin

    async def ask(self, *msg: Any, **kwargs: Any) -> _Reply:  # type: ignore[override]
        self.asks += 1
        return _Reply(self.body)


def _request(worker: _Worker, **overrides: Any):
    return _runner_request(worker, structured_registry={"WorkerAgent": _Output}, **overrides)


@pytest.mark.asyncio
async def test_run_61s_wrapped_entry_is_corrected_inside_the_attempt():
    twin = _Twin(_VALID)
    worker = _Worker(_WRAPPED, twin)

    envelope = TaskBatchEnvelope.from_context({"current_task_id": "review_a"})
    result = await AG2TaskBatchRunner().run(_request(
        worker, prompt=envelope.prompt("Review."), prompt_projection=envelope,
    ))

    assert result.status is RunStatus.COMPLETED
    assert result.output["items_properties"][1]["name"] == "is_occupied"
    assert worker.asks == 1 and len(twin.calls) == 1
    request = twin.calls[0]
    assert TaskBatchEnvelope not in request["dependencies"]
    assert _WRAPPED in request["message"] and "items_properties.1" in request["message"]
    # The twin is offered no tool, and none may run while it corrects.
    assert [m.cls for m in request["middleware"]] == [RefuseToolsDuringCorrection]


@pytest.mark.asyncio
async def test_corrections_are_bounded_and_the_task_still_fails_closed():
    twin = _Twin(_WRAPPED, _WRAPPED, _WRAPPED)
    worker = _Worker(_WRAPPED, twin)

    result = await AG2TaskBatchRunner().run(_request(worker))

    assert result.status is RunStatus.FAILED
    assert result.close_reason == "structured_output_validation_failed"
    assert len(twin.calls) == STRUCTURED_REPLY_CORRECTIONS == 2


@pytest.mark.asyncio
async def test_a_valid_reply_never_reaches_the_twin():
    twin = _Twin()
    result = await AG2TaskBatchRunner().run(_request(_Worker(_VALID, twin)))

    assert result.status is RunStatus.COMPLETED
    assert twin.calls == []


@pytest.mark.asyncio
async def test_a_worker_without_a_twin_fails_as_before():
    result = await AG2TaskBatchRunner().run(_request(_Worker(_WRAPPED, None)))

    assert result.status is RunStatus.FAILED
    assert result.close_reason == "structured_output_validation_failed"


@pytest.mark.asyncio
async def test_a_per_call_response_model_is_not_corrected_against_the_twins_own_schema():
    twin = _Twin(_VALID)
    worker = _Worker(_WRAPPED, twin)
    worker._mozaiks_prepare_response_schema = lambda *, structured_model_cls: structured_model_cls

    result = await AG2TaskBatchRunner().run(_request(worker, response_model=_Output))

    assert result.status is RunStatus.FAILED
    assert twin.calls == []


@pytest.mark.asyncio
async def test_a_correction_runs_inside_the_tasks_time_budget():
    twin = _Twin(hang=True)
    worker = _Worker(_WRAPPED, twin)

    result = await AG2TaskBatchRunner().run(_request(worker, timeout_seconds=1))

    assert result.status is RunStatus.PAUSED
    assert result.close_reason == "expired"
    assert len(twin.calls) == 1
