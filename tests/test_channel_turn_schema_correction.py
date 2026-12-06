"""AG2-WP-007: bounded schema correction of a workflow-channel turn's reply.

The real AG2 network path is exercised in ``test_ag2_network_tool_routing.py``.
These cases pin the correction rule itself, independent of any provider
response schema: run 37 of mozaiks#1198 lost a whole build to one malformed key
from an agent whose provider takes its schema in the prompt, so AG2 held no
schema to correct against.
"""
from __future__ import annotations

import pytest
from pydantic import BaseModel, ConfigDict

from mozaiksai.core.adapters.ag2_network_runner import (
    CHANNEL_TURN_SCHEMA_CORRECTIONS,
    _correct_channel_turn_reply,
)


class _Field(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: list[_Field]


class _Reply:
    """An ``AgentReply`` stand-in: a body, and ``ask`` continuing the same turn."""

    def __init__(self, body: str | None, script: list[str | None], asked: list[str]) -> None:
        self.body = body
        self._script = script
        self._asked = asked

    async def ask(self, message: str) -> _Reply:
        self._asked.append(message)
        return _Reply(self._script.pop(0), self._script, self._asked)


def _reply(first: str | None, *later: str | None) -> tuple[_Reply, list[str]]:
    asked: list[str] = []
    return _Reply(first, list(later), asked), asked


# Run 37's slip: one nested property keyed by its own value instead of `name`.
_MALFORMED = '{"fields": [{"name": "title"}, {"status": "status"}]}'
_VALID = '{"fields": [{"name": "title"}, {"name": "status"}]}'


@pytest.mark.asyncio
async def test_a_malformed_reply_is_corrected_with_its_validation_error() -> None:
    reply, asked = _reply(_MALFORMED, _VALID)

    corrected = await _correct_channel_turn_reply(reply, agent_name="ConfigMiddlewareAgent", structured_model=_Output)

    assert corrected.body == _VALID
    [message] = asked
    assert "could not be validated as _Output" in message
    assert "fields.1.name" in message and "fields.1.status" in message  # the error names the exact path
    assert "complete corrected JSON object only" in message


@pytest.mark.asyncio
async def test_correction_is_bounded_and_returns_the_last_reply_for_the_packet_check() -> None:
    reply, asked = _reply(_MALFORMED, "still not json", "{}", _VALID)

    corrected = await _correct_channel_turn_reply(reply, agent_name="ConfigMiddlewareAgent", structured_model=_Output)

    assert CHANNEL_TURN_SCHEMA_CORRECTIONS == 2
    assert len(asked) == CHANNEL_TURN_SCHEMA_CORRECTIONS
    assert corrected.body == "{}"  # never validated here; the packet check fails the run closed


@pytest.mark.asyncio
async def test_a_valid_reply_and_a_reply_without_a_body_are_not_re_asked() -> None:
    for first in (_VALID, f"```json\n{_VALID}\n```", None):
        reply, asked = _reply(first, _VALID)

        returned = await _correct_channel_turn_reply(reply, agent_name="ConfigMiddlewareAgent", structured_model=_Output)

        assert returned is reply
        assert asked == []
