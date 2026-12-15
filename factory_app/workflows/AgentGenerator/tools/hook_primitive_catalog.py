from __future__ import annotations

import json
import logging
from typing import Any

from factory_app.workflows._shared.workflow_integration import workflow_result_write_plans
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.declarative.contracts import (
    ImageGenerationSpec,
    WorkflowProgressConfig,
)
from mozaiksai.core.workflow.transition_ui_catalog import (
    format_transition_ui_catalog_guidance,
)
from mozaiksai.core.workflow.ui_primitives import (
    format_generated_component_ui_primitive_guidance,
)
from mozaiksai.core.workflow.ui_surface_taxonomy import format_ui_surface_taxonomy_guidance
from mozaiksai.core.workflow.workflow_ui_catalog import (
    format_workflow_ui_catalog_guidance,
)

logger = logging.getLogger(__name__)

_HEADER = "[SHIPPED UI PRIMITIVES]"
_TARGET_AGENTS = {"ToolPlanningAgent", "ToolsManagerAgent", "UIFileGenerator", "WorkflowBundleBuilderAgent"}
_SURFACE_HEADER = "[UI SURFACE TAXONOMY]"
_WORKFLOW_HEADER = "[WORKFLOW UI PRIMITIVE CATALOG]"
_TRANSITION_HEADER = "[TRANSITION UI PRIMITIVE CATALOG]"
_PROGRESS_HEADER = "[WORKFLOW PROGRESS CONTRACT]"
_MEDIA_HEADER = "[GENERATED MEDIA REVIEW CONTRACT]"
_TRANSITION_TARGET_AGENTS = {"PackMetadataAgent", "UIFileGenerator"}


def _apply_system_message(agent: Any, message: str) -> None:
    updater = getattr(agent, "update_system_message", None)
    if callable(updater):
        updater(message)
    elif hasattr(agent, "_system_message"):
        agent._system_message = message
    else:
        agent._system_message = message
    agent._mozaiks_base_system_message = message


def _update_section(agent: Any, header: str, body: str) -> None:
    current = getattr(agent, "system_message", None) or getattr(agent, "_system_message", "") or ""
    section = f"{header}\n{body}"
    if header in current:
        prefix = current.split(header, 1)[0].rstrip()
        new_message = f"{prefix}\n\n{section}" if prefix else section
    else:
        new_message = f"{current}\n\n{section}" if current else section

    if new_message == current:
        return

    _apply_system_message(agent, new_message)


def _requires_background_write(agent: Any) -> bool:
    # The result materializer accepts only BackendOnly workflows. Descriptions,
    # names and pattern choices alone never rule out a custom interactive UI.
    getter = getattr(getattr(agent, "context_variables", None), "get", None)
    if not callable(getter) or getter("current_task_batch_id") != "workflow_generation_tasks":
        return False
    task = detach(getter("current_task"))
    if not isinstance(task, dict) or not task.get("result_write_plans"):
        return False
    try:
        return bool(workflow_result_write_plans(task))
    except ValueError:
        return False


def inject_primitive_catalog(agent: Any, messages: list[dict[str, Any]]) -> None:
    agent_name = getattr(agent, "name", "")
    if agent_name not in _TARGET_AGENTS and agent_name not in _TRANSITION_TARGET_AGENTS:
        return

    try:
        builder = agent_name == "WorkflowBundleBuilderAgent"
        if agent_name in _TARGET_AGENTS and not (builder and _requires_background_write(agent)):
            guidance = format_generated_component_ui_primitive_guidance()
            rules = [
                "Rules:",
                "- Use only the shipped primitive names listed here.",
                "- If the desired UI is richer, compose it from these primitives instead of inventing a new primitive name.",
                "- If upstream context requests an unknown primitive, treat that as invalid rather than silently substituting.",
            ]
            if agent_name == "ToolPlanningAgent":
                rules.append("- `primitives_hint` must contain only names from this catalog.")
                rules.append("- When the workflow primitive catalog says a surface maps to a shipped shared component, prefer that component directly instead of inventing a wrapper name.")
            if agent_name == "UIFileGenerator":
                rules.append("- Generated React imports must come only from this catalog.")
                rules.append("- If the workflow primitive catalog maps a surface to a shipped shared component, do not generate bespoke React for it unless a thin wrapper is explicitly required.")

            body = f"{guidance}\n\n" + "\n".join(rules)
            _update_section(agent, _SURFACE_HEADER, format_ui_surface_taxonomy_guidance())
            _update_section(agent, _HEADER, body)
            _update_section(agent, _WORKFLOW_HEADER, format_workflow_ui_catalog_guidance())

        if builder:
            _update_section(
                agent,
                _PROGRESS_HEADER,
                "Optional ui_config.yaml progress value, validated by the runtime. "
                "Use stages for observed work; labels are public. Tools report actual counts "
                "through emit_tool_progress_event. Do not generate shell UI or estimate percentages.\n"
                + json.dumps(WorkflowProgressConfig.model_json_schema(), separators=(",", ":")),
            )
            _update_section(
                agent,
                _MEDIA_HEADER,
                "Optional agents.yaml image_generation value, validated by the runtime. "
                "Image generation is enabled when this object is present. "
                "emit_ui defaults to true for the shared generated-media review card. "
                "Set emit_ui: false only when the workflow or app supplies its own review surface. "
                "Assets are still persisted and exposed through generated_media_assets and "
                "last_generated_media_assets; this option neither publishes media nor hides agent text.\n"
                + json.dumps(ImageGenerationSpec.model_json_schema(), separators=(",", ":")),
            )

        if agent_name in _TRANSITION_TARGET_AGENTS:
            _update_section(agent, _TRANSITION_HEADER, format_transition_ui_catalog_guidance())

        logger.info("[%s] Updated UI guidance", agent_name)
    except Exception as exc:
        logger.error("[%s] Failed to inject primitive catalog: %s", agent_name, exc)


__all__ = ["inject_primitive_catalog"]
