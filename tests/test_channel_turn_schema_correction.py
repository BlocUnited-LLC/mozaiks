"""AG2-WP-007: bounded schema correction of a workflow-channel turn's reply.

The real AG2 network path, including the refused tool and unchanged routing,
is exercised in ``test_ag2_network_tool_routing.py``. These cases pin the
correction rule itself, independent of any provider response schema: run 37 of
mozaiks#1198 lost a whole build to one malformed key from an agent whose
provider takes its schema in the prompt, so AG2 held no schema to correct
against.
"""
from __future__ import annotations

from typing import Any

import pytest
from ag2.events import ModelMessage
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


class _History:
    def __init__(self, events: list[Any]) -> None:
        self._events = events

    async def get_events(self) -> list[Any]:
        return list(self._events)


class _Reply:
    """An ``AgentReply`` stand-in: a body and the history of the stream it was produced on."""

    def __init__(self, body: str | None, events: list[Any]) -> None:
        self.body = body
        self.history = _History(events)


class _Agent:
    """Records each ``Agent.ask`` and answers from a script."""

    def __init__(self, script: list[str | None]) -> None:
        self.script = script
        self.calls: list[dict[str, Any]] = []

    async def ask(self, message: str, **kwargs: Any) -> _Reply:
        forked = await kwargs["stream"].history.get_events()
        self.calls.append({"message": message, "forked": forked, **kwargs})
        body = self.script.pop(0)
        return _Reply(body, [*forked, ModelMessage(body or "")])


# Run 37's slip: one nested property keyed by its own value instead of `name`.
_MALFORMED = '{"fields": [{"name": "title"}, {"status": "status"}]}'
_VALID = '{"fields": [{"name": "title"}, {"name": "status"}]}'
_TURN = [ModelMessage("the turn's earlier context"), ModelMessage(_MALFORMED)]


async def _correct(first: str | None, *later: str | None) -> tuple[Any, _Agent]:
    agent = _Agent(list(later))
    reply = await _correct_channel_turn_reply(
        _Reply(first, list(_TURN)), agent_name="ConfigMiddlewareAgent", structured_model=_Output,
        ask=agent.ask, dependencies={"channel": "dependency"},
    )
    return reply, agent


@pytest.mark.asyncio
async def test_a_malformed_reply_is_corrected_on_a_fork_of_its_turn_without_tools() -> None:
    corrected, agent = await _correct(_MALFORMED, _VALID)

    assert corrected.body == _VALID
    [call] = agent.calls
    assert "could not be validated as _Output" in call["message"]
    assert "fields.1.name" in call["message"] and "fields.1.status" in call["message"]  # the exact path
    assert "complete corrected JSON object only" in call["message"]
    assert call["forked"] == _TURN  # the model sees its turn and its rejected reply
    assert call["dependencies"] == {"channel": "dependency"}
    [factory] = call["middleware"]
    assert isinstance(factory, Middleware) and factory.describe().kind == _RefuseToolsDuringCorrection.__qualname__


@pytest.mark.asyncio
async def test_correction_is_bounded_and_returns_the_last_reply_for_the_packet_check() -> None:
    corrected, agent = await _correct(_MALFORMED, "still not json", "{}", _VALID)

    assert CHANNEL_TURN_SCHEMA_CORRECTIONS == 2
    assert len(agent.calls) == CHANNEL_TURN_SCHEMA_CORRECTIONS
    assert corrected.body == "{}"  # never validated here; the packet check fails the run closed
    first, second = agent.calls
    assert second["forked"][: len(first["forked"])] == first["forked"]  # each fork extends the last
    assert second["stream"] is not first["stream"]


@pytest.mark.asyncio
async def test_a_valid_reply_and_a_reply_without_a_body_are_not_re_asked() -> None:
    for first in (_VALID, f"```json\n{_VALID}\n```", None):
        reply = _Reply(first, list(_TURN))
        agent = _Agent([_VALID])

        returned = await _correct_channel_turn_reply(
            reply, agent_name="ConfigMiddlewareAgent", structured_model=_Output, ask=agent.ask,
        )

        assert returned is reply
        assert agent.calls == []
