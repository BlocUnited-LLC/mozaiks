"""Semantic checks shared by the concept producer and Studio's owner review."""

from typing import Any


def validate_plan(plan: Any) -> None:
    fields = {"audience", "assumption", "experiment", "success_criteria", "reconsideration_criteria"}
    if not isinstance(plan, dict) or set(plan) != fields or not all(
        isinstance(value, str) and value.strip() for value in plan.values()
    ):
        raise ValueError("A validation plan must contain five nonempty statements")
