# ==============================================================================
# FILE: mozaiksai/core/workflow/context/context_utils.py
# DESCRIPTION: Context variable exposure utilities for agent system messages
# ==============================================================================
"""
Context exposure utilities for mozaiksai agent factory.

Purpose:
- Convert context containers to dictionaries
- Stringify context values for display
- Render context exposure fragments with templates
- Build context exposure update hooks for AG2 agents
- Merge message parts with placement control

Extracted from agents/factory.py to improve modularity and maintainability.
"""

from __future__ import annotations

import json
import logging
import string
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    'TaskBatchEnvelope',
    'task_dependency_inputs',
    'context_to_dict',
    'apply_context_exposures',
]


def _task_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def task_dependency_inputs(dependencies: dict[str, Any]) -> dict[str, Any]:
    """Omit AG2 events, including the pre-admission reply, from displayed dependencies only."""
    return {
        key: {k: v for k, v in output.items() if k != "_ag2_task_lifecycle"}
        if isinstance(output, dict) else output
        for key, output in dependencies.items()
    }


@dataclass(frozen=True)
class TaskBatchEnvelope:
    """One immutable rendering of the assignment sent to an AG2 worker."""

    payload: str
    include_lifecycle: bool = True
    brief: tuple[str, str] | None = None

    @classmethod
    def from_context(
        cls, context: dict[str, Any], *, task_key: str = "current_task", include_lifecycle: bool = True,
        prompt_field: str | None = None,
    ) -> TaskBatchEnvelope:
        task = context.get(task_key)
        if isinstance(task, dict) and task.get("task_run_mode") is True and "current_build_task" in task:
            # Reviewed dispatch rows embed the original task for admission. Keep
            # differing evidence, including JSON distinctions such as true vs 1.
            dispatch_keys = {"current_build_task", "current_build_task_id", "current_build_task_type", "task_run_mode"}
            original = task["current_build_task"]
            if (
                isinstance(original, dict)
                and original.get("task_id")
                and task.get("current_build_task_id") == original["task_id"]
                and task.get("current_build_task_type") == original.get("task_type")
                and _task_json(original) == _task_json({k: v for k, v in task.items() if k not in dispatch_keys})
            ):
                task = {k: v for k, v in task.items() if k != "current_build_task"}
        # Keep the brief in equality checks even when shown outside the JSON.
        brief = None
        if prompt_field and isinstance(task, dict) and isinstance(task.get(prompt_field), str):
            brief = (prompt_field, task[prompt_field])
            task = {key: value for key, value in task.items() if key != prompt_field}
        dependencies = context.get("dependency_task_outputs") or {}
        if not include_lifecycle and isinstance(dependencies, dict):
            dependencies = task_dependency_inputs(dependencies)
        return cls(_task_json({
            "current_task_batch_id": context.get("current_task_batch_id"),
            "current_task_id": context.get("current_task_id"),
            "current_task": task,
            "dependency_task_outputs": dependencies,
        }), include_lifecycle, brief)

    def prompt(
        self, instructions: str, *, echo_identity: bool = True, response_fields: dict[str, str] | None = None,
    ) -> str:
        identity = (
            "The response `task_id` MUST equal `current_task_id`; the response `kind` MUST equal `current_task.kind`."
            if echo_identity else "Return only fields declared by the assigned response schema."
        )
        if self.brief:
            field, original = self.brief
            if instructions != original.strip():
                raise ValueError("Task instructions differ from the assigned brief")
            instructions = f"[{field}]\n{instructions}"
        if response_fields:
            identity += " Copy these response fields from current_task: " + _task_json(response_fields)
        return (
            f"{instructions}\n\n[TASK BATCH CONTEXT]\n"
            f"This JSON envelope is authoritative for the worker response. {identity}\n"
            f"{self.payload}"
        )

    def exposure_context(self, context: dict[str, Any], invocation: dict[str, Any]) -> dict[str, Any]:
        """Reference exact mirrors only. Hooks keep the original typed inputs."""
        if not isinstance(invocation.get("current_build_task"), dict) or not isinstance(
            invocation.get("dependency_task_outputs"), dict
        ):
            return context
        if self != self.from_context(
            invocation, task_key="current_build_task", include_lifecycle=self.include_lifecycle,
            prompt_field=self.brief[0] if self.brief else None,
        ):
            return context
        return {
            **context,
            "current_build_task": "See current_task in the task envelope.",
            "dependency_task_outputs": "See dependency_task_outputs in the task envelope.",
        }


# ==============================================================================
# CONTEXT CONVERSION UTILITIES
# ==============================================================================

