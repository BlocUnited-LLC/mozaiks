"""AG2-WP-007: bounded schema correction of a workflow-channel turn's reply.

The real AG2 network path is exercised in ``test_ag2_network_tool_routing.py``:
the factory's tool-less twin, a turn whose tool ran once, and the turn's routing.
These cases pin the correction rule itself, independent of any provider response
schema. Run 37 of mozaiks#1198 lost a whole build to one malformed key from an
agent whose provider takes its schema in the prompt, so AG2 held no schema to
correct against.
"""
from __future__ import annotations

from typing import Any

import pytest
from ag2.events import ToolCallEvent, ToolErrorEvent
from ag2.middleware import Middleware
from pydantic import BaseModel, ConfigDict

from mozaiksai.core.adapters.ag2_network_runner import (
    CHANNEL_TURN_SCHEMA_CORRECTIONS,
    _correct_channel_turn_reply,
    _RefuseToolsDuringCorrection,
)


class _Field(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: list[_Field]


class _Reply:
    def __init__(self, body: str | None) -> None:
        self.body = body


class _Twin:
    """The tool-less twin: records each ``ask`` and answers from a script."""

    def __init__(self, script: list[str | None]) -> None:
        self.script = script
        self.calls: list[dict[str, Any]] = []

    async def ask(self, message: str, **kwargs: Any) -> _Reply:
        self.calls.append({"message": message, **kwargs})
        return _Reply(self.script.pop(0))


# Run 37's slip: one nested property keyed by its own value instead of `name`.
_MALFORMED = '{"fields": [{"name": "title"}, {"status": "status"}]}'
_VALID = '{"fields": [{"name": "title"}, {"name": "status"}]}'


async def _correct(first: str | None, *later: str | None) -> tuple[Any, _Twin]:
    twin = _Twin(list(later))
    reply = await _correct_channel_turn_reply(
        _Reply(first), agent_name="ConfigMiddlewareAgent", structured_model=_Output,
        correction_agent=twin, dependencies={"channel": "dependency"},
    )
    return reply, twin


@pytest.mark.asyncio
async def test_a_malformed_reply_is_corrected_by_the_twin_with_its_reply_and_error() -> None:
    corrected, twin = await _correct(_MALFORMED, _VALID)

    assert corrected.body == _VALID
    [call] = twin.calls
    assert "could not be validated as _Output" in call["message"]
    assert f"== Your Response ==\n{_MALFORMED}" in call["message"]
    assert "fields.1.name" in call["message"] and "fields.1.status" in call["message"]  # the exact path
    assert "complete corrected JSON object only" in call["message"]
    assert call["dependencies"] == {"channel": "dependency"}
    [factory] = call["middleware"]
    assert isinstance(factory, Middleware) and factory.describe().kind == _RefuseToolsDuringCorrection.__qualname__


@pytest.mark.asyncio
async def test_correction_is_bounded_and_returns_the_last_reply_for_the_packet_check() -> None:
    corrected, twin = await _correct(_MALFORMED, "still not json", "{}", _VALID)

    assert CHANNEL_TURN_SCHEMA_CORRECTIONS == 2
    assert len(twin.calls) == CHANNEL_TURN_SCHEMA_CORRECTIONS
    assert corrected.body == "{}"  # never validated here; the packet check fails the run closed
    assert "== Your Response ==\nstill not json" in twin.calls[1]["message"]  # each shows the latest reply


@pytest.mark.asyncio
async def test_a_valid_reply_and_a_reply_without_a_body_are_not_re_asked() -> None:
    for first in (_VALID, f"```json\n{_VALID}\n```", None):
        reply, twin = _Reply(first), _Twin([_VALID])

        returned = await _correct_channel_turn_reply(
            reply, agent_name="ConfigMiddlewareAgent", structured_model=_Output, correction_agent=twin,
        )

        assert returned is reply
        assert twin.calls == []


@pytest.mark.asyncio
async def test_no_tool_executes_during_a_correction() -> None:
    executed: list[str] = []

    async def call_next(event: Any, context: Any) -> Any:
        executed.append(event.name)

    middleware = _RefuseToolsDuringCorrection(ToolCallEvent(name="complete_intake", arguments="{}"), None)
    result = await middleware.on_tool_execution(
        call_next, ToolCallEvent(name="complete_intake", arguments="{}"), None,
    )

    assert isinstance(result, ToolErrorEvent)
    assert executed == []
