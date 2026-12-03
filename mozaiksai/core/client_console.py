"""Runtime-owned availability of optional browser console diagnostics."""

from __future__ import annotations

import os


def client_console_bridge_enabled() -> bool:
    """Use the same operator setting for ingestion and public shell capability."""
    raw = os.getenv("CLIENT_CONSOLE_BRIDGE_ENABLED")
    if raw is None or not raw.strip():
        return os.getenv("ENVIRONMENT", "development").lower() != "production"
    return raw.strip().lower() in {"1", "true", "yes", "on"}
