"""Expose generated workflow identities to planning and delivery without copying source."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from factory_app.workflows._shared.hook_utils import update_agent_section
from factory_app.workflows.AgentGenerator.tools.pack_metadata import bundle_startup_mode


def inject_bundle_summary(agent: Any, messages: list[dict[str, Any]]) -> None:
    """Recompute after repairs. The full results remain available to the auto tools."""
    results = agent.context_variables.get("workflow_bundle_results")
    rows: list[dict[str, Any]] = []
    if isinstance(results, Mapping):
        for key, entry in results.items():
            if key.startswith("_") or not isinstance(entry, Mapping):
                continue
            name = entry.get("workflow_name")
            files = entry.get("files")
            if not isinstance(name, str) or not isinstance(files, (list, tuple)):
                continue
            rows.append({
                "workflow_name": name,
                "file_count": len(files),
                "startup_mode": bundle_startup_mode(name, files),
            })
    summary = {"workflows": sorted(rows, key=lambda row: row["workflow_name"])}
    update_agent_section(agent, "[WORKFLOW BUNDLES]", json.dumps(summary, separators=(",", ":")))
