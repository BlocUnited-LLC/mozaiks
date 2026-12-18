"""A concept proposes a comparison without inventing an observation or advantage."""

from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic import ValidationError

from factory_app.workflows.ValueEngine.tools import manifest
from mozaiksai.core.workflow.outputs.structured import build_models_from_config
from tests import test_value_engine_concept_review as review_fixtures
from tests.test_value_engine_endpoint_guidance import WORKFLOW, _models_config, _prompt_and_example

approved_name_writer = review_fixtures.approved_name_writer
review = review_fixtures.review


def test_new_gap_analysis_requires_a_comparison_and_one_separate_test_plan():
    prompt, example = _prompt_and_example()
    models = build_models_from_config(_models_config())
    blueprint = models["ConceptBlueprint"]
    output = blueprint.model_validate(example).model_dump(mode="json")
    assert set(output["comparison"]) == {
        "current_approach", "limitation", "proposed_difference", "outcome_measure", "basis",
    }
    assert output["comparison"]["basis"] == "hypothesis"
    assert output["unique_differentiators"] == []
    assert set(output["validation_plan"]) == {
        "audience", "assumption", "experiment", "success_criteria", "reconsideration_criteria",
    }
    without = {key: value for key, value in example.items() if key != "comparison"}
    with pytest.raises(ValidationError):
        blueprint.model_validate(without)
    with pytest.raises(ValidationError):
        blueprint.model_validate({**example, "comparison": {**output["comparison"], "basis": "proven"}})
    agents = yaml.safe_load((WORKFLOW / "agents.yaml").read_text(encoding="utf-8"))["agents"]
    research = next(agent for agent in agents if agent["name"] == "ResearchAgent")
    findings = " ".join(" ".join(section["content"].split()) for section in research["prompt_sections"])
    assert "strongest case against" in findings and "current app" in findings
    assert "recommend reuse" in findings and "head-to-head" in prompt
    assert "Do not send information to public services" in findings


@pytest.mark.asyncio
@pytest.mark.parametrize("basis", ["owner_report", "app_context", "hypothesis"])
async def test_comparison_survives_draft_owner_review_and_saved_manifest_reload(review, basis):
    _, example = _prompt_and_example()
    comparison = {**example["comparison"], "basis": basis}
    review.context["structured_output"] = {**example, "comparison": comparison}
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "approved"
    record = review.store.save_concept.await_args.kwargs["concept_record"]
    assert record["Blueprint"]["comparison"] == comparison
    summaries = [call.kwargs["summary_payload"] for call in review.persist.await_args_list]
    assert [item["status"] for item in summaries] == ["draft", "approved"]
    assert review.context["value_manifest"] == summaries[-1]
    assert review.context["concept_blueprint"]["comparison"] == comparison
    payload = review.emitted[0][1]["blueprint"]
    review.store.get_concept = AsyncMock(return_value=record)
    review.context.pop("value_manifest")
    reloaded = await manifest.get_value_manifest(review.context)
    for value in [payload, *summaries, reloaded["manifest"]]:
        assert value["comparison"] == comparison
        assert value["validation_plan"] == example["validation_plan"]
        assert "observations" not in value


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    None, [], {}, {"basis": "verified"}, {"basis": ["hypothesis"]}, {"observation": "It worked"},
    {"current_approach": "  "}, {"limitation": 1}, {"proposed_difference": None},
    {"outcome_measure": "   "}, {"limitation": "CURRENT   TASK!"}, {"basis": None},
])
async def test_malformed_or_repeated_claims_never_reach_storage_or_review(review, invalid):
    comparison = {
        "current_approach": "Current task.", "limitation": "Manual lookups.",
        "proposed_difference": "Open directly.", "outcome_measure": "Seconds.", "basis": "hypothesis",
    }
    if invalid and isinstance(invalid, dict):
        invalid = {**comparison, **invalid}
    review.context["structured_output"]["comparison"] = invalid
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "blocked"
    review.store.save_concept.assert_not_awaited()
    review.persist.assert_not_awaited()
    assert not review.emitted


@pytest.mark.asyncio
async def test_legacy_comparison_omission_still_reopens_without_an_invented_baseline(review):
    assert (await manifest.save_value_manifest(review.context))["success"]
    saved = review.store.save_concept.await_args.kwargs["concept_record"]
    assert "comparison" not in saved["Blueprint"]
    review.store.get_concept = AsyncMock(return_value=saved)
    review.context.pop("value_manifest")
    result = await manifest.get_value_manifest(review.context)
    assert result["success"] and result["manifest"].get("comparison") is None
