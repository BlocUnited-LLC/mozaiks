# ==============================================================================
# FILE: workflows/AgentGenerator/tools/workflow_converter.py
# DESCRIPTION: Workflow promotion helper for the AgentGenerator workflow.
# ==============================================================================

import re
import shutil
from pathlib import Path
from typing import Any


def _safe_path_segment(value: Any, *, fallback: str) -> str:
    text = str(value or "").strip()
    if not text:
        text = fallback
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip(".-")
    return text or fallback


def promote_generated_workflow(source_dir: str | Path, target_root: str | Path) -> dict[str, Any]:
    """Explicitly promote a generated workflow into the active workflows root."""
    source = Path(source_dir).resolve()
    target_root_path = Path(target_root).resolve()

    if not source.is_dir():
        raise ValueError(f"Generated workflow source_dir does not exist: {source}")
    if source == target_root_path or source in target_root_path.parents:
        raise ValueError("target_root must not be the generated source_dir or inside it")

    workflow_name = _safe_path_segment(source.name, fallback="GeneratedWorkflow")
    target = target_root_path / workflow_name
    target_root_path.mkdir(parents=True, exist_ok=True)

    shutil.copytree(
        source,
        target,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    return {
        "status": "success",
        "source_dir": str(source),
        "target_root": str(target_root_path),
        "target_dir": str(target),
    }


__all__ = ["promote_generated_workflow"]
