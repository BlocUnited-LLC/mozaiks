"""Runtime structured-output validation for workflow agent replies."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import UnionType
from typing import Annotated, Any, Union, get_args, get_origin

from pydantic import AliasChoices, AliasPath, BaseModel, Discriminator, RootModel, ValidationError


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


def _is_model(value: Any) -> bool:
    try:
        return isinstance(value, type) and issubclass(value, BaseModel)
    except TypeError:
        return False


def _union_members(annotation: Any) -> tuple[Any, ...]:
    """The non-None members of a union of two or more types, else ()."""
    if get_origin(annotation) not in (Union, UnionType):
        return ()
    members = tuple(arg for arg in get_args(annotation) if arg is not type(None))
    return members if len(members) > 1 else ()


_STOP = object()  # The walk cannot follow the schema further; keep these errors as they are.


def _discriminated(metadata: Any) -> bool:
    return isinstance(metadata, Discriminator) or getattr(metadata, "discriminator", None) is not None


def _strip(annotation: Any) -> Any:
    """Unwrap Annotated and a single-member Optional, which add no location segment.

    A discriminated union validates only its selected member, so there is
    nothing to condense, and its tags are discriminator values that need not
    name a member class: the walk stops there.
    """
    while True:
        if get_origin(annotation) is Annotated:
            annotation, *metadata = get_args(annotation)
            if any(_discriminated(item) for item in metadata):
                return _STOP
        elif get_origin(annotation) in (Union, UnionType) and not _union_members(annotation):
            members = [arg for arg in get_args(annotation) if arg is not type(None)]
            if len(members) != 1:
                return annotation
            annotation = members[0]
        else:
            return annotation


def _direct_keys(name: str, field: Any) -> set[Any]:
    """Single-segment keys a field's errors are located under."""
    keys: set[Any] = {name}
    for alias in (field.alias, field.validation_alias):
        if isinstance(alias, str):
            keys.add(alias)
        elif isinstance(alias, AliasChoices):
            keys.update(choice for choice in alias.choices if isinstance(choice, str))
    return keys


def _path_heads(field: Any) -> set[Any]:
    """First segments of a field's multi-segment validation alias paths."""
    alias = field.validation_alias
    paths = [alias] if isinstance(alias, AliasPath) else (
        [choice for choice in alias.choices if isinstance(choice, AliasPath)]
        if isinstance(alias, AliasChoices) else [])
    return {path.path[0] for path in paths if path.path}


def _union_sites(model_cls: Any, loc: tuple[Any, ...]) -> list[tuple[tuple[Any, ...], str]]:
    """Each (location prefix, member tag) where ``loc`` passes through a union in the schema.

    The location is walked alongside the model's own annotations: a field name
    into its annotation, a list index into the item type, a dict key into the
    value type. Only where the schema is a union is the next segment a member
    tag, so a dict key or field that happens to share a model's name is never
    mistaken for one (Codex review of #1218). Where the schema cannot be
    followed unambiguously (a dict key error, a segment claimed by two fields or
    by an alias path, a model that allows extra data, a discriminated union, a
    member tag that is not a class name) the walk stops, and the rest of the
    location is never condensed.
    """
    sites: list[tuple[tuple[Any, ...], str]] = []
    annotation: Any = model_cls
    index = 0
    while True:
        annotation = _strip(annotation)
        if annotation is _STOP:
            return sites
        if _is_model(annotation) and issubclass(annotation, RootModel):
            annotation = annotation.model_fields["root"].annotation
            continue
        if index >= len(loc):
            return sites
        segment = loc[index]
        if members := _union_members(annotation):
            sites.append((tuple(loc[:index]), str(segment)))
            annotation = next((member for member in members if _is_model(member) and member.__name__ == segment), None)
            index += 1
            if annotation is None:
                return sites  # A non-model member's tag cannot be followed further.
            continue
        if _is_model(annotation):
            if annotation.model_config.get("extra") == "allow":
                # Extra data may sit under any key, even an aliased field's own
                # name (Codex review round 4), so no segment names a field for sure.
                return sites
            claims = [(direct, field) for name, field in annotation.model_fields.items()
                      for direct in [segment in _direct_keys(name, field)]
                      if direct or segment in _path_heads(field)]
            if len(claims) != 1 or not claims[0][0] or _discriminated(claims[0][1]):
                # Unknown; claimed by two fields or by an alias path's first step
                # (Codex review round 3: AliasPath("payload", "A") beside an alias
                # "payload"); or discriminated.
                return sites
            annotation = claims[0][1].annotation
        elif get_origin(annotation) is tuple and isinstance(segment, int):
            args = get_args(annotation)
            if len(args) == 2 and args[1] is Ellipsis:
                annotation = args[0]
            elif 0 <= segment < len(args):
                annotation = args[segment]
            else:
                return sites
        elif get_origin(annotation) in (list, set, frozenset, Sequence) and isinstance(segment, int):
            args = get_args(annotation)
            annotation = args[0] if args else Any
        elif get_origin(annotation) in (dict, Mapping):
            if loc[index + 1:index + 2] == ("[key]",):
                return sites  # A key error: the value type is not involved.
            args = get_args(annotation)
            annotation = args[1] if len(args) == 2 else Any
        else:
            return sites
        index += 1


def _short_input(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def describe_validation_error(exc: ValidationError, model_cls: Any) -> str:
    """Pydantic's errors, keeping only the closest member type of each union.

    A value that fits no member of a union fails every member, and pydantic
    lists each member's errors. For a union of many page configs, one invented
    field became 428 errors and the one that mattered was buried (live run 55,
    mozaiks#1198). At each union in the schema, only the closest member types
    are kept, and their names stay in each error path. Closest means: the value
    is the member's kind (it was not rejected at the member's own root), then
    the fewest errors. Errors outside unions are all kept, and the number left
    out is stated.
    """
    errors = exc.errors(include_url=False)
    sites_of = {index: _union_sites(model_cls, tuple(error["loc"])) for index, error in enumerate(errors)}

    scores: dict[tuple[Any, ...], dict[str, list[int]]] = {}
    for index, error in enumerate(errors):
        for site, member in sites_of[index]:
            score = scores.setdefault(site, {}).setdefault(member, [0, 0])
            score[0] |= int(len(error["loc"]) == len(site) + 1)  # The member rejected the value outright.
            score[1] += 1
    closest = {
        site: {member for member, score in members.items() if score == min(members.values())}
        for site, members in scores.items() if len(members) > 1
    }
    kept = [
        error for index, error in enumerate(errors)
        if all(member in closest.get(site, {member}) for site, member in sites_of[index])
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
