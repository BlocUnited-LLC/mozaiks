# ==============================================================================
# FILE: mozaiksai/core/tracing/context.py
# DESCRIPTION: Async-safe trace context propagation via Python contextvars.
#
# Purpose: carry the current trace/request ID through async call chains without
# explicit parameter threading. Python's asyncio automatically copies the active
# Context (and all ContextVars inside it) to child tasks created with
# asyncio.create_task(), so trace IDs set here are visible inside:
#   - Route handlers and their awaited callees
#   - asyncio.create_task() (audit logger, fire-and-forget)
#   - Background tasks launched within the request context
#
# Usage:
#   # In middleware — set once per request:
#   from mozaiksai.core.tracing.context import bind_trace_id
#   bind_trace_id(request_id)
#
#   # Anywhere downstream — read without passing as a parameter:
#   from mozaiksai.core.tracing.context import get_trace_id
#   logger.info("doing work trace_id=%s", get_trace_id())
#
# The ContextVar default is an empty string so get_trace_id() is always safe to
# call even outside a request context (background workers, tests, etc.).
# ==============================================================================
from __future__ import annotations

import contextvars

# ---------------------------------------------------------------------------
# Core context variable
# ---------------------------------------------------------------------------

_TRACE_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "mozaiks_trace_id",
    default="",
)

# Optional additional fields carried alongside the trace ID.
_SPAN_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "mozaiks_span_id",
    default="",
)
_WORKFLOW_NAME: contextvars.ContextVar[str] = contextvars.ContextVar(
    "mozaiks_trace_workflow",
    default="",
)
_CHAT_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "mozaiks_trace_chat_id",
    default="",
)
_APP_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "mozaiks_trace_app_id",
    default="",
)


# ---------------------------------------------------------------------------
# Public accessors
# ---------------------------------------------------------------------------

def get_trace_id() -> str:
    """Return the current trace ID, or an empty string if none is set."""
    return _TRACE_ID.get()


def bind_trace_id(
    trace_id: str,
    *,
    span_id: str | None = None,
    workflow_name: str | None = None,
    chat_id: str | None = None,
    app_id: str | None = None,
) -> None:
    """Set the trace ID (and optional fields) on the current async context.

    Call this once per request boundary (e.g. in middleware or a task entry
    point). Child tasks inherit the value automatically.
    """
    _TRACE_ID.set(trace_id)
    if span_id is not None:
        _SPAN_ID.set(span_id)
    if workflow_name is not None:
        _WORKFLOW_NAME.set(workflow_name)
    if chat_id is not None:
        _CHAT_ID.set(chat_id)
    if app_id is not None:
        _APP_ID.set(app_id)


__all__ = [
    "bind_trace_id",
    "get_trace_id",
]
