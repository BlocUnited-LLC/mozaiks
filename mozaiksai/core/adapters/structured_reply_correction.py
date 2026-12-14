"""Bounded correction of a structured reply that fails its agent's schema (AG2-WP-007).

AG2 corrects a reply against an agent's ``response_schema`` only through
``AgentReply.content``. Two Mozaiks call paths never reach it:

- a channel turn, where AG2 packs the raw ``reply.body`` (runs 30 and 37 of
  mozaiks#1198: one malformed key ended a whole build), and
- a task-batch worker, where ``AG2TaskBatchRunner`` validates the body itself
  (run 61: a module contract's one bounded correction fixed its real error,
  then its reply wrapped one list entry under its own name, and the task
  failed with no attempt left).

An agent whose provider takes its schema in the prompt has no AG2
``response_schema`` to correct against either. The factory gives every
contract-bound agent a tool-less twin (``_mozaiks_correction_agent``) with
the same prompt, model config, response schema, middleware and observers.
A reply that fails the agent's structured output is corrected by that twin,
a bounded number of times. Each correction is a fresh twin conversation
carrying the rejected reply and its validation error, offered no tool, so a
correction cannot repeat a write, run a provider-hosted tool or route a turn.
The caller validates the returned reply again and fails closed when it is
still invalid.
"""

from __future__ import annotations

import logging
from typing import Any

from ag2.events import ToolErrorEvent
from ag2.middleware import BaseMiddleware, Middleware

from mozaiksai.core.workflow.outputs.runtime_validation import validate_agent_structured_output

logger = logging.getLogger(__name__)

STRUCTURED_REPLY_CORRECTIONS = 2
_CORRECTION_TOOL_REFUSAL = (
    "Tools are unavailable while correcting a structured reply. Reply with the corrected JSON object only."
)


class RefuseToolsDuringCorrection(BaseMiddleware):
    """Defense in depth: the twin has no tools, and none may run during a correction."""

    async def on_tool_execution(self, call_next: Any, event: Any, context: Any) -> Any:
        return ToolErrorEvent.from_call(event, error=RuntimeError(_CORRECTION_TOOL_REFUSAL))


def _correction_request(model_name: str, body: str, error: str | None) -> str:
    return (
        f"Your response below could not be validated as {model_name}.\n\n"
        f"== Your Response ==\n{body}\n\n"
        f"== Validation Error ==\n{error}\n\n"
        "Reply with the complete corrected JSON object only. Keep every value that was valid "
        "and change only what the error names."
    )


async def correct_structured_reply(
    reply: Any,
    *,
    agent_name: str,
    structured_model: Any,
    correction_agent: Any,
    dependencies: Any = None,
    response_schema: Any = None,
    variables: dict[str, Any] | None = None,
    corrections: int = STRUCTURED_REPLY_CORRECTIONS,
) -> Any:
    """Return the reply once it satisfies the agent's structured output, or after the last correction."""
    registry = {agent_name: structured_model}
    for correction in range(1, corrections + 1):
        body = getattr(reply, "body", None)
        if body is None:
            return reply  # No body to correct; AG2's own content() returns None here too.
        validation = validate_agent_structured_output(agent_name=agent_name, reply=reply, structured_registry=registry)
        if validation is None or validation.validation_passed:
            return reply
        logger.warning(
            "AG2_STRUCTURED_REPLY_CORRECTION agent=%s correction=%d/%d model=%s: %s",
            agent_name, correction, corrections, validation.model_name, validation.error,
        )
        reply = await correction_agent.ask(
            _correction_request(validation.model_name, str(body), validation.error),
            dependencies=dependencies,
            middleware=[Middleware(RefuseToolsDuringCorrection)],
            **({"response_schema": response_schema} if response_schema is not None else {}),
            **({"variables": dict(variables)} if variables is not None else {}),
        )
    return reply


__all__ = ["STRUCTURED_REPLY_CORRECTIONS", "RefuseToolsDuringCorrection", "correct_structured_reply"]
