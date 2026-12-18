"""Validate concept intake readiness without parsing conversational control words."""

from typing import Any

from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs


def _has_direction(context: Any) -> bool:
    if context.get("interview_input_received") is True:
        return True
    for key in ("saved_idea", "refinement_request", "pivot_description"):
        text = context.get(key)
        if isinstance(text, str) and text.strip():
            return True
    return bool(context.get("brownfield_build_path") or context.get("app_type") == "brownfield_app") and any(
        context.get(key) for key in (
            "existing_experience_summary", "app_intelligence_catalog", "app_intelligence_summary",
            "app_context_summary", "adoption_plan", "repo_summary",
        )
    )


def open_value_interview(context_variables: Any) -> str:
    """An empty launch has no model turn, including no speculative product recommendation."""
    if _has_direction(context_variables):
        return "I'll start from the details you provided."
    context_variables.set("interview_outcome", "needs_input")
    return "What would you like to build?"


def record_value_interview(agent_message: str, context_variables: Any = None) -> dict[str, str]:
    if context_variables is None:
        raise ValueError("Value interview requires runtime context")
    models, _ = load_workflow_structured_outputs("ValueEngine")
    result = models["ValueInterviewResult"].model_validate(
        detach(context_variables.get("structured_output"))
    ).model_dump(mode="json")
    if not result["agent_message"].strip():
        raise ValueError("Value interview requires a user-facing message")
    if agent_message != result["agent_message"]:
        raise ValueError("Value interview message must match its validated output")
    if not _has_direction(context_variables):
        return {"outcome": "needs_input"}
    return {"outcome": result["outcome"]}
