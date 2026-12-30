"""Scope AppPlanAgent's static instructions without filtering the owner's inputs."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from factory_app.workflows._shared.platform.build_target import require_build_binding
from mozaiksai.core.workflow.agents.factory import _compose_prompt_sections
from mozaiksai.core.workflow.generator_support.module_action_inventory import is_initial_app_build


def _inactive_sections(context: Any) -> set[str]:
    """Keep both sections unless the session and the selected path agree."""
    try:
        binding = require_build_binding(context)
    except ValidationError:
        return set()

    mode = context.get("build_mode")
    sequence = context.get("workflow_sequence")
    app_type = context.get("app_type")
    summary = context.get("app_context_summary") or {}
    if not isinstance(summary, dict):
        return set()
    # Discovery can establish provenance before the adoption path is selected.
    existing = summary.get("mode") == "brownfield" or any(context.get(key) for key in (
        "brownfield_build_path", "brownfield_registration", "ownership_boundary", "adoption_plan",
    ))
    if binding.phase == "refinement":
        if mode == "revision" and app_type == "greenfield_app" and not existing and sequence in (
            "app_revision", "app_surface_revision", "design_revision", "conceptual_replan", "full_rebuild",
            "workflow_revision", "subscription_revision", "subscription_patch", "theme_revision", "theme_patch",
        ):
            return {"brownfield_scope"}
        return set()

    if mode != "initial" or context.get("trigger_source") == "refinement":
        return set()
    refs = context.get("artifact_version_refs") or {}
    if not isinstance(refs, dict) or refs.get("app_bundle") or context.get("artifact_kind") == "app_bundle":
        return set()
    if any(context.get(key) for key in (
        "app_build_plan", "generated_files", "revision_source_artifact_version_id", "revision_first_generation",
        "change_request_id", "revision_id", "revision_scope", "revision_origin_workflow", "subscription_revision_baseline",
        "refinement_request", "refinement_request_meta", "carry_forward_modules", "previous_app_bundle_ref",
        "app_context_required", "retry_plan_source",
    )):
        return set()
    # Discovery supplies a context version even on a first adoption.
    if app_type == "brownfield_app" and (sequence, context.get("brownfield_build_path")) in (
        ("brownfield_overlay_generation", "light_integration"),
        ("brownfield_module_generation", "full_migration"),
    ):
        return {"revision_scope"}
    if existing or context.get("current_app_context_version_id"):
        return set()
    if app_type in (None, "greenfield_app") and is_initial_app_build({}, context):
        return {"revision_scope", "brownfield_scope"}
    return set()


def scope_plan_instructions(agent: Any, messages: list[dict[str, Any]]) -> None:
    """Run first, while the exact registered prompt still precedes any exposed values."""
    del messages
    if getattr(agent, "name", None) != "AppPlanAgent":
        return
    inactive = _inactive_sections(getattr(agent, "context_variables", None))
    if not inactive:
        return

    from mozaiksai.core.workflow.workflow_manager import workflow_manager

    sections: Any = workflow_manager.get_config("AppGenerator")
    for key in ("agents", "agents", "AppPlanAgent", "prompt_sections"):
        if not isinstance(sections, dict):
            return
        sections = sections.get(key)
    if not isinstance(sections, list) or not all(isinstance(section, dict) for section in sections):
        return
    required = {"revision_scope", "brownfield_scope", "instructions", "output_format"}
    if not required.issubset(section.get("id") for section in sections):
        return
    original = _compose_prompt_sections(sections)
    message = agent.system_message
    if not isinstance(message, str) or (message != original and not message.startswith(original + "\n\n")):
        return
    active = [section for section in sections if section.get("id") not in inactive]
    agent.update_system_message(_compose_prompt_sections(active) + message[len(original):])
