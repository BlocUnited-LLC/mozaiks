"""Persist the private, pre-concept comparison from one existing research turn."""

import re
from collections.abc import Mapping
from typing import Any

from factory_app.workflows._shared.benchmarks import BenchmarkSpec
from factory_app.workflows._shared.platform.build_target import require_build_binding
from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from mozaiksai.core.workflow.ui_tools import use_ui_tool


def _reference(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def validated_market_evidence(value: Any) -> dict[str, Any]:
    """Only the host's bounded report snapshot may travel with the proposal."""
    data = detach(value)
    if (not isinstance(data, dict) or set(data) - {"report_id", "summary", "benchmark_suggestion", "market_decision"}
            or "report_id" not in data or "summary" not in data
            or not _reference(data["report_id"]) or not isinstance(data["summary"], str)
            or not data["summary"].strip() or len(data["summary"]) > 6000):
        raise ValueError("Invalid market evidence")
    report: dict[str, Any] = {"report_id": data["report_id"], "summary": data["summary"]}
    if "market_decision" in data:
        # A selected report can recommend a direction. It cannot supply an
        # assessment, an owner action, or instructions for the builder.
        advice = data["market_decision"]
        if (not isinstance(advice, dict) or set(advice) != {"decision", "baseline"}
                or advice["decision"] not in ("try_existing", "compare", "verify")):
            raise ValueError("Invalid market recommendation")
        name = advice["baseline"]
        if (not isinstance(name, str) or not 1 <= len(name) <= 160 or not name.isprintable()
                or not re.fullmatch(r"\w(?:[\w &+(),–—-]|\.(?=\d)|(?<=\w)['’/](?=\w))*", name.strip())):
            raise ValueError("Invalid market comparison name")
        report["market_decision"] = {"decision": advice["decision"], "baseline": name.strip()}
    if "benchmark_suggestion" in data:
        suggested = BenchmarkSpec.model_validate(data["benchmark_suggestion"])
        if suggested.journey_id:
            raise ValueError("Only the owner can bind a journey")
        report["benchmark_suggestion"] = suggested.model_dump(mode="json", exclude_none=True)
    return report


def ground_app_basis(context: Any, comparison: dict[str, Any]) -> bool:
    """Downgrade only an unsupported app attribution in a validated, detached draft."""
    if comparison["basis"] != "app_context":
        return False
    for key in ("app_intelligence_catalog", "app_context_summary"):
        value = context.get(key)
        if (isinstance(value, Mapping) and value
                and value.get("available", True) is True and value.get("present", True) is True):
            return False
    for key in ("existing_experience_summary", "app_intelligence_summary"):
        value = context.get(key)
        if isinstance(value, str) and value.strip():
            return False
    comparison["basis"] = "hypothesis"
    return True


async def _selected_report(context: Any, review: dict[str, Any], *, corrected: bool) -> dict[str, Any] | None:
    app_id, user_id, chat_id = (context.get(key) for key in ("app_id", "user_id", "chat_id"))
    if context.get("workflow_name") != "ValueEngine" or not all(
        isinstance(value, str) and value.strip() for value in (app_id, user_id, chat_id)
    ):
        return None
    try:
        binding = require_build_binding(context)
    except ValueError:
        return None
    scope = {
        "workflow_name": "ValueEngine", "app_id": app_id, "user_id": user_id, "chat_id": chat_id,
        "build_registry_id": binding.build_registry_id, "target_app_id": binding.target_app_id,
        "build_id": binding.build_id, "opportunity_review": review,
    }
    hooks = get_platform_hooks()
    prepared = await hooks.call_workflow_evidence(phase="prepare", **scope, review_id=None, report_id=None)
    if not prepared or not _reference(prepared.get("review_id")):
        return None
    review_id = prepared["review_id"]
    payload = {"chat_id": chat_id, "review_id": review_id, "opportunity_review": detach(review)}
    if corrected:
        payload["unverified_app_context"] = True
    tenant, workspace = prepared.get("tenant_id"), prepared.get("workspace_id")
    if tenant is not None or workspace is not None:
        if not all(isinstance(value, str) and re.fullmatch(r"\S{1,256}", value) for value in (tenant, workspace)):
            return None
        payload.update(tenant_id=tenant, workspace_id=workspace)
    reply = await use_ui_tool(
        "record_opportunity_review", payload, chat_id=chat_id, workflow_name="ValueEngine", display="inline",
    )
    # A basic continuation and a stale or forged reply both attach nothing.
    # Only the authenticated server can resolve the selected opaque reference.
    if (not isinstance(reply, dict) or reply.get("action") != "use_evidence" or reply.get("review_id") != review_id
            or set(reply) - {"action", "review_id", "report_id", "ui_event_id"} or not _reference(reply.get("report_id"))):
        return None
    report_id = reply["report_id"]
    resolved = await hooks.call_workflow_evidence(phase="resolve", **scope, review_id=review_id, report_id=report_id)
    if not resolved or resolved.get("report_id") != report_id:
        return None
    try:
        return validated_market_evidence(resolved)
    except ValueError:
        return None


def validated_opportunity(value: Any) -> dict[str, Any]:
    models, _ = load_workflow_structured_outputs("ValueEngine")
    review: dict[str, Any] = models["OpportunityReview"].model_validate(detach(value)).model_dump(mode="json")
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


async def record_opportunity_review(agent_message: str, context_variables: Any = None) -> dict[str, str]:
    if context_variables is None or context_variables.get("interview_outcome") != "ready":
        raise ValueError("Complete the idea interview before comparing alternatives")
    review = validated_opportunity(context_variables.get("structured_output"))
    if agent_message != review["agent_message"]:
        raise ValueError("Use the finding from the current research turn")
    # Use the same attribution for the host's review ID, the owner and replay.
    corrected = False
    for item in review["alternatives"]:
        if ground_app_basis(context_variables, item):
            corrected = True
    context_variables.set("opportunity_review", review)
    context_variables.set("market_evidence", await _selected_report(context_variables, review, corrected=corrected))
    return {"outcome": "ready"}
