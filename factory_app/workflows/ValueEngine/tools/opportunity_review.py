"""Persist the private, pre-concept comparison from one existing research turn."""

from typing import Any

from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs


def validated_opportunity(value: Any) -> dict[str, Any]:
    models, _ = load_workflow_structured_outputs("ValueEngine")
    review = models["OpportunityReview"].model_validate(detach(value)).model_dump(mode="json")
    alternatives = review["alternatives"]
    perspectives = review["peer_hypotheses"]
    if not alternatives or not perspectives:
        raise ValueError("Compare at least one alternative and consider a simulated perspective")
    statements = [text for name, text in review.items() if name not in {"alternatives", "peer_hypotheses"}]
    statements.extend(perspectives)
    statements.extend(text for item in alternatives for text in item.values())
    if any(not text.strip() for text in statements):
        raise ValueError("An opportunity review cannot contain blank statements")
    return review


def record_opportunity_review(agent_message: str, context_variables: Any = None) -> dict[str, str]:
    if context_variables is None or context_variables.get("interview_outcome") != "ready":
        raise ValueError("Complete the idea interview before comparing alternatives")
    review = validated_opportunity(context_variables.get("structured_output"))
    if agent_message != review["agent_message"]:
        raise ValueError("Use the finding from the current research turn")
    if any(item["basis"] == "app_context" for item in review["alternatives"]) and not any(
        context_variables.get(key) for key in (
            "app_intelligence_catalog", "app_context_summary", "existing_experience_summary", "app_intelligence_summary",
        )
    ):
        raise ValueError("A comparison based on the app needs supplied app context")
    context_variables.set("opportunity_review", review)
    return {"outcome": "ready"}
