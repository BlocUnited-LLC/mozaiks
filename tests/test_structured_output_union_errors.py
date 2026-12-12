"""Structured output errors name the closest type of each union, not every type.

Live run 55 (mozaiks#1198): AppSchemaAgent wrote a ResourceTable section config
with one invented field, `data: []`. The section config is a union of 30 page
primitive configs, so pydantic reported 428 errors, one per failing field of
every type. The one that mattered (`AppResourceTableConfig.data: Extra inputs
are not permitted`) was buried; three attempts and a task recovery repeated
the field, and the build ended.
"""
from __future__ import annotations

from typing import Literal

import pytest
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    ValidationError,
)

from mozaiksai.core.workflow.outputs.runtime_validation import (
    describe_validation_error,
    validate_agent_structured_output,
)
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Header(_Strict):
    title: str
    subtitle: str | None = None


class Table(_Strict):
    columns: list[str]
    search: bool = False


class Chart(_Strict):
    kind: Literal["bar", "line"]
    series: list[float]


class Section(_Strict):
    id: str
    config: Header | Table | Chart


class Page(_Strict):
    name: str
    sections: list[Section]


def _errors_for(model, data) -> str:
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    return describe_validation_error(caught.value, model)


def test_a_union_reports_only_its_closest_type():
    message = _errors_for(Page, {"name": "Roster", "sections": [
        {"id": "ok", "config": {"title": "Roster"}},
        {"id": "table", "config": {"columns": ["name"], "data": []}},
    ]})

    assert message.startswith("1 validation error for Page")
    assert "sections.1.config.Table.data\n  Extra inputs are not permitted" in message
    assert "Header" not in message.split("\n", 1)[1].replace("closest type", "")
    assert "Chart." not in message
    assert "7 errors for types that fit sections.1.config less closely were left out" in message


def test_errors_outside_unions_are_all_kept():
    message = _errors_for(Page, {"name": 7, "sections": [{"id": "a", "config": {"title": "T", "extra": 1}}]})

    assert message.startswith("2 validation errors for Page")
    assert "name\n  Input should be a valid string" in message
    assert "sections.0.config.Header.extra\n  Extra inputs are not permitted" in message


def test_types_that_fit_equally_well_are_all_shown():
    # One error for each of Header (missing title) and Table (missing columns).
    message = _errors_for(Section, {"id": "s", "config": {}})

    assert "config.Header.title" in message and "config.Table.columns" in message
    assert "config.Chart" not in message


class A(_Strict):
    x: int
    y: int


class B(_Strict):
    z: int


class Keyed(_Strict):
    items: dict[str, A]
    other: B | None = None


def test_a_dict_key_that_shares_a_model_name_is_not_a_union():
    # Codex review of #1218: matching class names anywhere in a location
    # dropped items.A's errors as if "A" and "B" were competing union members.
    message = _errors_for(Keyed, {"items": {"A": {"x": "bad", "y": "bad"}, "B": {"x": 1, "y": "bad"}}})

    assert message.startswith("3 validation errors for Keyed")
    assert "items.A.x" in message and "items.A.y" in message and "items.B.y" in message
    assert "left out" not in message


class EitherRoot(RootModel[A | B]):
    pass


def test_a_root_union_reports_its_closest_type():
    message = _errors_for(EitherRoot, {})

    assert message.startswith("1 validation error for EitherRoot")
    assert "B.z\n  Field required" in message
    assert "A.x" not in message and "A.y" not in message


class Either(_Strict):
    v: A | int


def test_a_member_that_rejects_the_value_outright_is_not_the_closest():
    # A dict is A's kind, so A's field errors are the useful ones, although
    # int has fewer errors (one: "Input should be a valid integer").
    message = _errors_for(Either, {"v": {}})

    assert "v.A.x" in message and "v.A.y" in message
    assert "v.int" not in message


class IntKeyed(_Strict):
    items: dict[int, A | B]


def test_a_dict_key_error_is_never_taken_for_a_union_member():
    # Codex review round 2: "[key]" was read as a member tag of the value union,
    # and the invalid key's own error disappeared.
    message = _errors_for(IntKeyed, {"items": {"bad": {}}})

    assert "items.bad.[key]" in message
    assert "items.bad.B.z" in message


