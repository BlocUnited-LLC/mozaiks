"""Bounded explanations of canonical workflow contracts for UI and reasoning."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .config import get_workflow_sequence
from .schema import GlobalPackGraph


def project_registry_context(
    pack: GlobalPackGraph | None, *, sequence_ids: Iterable[str], build_family: str | None = None,
) -> dict[str, Any]:
    """Project declared routes and related families without creating routing policy."""
    if pack is None:
        return {"available": False, "sequences": [], "artifact_dependencies": {}, "truncated": False}
    requested = sorted(set(sequence_ids))
    sequences = []
    truncated = len(requested) > 16
    for sequence_id in requested[:16]:
        sequence = get_workflow_sequence(pack, sequence_id)
        if sequence is None:
            sequences.append({"id": sequence_id, "available": False})
            continue
        steps = []
        for index, step in enumerate(sequence.steps[:24]):
            entry: dict[str, Any] = {"position": index}
            if step.workflows:
                entry["workflows"] = list(step.workflows[:16])
                truncated |= len(step.workflows) > 16
            if step.transition:
                entry["transition"] = step.transition
            steps.append(entry)
        truncated |= len(sequence.steps) > 24
        sequences.append({
            "id": sequence_id, "available": True, "description": (sequence.description or "")[:600],
            "steps": steps, "affected_declarative_families": list(sequence.affected_declarative_families[:32]),
        })
    dependencies = pack.artifact_dependency_graph
    related = {build_family} if build_family else set()
    pending = list(related)
    while pending:
        current = pending.pop()
        neighbors = set(dependencies.get(current, [])) | {
            family for family, upstream in dependencies.items() if current in upstream
        }
        for neighbor in sorted(neighbors - related):
            if len(related) >= 32:
                truncated = True
                continue
            related.add(neighbor)
            pending.append(neighbor)
    return {
        "available": True, "sequences": sequences,
        "artifact_dependencies": {family: list(dependencies.get(family, []))[:32] for family in sorted(related)},
        "truncated": truncated,
    }
