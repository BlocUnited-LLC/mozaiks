# ==============================================================================
# FILE: mozaiksai/core/events/event_serialization.py
# DESCRIPTION: Shared serialization helpers for AG2 runtime events.
# ==============================================================================
"""AG2 Runtime Event Serialization Helpers

Utility functions used by the event dispatcher, auto-tool handler, and
runtime event builders to normalize and serialize AG2 event content.
"""

from __future__ import annotations

from enum import Enum
from typing import Any


def serialize_event_content(raw: Any) -> Any:
    """Best-effort JSON-serializable form of an AG2 event content object."""
    if raw is None or isinstance(raw, (str, int, float, bool)):
        return raw
    if isinstance(raw, Enum):
        return serialize_event_content(raw.value)
    try:
        if hasattr(raw, 'model_dump') and callable(raw.model_dump):
            return serialize_event_content(raw.model_dump())  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        if hasattr(raw, 'dict') and callable(raw.dict):
            return serialize_event_content(raw.dict())  # type: ignore[attr-defined]
    except Exception:
        pass
    if isinstance(raw, dict):
        return {k: serialize_event_content(v) for k, v in raw.items()}
    if isinstance(raw, (list, tuple, set)):
        return [serialize_event_content(v) for v in list(raw)]
    if hasattr(raw, '__dict__'):
        try:
            return serialize_event_content(vars(raw))
        except Exception:
            pass
    return str(raw)


__all__ = [
    "serialize_event_content",
]
