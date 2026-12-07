"""Runtime structured-output validation for workflow agent replies."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, get_args

from pydantic import BaseModel, ValidationError


@dataclass(slots=True)
class StructuredOutputValidation:
    """Result of validating one agent reply against a structured-output model."""

    agent_name: str
    model_name: str
    raw_data: dict[str, Any]
    structured_data: dict[str, Any] | None
    validation_passed: bool
    error: str | None = None


_JSON_FENCE_RE = re.compile(
    r"^\s*```(?:json|JSON)?\s*(?P<body>.*?)\s*```\s*$",
    re.DOTALL,
)


def normalize_json_candidate_text(value: str) -> str:
    """Return JSON text from a raw or fenced JSON candidate."""

    text = str(value or "").strip()
    match = _JSON_FENCE_RE.match(text)
    if match:
        return match.group("body").strip()
    return text


def reply_body_to_data(reply: Any) -> Any:
    """Normalize an AG2 reply, envelope body, dict, list, or Pydantic model."""

    body = getattr(reply, "body", reply)
    if isinstance(body, BaseModel):
        return body.model_dump(mode="json")
    if isinstance(body, (dict, list)):
        return body
    if isinstance(body, str):
        text = normalize_json_candidate_text(body)
        if not text:
            return text
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return body
    return body


def _normalized_agent_name(value: str) -> str:
    return "".join(ch.lower() for ch in str(value or "") if ch.isalnum())


def structured_model_for_agent(structured_registry: Mapping[str, Any] | None, agent_name: str) -> Any | None:
    """The agent's registered structured-output model: by exact name, else ignoring case and punctuation.

    The one lookup rule for every consumer, so the packet check, the end-of-run
    WAL check and the channel-turn correction always resolve the same contract.
    """
    if not structured_registry:
        return None
    if agent_name in structured_registry:
        return structured_registry[agent_name]
    agent_key = _normalized_agent_name(agent_name)
    for candidate_name, model_cls in structured_registry.items():
        if _normalized_agent_name(candidate_name) == agent_key:
            return model_cls
    return None


def _model_names(model_cls: Any) -> frozenset[str]:
    """Every model class name reachable from ``model_cls``'s fields.

    Pydantic tags each member of a failing union with its class name in the
    error location, so these names are exactly the union member tags.
    """
    names: set[str] = set()
    stack: list[Any] = [model_cls]
    while stack:
        item = stack.pop()
        try:
            is_model = isinstance(item, type) and issubclass(item, BaseModel)
        except TypeError:
            is_model = False
        if is_model:
            if item.__name__ not in names:
                names.add(item.__name__)
                stack.extend(field.annotation for field in item.model_fields.values())
        else:
            stack.extend(get_args(item))
    return frozenset(names)


def _short_input(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def describe_validation_error(exc: ValidationError, model_cls: Any) -> str:
    """Pydantic's errors, keeping only the closest member type of each union.

    A value that fits no member of a union fails every member, and pydantic
    lists each member's errors. For a union of many page configs, one invented
    field became 428 errors and the one that mattered was buried (live run 55,
    mozaiks#1198). At each union, only the member type(s) with the fewest
    errors are kept; its name stays in each error path. Errors outside unions
    are all kept, and the number left out is stated.
    """
    names = _model_names(model_cls)
    errors = exc.errors(include_url=False)

    def unions(loc: tuple[Any, ...]) -> list[tuple[tuple[Any, ...], str]]:
        return [(tuple(loc[:index]), part) for index, part in enumerate(loc)
                if index and isinstance(part, str) and part in names]

    counts: dict[tuple[Any, ...], dict[str, int]] = {}
    for error in errors:
        for site, member in unions(error["loc"]):
            members = counts.setdefault(site, {})
            members[member] = members.get(member, 0) + 1
    closest = {
        site: {member for member, count in members.items() if count == min(members.values())}
        for site, members in counts.items() if len(members) > 1
    }
    kept = [
        error for error in errors
        if all(member in closest.get(site, {member}) for site, member in unions(error["loc"]))
    ]
    lines = [f"{len(kept)} validation error{'' if len(kept) == 1 else 's'} for {model_cls.__name__}"]
    for error in kept:
        lines.append(".".join(str(part) for part in error["loc"]) or "(root)")
        lines.append(f"  {error['msg']} [type={error['type']}, input_value={_short_input(error.get('input'))}]")
    if omitted := len(errors) - len(kept):
        paths = ", ".join(sorted(".".join(str(part) for part in site) for site in closest))
        lines.append(
            f"{omitted} errors for types that fit {paths} less closely were left out; "
            "each path above names the closest type."
        )
    return "\n".join(lines)


def validate_agent_structured_output(
    *,
    agent_name: str,
    reply: Any,
    structured_registry: Mapping[str, Any],
) -> StructuredOutputValidation | None:
    """Validate an agent reply when the agent has a registered model.

    Returns `None` when the agent has no structured-output contract. A returned
    result always means the agent was contract-bound, with `validation_passed`
    describing whether the reply satisfied that contract.
    """

    model_cls = structured_model_for_agent(structured_registry, agent_name)
    if model_cls is None:
        return None

    model_name = getattr(model_cls, "__name__", str(model_cls))
    raw_data = reply_body_to_data(reply)
    if not isinstance(raw_data, dict):
        return StructuredOutputValidation(
            agent_name=agent_name,
            model_name=model_name,
            raw_data={},
            structured_data=None,
            validation_passed=False,
            error="structured output was not a JSON object",
        )

    try:
        validated = model_cls.model_validate(raw_data)
    except Exception as exc:
        return StructuredOutputValidation(
            agent_name=agent_name,
            model_name=model_name,
            raw_data=dict(raw_data),
            structured_data=None,
            validation_passed=False,
            error=describe_validation_error(exc, model_cls) if isinstance(exc, ValidationError) else str(exc),
        )

    return StructuredOutputValidation(
        agent_name=agent_name,
        model_name=model_name,
        raw_data=dict(raw_data),
        structured_data=validated.model_dump(mode="json"),
        validation_passed=True,
    )


__all__ = [
    "StructuredOutputValidation",
    "describe_validation_error",
    "normalize_json_candidate_text",
    "reply_body_to_data",
    "structured_model_for_agent",
    "validate_agent_structured_output",
]