class Aliased(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first: A | B = Field(alias="second")
    second: A


def test_a_segment_naming_two_fields_is_not_condensed():
    # Codex review round 2: the alias of one field is the name of another, so
    # "second" is ambiguous; the independent field's errors must stay.
    with pytest.raises(ValidationError) as caught:
        Aliased.model_validate({"second": {}})
    message = describe_validation_error(caught.value, Aliased)

    assert message.startswith(f"{len(caught.value.errors())} validation errors for Aliased")
    assert "left out" not in message


class ExtraKeyed(BaseModel):
    model_config = ConfigDict(
        alias_generator=lambda name: "payload" if name == "first" else name, extra="allow", populate_by_name=False,
    )
    __pydantic_extra__: dict[str, dict[str, dict[str, int]]] = Field(init=False)
    first: A | B


def test_a_model_that_allows_extra_data_is_not_condensed():
    # Codex review round 4: "first" here is extra data, not the aliased field,
    # and its three errors were taken for union members.
    with pytest.raises(ValidationError) as caught:
        ExtraKeyed.model_validate({"payload": {"z": 1}, "first": {"A": {"x": "bad", "y": "bad"}, "B": {"z": "bad"}}})
    message = describe_validation_error(caught.value, ExtraKeyed)

    assert message.startswith("3 validation errors for ExtraKeyed")
    assert "first.A.x" in message and "first.A.y" in message and "first.B.z" in message
    assert "left out" not in message


class PathAliased(BaseModel):
    first: A | B = Field(alias="payload")
    second: A = Field(validation_alias=AliasPath("payload", "A"))


class ChoiceAliased(BaseModel):
    first: A | B = Field(alias="payload")
    second: A = Field(validation_alias=AliasChoices("fallback", AliasPath("payload", "A")))


@pytest.mark.parametrize("model", [PathAliased, ChoiceAliased])
def test_an_alias_path_that_shares_a_first_step_is_not_condensed(model):
    # Codex review round 3: second's errors are located at payload.A.*, under
    # first's alias, and were dropped as if they were union member A's.
    with pytest.raises(ValidationError) as caught:
        model.model_validate({"payload": {"A": {}, "z": "bad"}})
    message = describe_validation_error(caught.value, model)

    assert message.startswith(f"{len(caught.value.errors())} validation errors for {model.__name__}")
    assert "left out" not in message


class Cat(_Strict):
    kind: Literal["cat"]
    lives: int


class Dog(_Strict):
    kind: Literal["dog"]
    bark: str


class Pet(_Strict):
    pet: Cat | Dog = Field(discriminator="kind")


def test_a_discriminated_union_keeps_its_errors():
    message = _errors_for(Pet, {"pet": {"kind": "cat"}})

    assert "pet.cat.lives" in message
    assert "left out" not in message


def test_the_agent_validator_reports_run_55s_section_config_by_its_closest_type():
    models, registry = load_workflow_structured_outputs("AppGenerator")
    section = models["AppPageChildSection"]
    config = {
        "columns": [{"key": "volunteer_name", "label": "Volunteer"}],
        "data": [], "search_placeholder": "Search registration",
    }
    with pytest.raises(ValidationError) as caught:
        section.model_validate({"id": "roster", "primitive": "ResourceTable", "config": config})
    assert len(caught.value.errors()) > 40

    message = describe_validation_error(caught.value, section)

    assert message.startswith("1 validation error for AppPageChildSection")
    assert "config.AppResourceTableConfig.data\n  Extra inputs are not permitted" in message
    assert "AppPageHeaderConfig" not in message


def test_validate_agent_structured_output_uses_the_closest_type_message():
    registry = {"PageAgent": Page}
    result = validate_agent_structured_output(
        agent_name="PageAgent", structured_registry=registry,
        reply={"name": "Roster", "sections": [{"id": "t", "config": {"columns": ["a"], "data": []}}]},
    )

    assert result is not None and result.validation_passed is False
    assert result.error.startswith("1 validation error for Page")
    assert "sections.0.config.Table.data" in result.error
