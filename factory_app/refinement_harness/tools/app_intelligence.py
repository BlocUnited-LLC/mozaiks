from __future__ import annotations

from typing import Any

from mozaiksai.control_plane.app_context import get_current_app_intelligence_snapshot
from mozaiksai.control_plane.contracts import ControlPlaneToolContext
from mozaiksai.core.app_context import (
    AppIntelligenceSnapshot,
    build_app_intelligence_catalog,
    search_app_intelligence_snapshot,
)
from mozaiksai.core.artifacts.store import BuildRecordStore

from ._context_graph import (
    load_context_graph_for_tool,
    normalize_selected_paths,
)
from ._shared import normalize_context


async def get_app_intelligence_context(
    *,
    query: str | None = None,
    max_results: int = 12,
    context: ControlPlaneToolContext | dict[str, Any] | None = None,
    artifact_store: BuildRecordStore | None = None,
) -> dict[str, Any]:
    """Return compact App Intelligence for refinement planning."""
    tool_context = normalize_context(context)
    loaded = await _load_app_intelligence_snapshot(
        tool_context=tool_context,
        artifact_store=artifact_store,
    )
    if not loaded.get("present"):
        return {**loaded, "results": []}

    snapshot = loaded["snapshot"]
    resolved_query = str(query or tool_context.raw_user_request or "").strip()
    planning = tool_context.checkpoint in {"request_submitted", "scope_requested"}
    compact = tool_context.checkpoint == "coding_requested" and bool(
        normalize_selected_paths(tool_context.extra.get("selected_file_paths"))
    )
    if planning:
        catalog = _planning_catalog(snapshot)
        if tool_context.checkpoint == "request_submitted" and loaded.get("graph") is not None:
            catalog["declared_actions"] = [
                {"module_id": node.metadata["module_id"], "action_id": node.metadata["action_id"]}
                for node in loaded["graph"].nodes
                if node.metadata.get("contract_role") == "module_action"
                and isinstance(node.metadata.get("module_id"), str)
                and isinstance(node.metadata.get("action_id"), str)
            ][:100]
    elif compact:
        frameworks = snapshot.architecture.get("frameworks")
        catalog = {
            "snapshot_id": snapshot.snapshot_id,
            "graph_hash": snapshot.graph_hash,
            "architecture": {"frameworks": frameworks[:8] if isinstance(frameworks, list) else []},
        }
    else:
        catalog = build_app_intelligence_catalog(snapshot)
    result_limit = 40
    if planning:
        result_limit = 8
    elif compact:
        result_limit = 4
    results = search_app_intelligence_snapshot(
        snapshot, resolved_query,
        max_results=_bounded_int(max_results, default=12, minimum=1, maximum=result_limit),
    ) if resolved_query else []
    warnings = list(loaded.get("warnings") or [])
    if planning:
        results = [_planning_match(item) for item in results]
        warnings = list(dict.fromkeys([*warnings, *snapshot.warnings]))
        warnings = [warning[:200] for warning in warnings[:8]]
    return {
        "present": True,
        "source": loaded["source"],
        "provenance": loaded.get("provenance"),
        "app_intelligence_catalog": catalog,
        "results": results,
        "query": resolved_query or None,
        "warnings": warnings,
    }


def _planning_catalog(snapshot: AppIntelligenceSnapshot) -> dict[str, Any]:
    return {
        "snapshot_id": snapshot.snapshot_id,
        "graph_hash": snapshot.graph_hash,
        "indexed_at": snapshot.indexed_at.isoformat(),
        "coverage": {"file_count": snapshot.coverage.get("file_count")},
        "capabilities": [
            item["capability_id"][:160] for item in snapshot.capabilities[:12]
            if isinstance(item.get("capability_id"), str)
        ],
        "ownership_counts": {
            key[:128]: count for key, count in list(snapshot.ownership.get("ownership_counts", {}).items())[:8]
            if isinstance(key, str) and isinstance(count, int)
        },
        "risk_hints": [
            item["risk_id"][:160] for item in snapshot.risk_hints[:8]
            if isinstance(item.get("risk_id"), str)
        ],
    }


def _planning_match(item: dict[str, Any]) -> dict[str, Any]:
    # Ranked matches can carry full module path lists or nested framework and
    # corpus statistics. The two routing prompts need the matched surface.
    fields = ("section", "capability_id", "module_id", "service_id", "workflow_id",
              "path", "root", "label", "kind", "role", "surface_type", "risk_id")
    return {key: item[key][:384] for key in fields if isinstance(item.get(key), str)}


async def _load_app_intelligence_snapshot(
    *,
    tool_context: ControlPlaneToolContext,
    artifact_store: BuildRecordStore | None,
) -> dict[str, Any]:
    app_id = str(tool_context.artifact_app_id or "").strip()
    if not app_id:
        return {"present": False, "reason": "missing_app_id", "warnings": []}

    if tool_context.build_record_id is not None:
        loaded = await load_context_graph_for_tool(context=tool_context, artifact_store=artifact_store)
        if not loaded.get("present"):
            return loaded
        return {
            "present": True,
            "source": loaded["workspace"]["source"],
            "snapshot": loaded["app_intelligence_snapshot"],
            "graph": loaded["graph"],
            "provenance": loaded["provenance"],
            "warnings": list(loaded.get("warnings") or []),
        }

    current = await get_current_app_intelligence_snapshot(
        app_id=app_id,
        artifact_store=artifact_store,
    )
    if current.snapshot is not None:
        if current.snapshot.app_id != app_id:
            return {"present": False, "reason": "app_intelligence_identity_mismatch", "warnings": []}
        return {
            "present": True,
            "source": "current_app_context",
            "snapshot": current.snapshot,
            "warnings": list(current.warnings),
        }

    return {
        "present": False,
        "reason": "app_intelligence_snapshot_unavailable",
        "warnings": list(current.warnings),
    }


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except Exception:
        parsed = default
    return max(minimum, min(maximum, parsed))


__all__ = ["get_app_intelligence_context"]
