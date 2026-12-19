"""Expose generated workflow identities to planning and delivery without copying source."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import yaml

from factory_app.workflows._shared.hook_utils import update_agent_section
from mozaiksai.core.workflow.declarative.contracts import OrchestratorConfig


def _startup_mode(name: str, files: list[Any] | tuple[Any, ...]) -> str | None:
    sources = [
        item.get("content") for item in files
        if isinstance(item, Mapping) and item.get("filename") == "orchestrator.yaml"
    ]
    if len(sources) != 1 or not isinstance(sources[0], str):
        return None
    try:
        config = OrchestratorConfig.model_validate(yaml.safe_load(sources[0]))
    except (ValueError, yaml.YAMLError):
        # Leave malformed bundles to the existing quality gate and its repair budget.
        return None
    return config.workflow_startup_mode if config.workflow_name == name else None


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
                "startup_mode": _startup_mode(name, files),
            })
    summary = {"workflows": sorted(rows, key=lambda row: row["workflow_name"])}
    update_agent_section(agent, "[WORKFLOW BUNDLES]", json.dumps(summary, separators=(",", ":")))
