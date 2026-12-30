"""Semantic checks shared by the concept producer and Studio's owner review."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

Assessment = Literal["supports", "reconsider", "unclear"]
ValidationStep = Literal["no_plan", "run_test", "interpret", "mixed", "reconsider", "inconclusive", "supported"]


def validate_plan(plan: Any) -> None:
    fields = {"audience", "assumption", "experiment", "success_criteria", "reconsideration_criteria"}
    if not isinstance(plan, dict) or set(plan) != fields or not all(
        isinstance(value, str) and value.strip() for value in plan.values()
    ):
        raise ValueError("A validation plan must contain five nonempty statements")


def validation_next_step(plan: Any, observations: Sequence[Mapping[str, Any]]) -> ValidationStep:
    """Summarize only the owner's assessments against this proposal's criteria."""
    try:
        validate_plan(plan)
    except ValueError:
        return "no_plan"
    assessments = [row.get("assessment") for row in observations if row.get("kind") != "peer_reply"]
    if not assessments:
        return "run_test"
    if "supports" in assessments and "reconsider" in assessments:
        return "mixed"
    if "unclear" in assessments:
        return "inconclusive"
    if "reconsider" in assessments:
        return "reconsider"
    if all(value == "supports" for value in assessments):
        return "supported"
    return "interpret"
