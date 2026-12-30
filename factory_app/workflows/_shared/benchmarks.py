"""Owner-approved task benchmarks. No model, provider, clock or mutable scoring policy."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Final, Literal, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA: Final = "mozaiks.benchmark.v1"
RECORD_FIXTURE = "mozaiks.record-pair.v1"
LIMIT = 1_000_000


class BenchmarkSpec(BaseModel):
    """One lower-is-better metric, subject to the task's correctness check."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal["mozaiks.benchmark.v1"] = SCHEMA
    task: str = Field(min_length=1, max_length=500)
    fixture: str = Field(min_length=1, max_length=500)
    metric: Literal["actions", "reentries", "errors", "seconds", "absolute_error"]
    max_value: int = Field(ge=0, le=LIMIT)
    journey_id: str | None = Field(
        default=None, max_length=120,
        pattern=r"^(@unique-(create|edit|search)|[A-Za-z0-9][A-Za-z0-9_.-]*-(create|search|edit-[A-Za-z0-9_.-]+))$",
    )

    @field_validator("task", "fixture")
    @classmethod
    def _nonempty(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("Describe the task and test conditions")
        return value

    @model_validator(mode="after")
    def _binding(self) -> BenchmarkSpec:
        if self.journey_id:
            if self.metric != "actions" or self.fixture != RECORD_FIXTURE:
                raise ValueError("An automatic journey requires the record-pair fixture and action count")
        elif self.fixture == RECORD_FIXTURE:
            raise ValueError("Choose a record journey for this fixture")
        return self

    @property
    def fingerprint(self) -> str:
        payload = self.model_dump(mode="json", exclude_none=True)
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _count(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= LIMIT


def _result(spec: BenchmarkSpec, source: str, value: int | None, correct: bool | None) -> dict[str, Any]:
    target = "unverified"
    if correct is False:
        target = "missed"
    elif correct is True and _count(value):
        target = "met" if value <= spec.max_value else "missed"
    return {"protocol_id": spec.fingerprint, "metric": spec.metric, "max_value": spec.max_value,
            "source": source, "value": value, "correct": correct, "target": target}


def owner_result(spec: BenchmarkSpec, *, fingerprint: str, value: int, correct: bool) -> dict[str, Any]:
    """An observation can never identify itself as instrumented evidence."""
    if fingerprint != spec.fingerprint or not _count(value) or type(correct) is not bool:
        raise ValueError("Use the approved test and a whole, non-negative measurement")
    return _result(spec, "owner", value, correct)


def _matches_journey(selector: str | None, actual: object) -> bool:
    if not selector or not isinstance(actual, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", actual):
        return False
    if not selector.startswith("@unique-"):
        return selector == actual
    # The trusted compiler resolves uniqueness over the entire catalog before running a check.
    operation = selector.removeprefix("@unique-")
    return bool(re.search(r".-edit-.+", actual)) if operation == "edit" else actual.endswith("-" + operation)


def factory_result(
    spec: BenchmarkSpec, *, build_id: str, journey_id: str, actions: int | None, correct: bool | None,
) -> dict[str, Any]:
    """Accept only a matching host-instrumented record check, never a generated score."""
    bound = _matches_journey(spec.journey_id, journey_id)
    if (not isinstance(build_id, str) or not build_id.strip() or not bound
            or type(correct) is not bool or (not _count(actions) and not (correct is False and actions is None))):
        actions = correct = None
    return {**_result(spec, "factory", actions, correct),
            "journey_id": journey_id if bound else spec.journey_id, "build_id": build_id}


def compare_results(
    spec: BenchmarkSpec, *, candidate: dict[str, Any], baseline: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compare like observations only. Raw measurements come from trusted callers."""
    def outcome(verdict: str, reason: str, delta: int | None = None) -> dict[str, Any]:
        return {"verdict": verdict, "reason": reason, "delta": delta}

    protocol = spec.fingerprint
    for row in (candidate, baseline):
        if (not isinstance(row, dict) or row.get("protocol_id") != protocol
                or row.get("metric") != spec.metric or row.get("max_value") != spec.max_value
                or not _count(row.get("value")) or type(row.get("correct")) is not bool):
            return outcome("inconclusive", "Two complete trials under the same protocol are required.")
    assert baseline is not None
    source = candidate.get("source")
    if source not in ("owner", "factory") or source != baseline.get("source"):
        return outcome("inconclusive", "The trials use different measurement methods.")
    if source == "factory" and (
        not spec.journey_id or not baseline.get("build_id") or not candidate.get("build_id")
        or baseline["build_id"] == candidate["build_id"]
        or candidate.get("journey_id") != baseline.get("journey_id")
        or not _matches_journey(spec.journey_id, candidate.get("journey_id"))
    ):
        return outcome("inconclusive", "Choose two different builds of this journey.")
    if not candidate["correct"]:
        return outcome("incorrect", "The candidate failed the task's correctness check.")
    if not baseline["correct"]:
        return outcome("inconclusive", "The baseline did not complete the task correctly.")
    delta = candidate["value"] - baseline["value"]
    if delta == 0:
        return outcome("unchanged", "The measurements are equal.", 0)
    if delta < 0:
        return outcome("improved", "The candidate used fewer units on this task.", delta)
    return outcome("regressed", "The candidate used more units on this task.", delta)
