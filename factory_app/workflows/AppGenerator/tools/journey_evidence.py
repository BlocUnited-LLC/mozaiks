"""Compare graph predictions with the full candidate run, without granting repair authority."""

from __future__ import annotations

import json
import re
from typing import Any

from mozaiksai.core.app_context import AppJourneyImpactReport
from mozaiksai.core.app_context.models import AppContextGraph, GraphEdgeType, GraphNodeType
from mozaiksai.core.app_context.scan_policy import is_sensitive_source_path, safe_scan_relpath

from .repair_policy import owned_diagnostics
from .task_integrity import settled_task_snapshot

_MAX_BYTES = 16 * 1024
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,96}")


def _visible(path: str) -> bool:
    # Only literal source paths may reach the repair resolver, which also accepts glob patterns.
    return (bool(re.fullmatch(r"[A-Za-z0-9_./-]{1,200}", path))
            and safe_scan_relpath(path) == path and not is_sensitive_source_path(path))


def _imports(graph: AppContextGraph, changed: set[str]) -> list[dict[str, str]]:
    """Only direct, resolved file imports incident to a changed file in the candidate."""
    if not changed:
        return []
    paths = {node.node_id: path for node in graph.nodes
             if node.node_type == GraphNodeType.FILE and isinstance(path := node.metadata.get("path"), str)}
    pairs = {
        (source, target) for edge in graph.edges
        if edge.edge_type == GraphEdgeType.IMPORTS
        and (source := paths.get(edge.source_node_id)) and (target := paths.get(edge.target_node_id))
        and (source in changed or target in changed) and _visible(source) and _visible(target)
    }
    return [{"source": source, "target": target} for source, target in sorted(pairs)]


def _changed_files(context: Any, paths: tuple[str, ...]) -> list[dict[str, str]]:
    files = [{"path": path} for path in paths[:16] if _visible(path)]
    if not files:
        return files
    try:
        _, results = settled_task_snapshot(context)
        owners = owned_diagnostics(context, files)
    except (ValueError, TypeError, KeyError, AttributeError):
        # A scoped edit can legitimately have no settled generation plan.
        return files
    for file, owner in zip(files, owners, strict=False):
        task, agent = owner.get("task_id"), owner.get("owner_agent")
        if (owner.get("path") == file["path"] and not owner.get("block_reason")
                and isinstance(task, str) and _IDENTIFIER.fullmatch(task) and task in results
                and isinstance(agent, str) and _IDENTIFIER.fullmatch(agent)):
            file.update(task_id=task, owner_agent=agent)
    return files


def diagnose_first_failure(report: AppJourneyImpactReport, key: str, context: Any) -> dict[str, Any]:
    """Attribute only this check's graph matches, never all the files in a repair."""
    paths: tuple[str, ...] = ()
    if report.selection.reason == "impact" and key in report.selection.journey_ids:
        paths = tuple(dict.fromkeys(
            hit.changed_path for row in report.journeys if row.journey_id == key for hit in row.matches
        ))
    files = _changed_files(context, paths)
    return {
        "journey_id": key,
        "related_paths": [file["path"] for file in files],
        "task_ids": sorted({file["task_id"] for file in files if "task_id" in file}),
    }


def journey_evidence(
    report: AppJourneyImpactReport, result: dict[str, Any], elapsed_ms: dict[str, int],
    context: Any, baseline_source: str, graph: AppContextGraph,
    *, first_failure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep observed misses distinct from fallback selection and incomplete observations."""
    selected = set(report.selection.journey_ids)
    compared = report.selection.reason == "impact"
    complete = not result["unverified"] and result["status"] != "unverified"
    comparison = "inconclusive"
    if complete and compared:
        comparison = "measured"
    elif (complete and not report.warnings and report.selection.reason == "baseline"
          and (baseline_source == "none" or report.baseline_artifact_version_id is not None)):
        comparison = "baseline"

    files = _changed_files(context, report.changed_paths)
    visible = {item["path"] for item in files}
    outcomes = {key: state for state in ("passed", "failed", "unverified") for key in result[state]}
    rows = []
    imports = _imports(graph, visible)
    truncated = len(visible) != len(report.changed_paths) or len(imports) > 16
    for row in report.journeys:
        matches = [
            hit.model_dump(mode="json") for hit in row.matches
            if hit.changed_path in visible and re.fullmatch(r"[a-z_]+:[a-z0-9_]{1,128}", hit.matched_node_id)
        ]
        truncated |= len(matches) != len(row.matches)
        rows.append({
            "journey_id": row.journey_id, "reason": row.reason, "matches": matches,
            "outcome": outcomes[row.journey_id], "elapsed_ms": elapsed_ms[row.journey_id],
        })

    evidence: dict[str, Any] = {
        "comparison": comparison, "changed_files": files, "journeys": rows,
        "imports": imports[:16], "warnings": list(report.warnings), "details_truncated": truncated,
        "candidate_ms": sum(elapsed_ms.values()), "execution_order": list(elapsed_ms),
    }
    elapsed = 0
    for key, duration in elapsed_ms.items():
        elapsed += duration
        if outcomes[key] == "failed":
            evidence["first_failure_ms"] = elapsed
            if first_failure and first_failure["journey_id"] == key:
                evidence["first_failure"] = first_failure
            break
    if compared:
        missed = [key for key in result["failed"] if key not in selected]
        if complete or missed:
            evidence["missed_failures"] = missed
        if complete:
            evidence["outside_selection_ms"] = sum(ms for key, ms in elapsed_ms.items() if key not in selected)

    # Preserve every outcome even on a dense graph. Never truncate the original prediction.
    if "first_failure" in evidence and len(json.dumps(evidence)) > _MAX_BYTES:
        evidence.pop("first_failure")
        evidence["details_truncated"] = True
    if len(json.dumps(evidence)) > _MAX_BYTES:
        evidence["details_truncated"] = True
        for entry in rows:
            entry["matches"] = []
        if len(json.dumps(evidence)) > _MAX_BYTES:
            evidence["imports"] = []
    return evidence