def context_to_dict(container: Any) -> dict[str, Any]:
    """Convert context container to dictionary.
    
    Supports detached context surfaces only:
    - Objects with snapshot() method
    - Objects with to_dict() method
    - Plain dictionaries
    
    Args:
        container: Context container object
        
    Returns:
        Dictionary representation of context
    """
    if hasattr(container, "snapshot") and callable(getattr(container, "snapshot", None)):
        try:
            snap = container.snapshot()
            if isinstance(snap, dict):
                return snap
        except Exception:  # pragma: no cover
            pass
    try:
        if hasattr(container, "to_dict"):
            data = container.to_dict()
            return dict(data) if isinstance(data, dict) else {}
    except Exception:  # pragma: no cover
        pass
    if isinstance(container, dict):
        return dict(container)
    return {}


def stringify_context_value(value: Any, null_label: str | None) -> str:
    """Convert context value to display string.
    
    Args:
        value: Context value to stringify
        null_label: Label to use for None values (defaults to "None")
        
    Returns:
        String representation of value
    """
    if value is None:
        return null_label if null_label is not None else "None"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def format_template(template: str, mapping: dict[str, Any]) -> str:
    """Format template string with variable mapping.
    
    Args:
        template: Template string with {variable} placeholders
        mapping: Dictionary of variable names to values
        
    Returns:
        Formatted string
    """
    formatter = string.Formatter()
    try:
        return formatter.vformat(template, (), mapping)
    except Exception:  # pragma: no cover
        return template


# ==============================================================================
# EXPOSURE RENDERING
# ==============================================================================

def render_exposure_fragment(
    exposure: dict[str, Any],
    context_dict: dict[str, Any],
    fallback_variables: list[str],
) -> str:
    """Render a single exposure fragment with template and variables.
    
    Args:
        exposure: Exposure configuration dict with optional keys:
            - variables: List of variable names to expose
            - template: Optional template string
            - null_label: Label for null values
            - header: Optional header text
        context_dict: Current context variable values
        fallback_variables: Default variables if exposure.variables is empty
        
    Returns:
        Rendered exposure fragment string
    """
    if not isinstance(exposure, dict):
        return ""

    raw_variables = exposure.get("variables") or fallback_variables or []
    variables = [str(var).strip() for var in raw_variables if isinstance(var, str) and str(var).strip()]
    if not variables:
        return ""

    null_label = exposure.get("null_label")
    template = exposure.get("template")
    if template:
        mapping = defaultdict(lambda: stringify_context_value(None, null_label))
        for key, value in context_dict.items():
            mapping[key] = stringify_context_value(value, null_label if key in variables else None)
        rendered_body = format_template(str(template), mapping)
    else:
        rendered_body = "\n".join(
            f"{var.upper()}: {stringify_context_value(context_dict.get(var), null_label)}" for var in variables
        )

    if not isinstance(rendered_body, str) or not rendered_body.strip():
        return ""

    header = exposure.get("header")
    if isinstance(header, str) and header.strip():
        return f"{header.strip()}\n{rendered_body.strip()}"

    return rendered_body.strip()



# ==============================================================================
# MESSAGE COMPOSITION
# ==============================================================================

def merge_message_parts(existing: str, fragment: str, placement: str) -> str:
    """Merge new fragment into existing message with placement control.
    
    Args:
        existing: Existing message content
        fragment: New fragment to add
        placement: Placement mode - "replace", "prepend", or "append"
        
    Returns:
        Merged message string
    """
    placement_mode = (placement or "append").lower() if isinstance(placement, str) else "append"
    fragment = fragment.strip() if isinstance(fragment, str) else ""
    existing = existing.strip() if isinstance(existing, str) else ""
    if not fragment:
        return existing
    if placement_mode == "replace":
        return fragment
    if placement_mode == "prepend":
        parts = [fragment, existing]
    else:
        parts = [existing, fragment]
    joined = "\n\n".join(part for part in parts if part)
    return joined


def apply_context_exposures(
    base_message: str,
    exposures: list[dict[str, Any]],
    context_dict: dict[str, Any],
    fallback_variables: list[str],
) -> str:
    """Apply all context exposures to base message.
    
    Args:
        base_message: Base system message
        exposures: List of exposure configurations
        context_dict: Current context variable values
        fallback_variables: Default variables if no exposures configured
        
    Returns:
        Message with all exposures applied
    """
    effective_exposures: list[dict[str, Any]] = [
        exposure for exposure in exposures if isinstance(exposure, dict)
    ]
    if not effective_exposures and fallback_variables:
        effective_exposures = [{"variables": list(fallback_variables)}]

    message = base_message or ""
    for exposure in effective_exposures:
        fragment = render_exposure_fragment(exposure, context_dict, fallback_variables)
        placement = exposure.get("placement", "append") if isinstance(exposure, dict) else "append"
        message = merge_message_parts(message, fragment, placement)
    return message or base_message or ""


