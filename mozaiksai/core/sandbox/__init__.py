"""Sandbox entry points. A preview CLI probe needs no Studio dependencies."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mozaiksai.core.sandbox.preview_sessions import (
        ArtifactPreviewSessionManager,
        PreviewSessionState,
        get_artifact_preview_sessions,
        is_valid_artifact_id,
        is_valid_sandbox_id,
    )

__all__ = [
    "ArtifactPreviewSessionManager",
    "PreviewSessionState",
    "get_artifact_preview_sessions",
    "is_valid_artifact_id",
    "is_valid_sandbox_id",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(name)
    from . import preview_sessions

    return getattr(preview_sessions, name)
