"""A concept proposes a comparison without inventing an observation or advantage."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic import ValidationError

from factory_app.workflows.ValueEngine.tools import manifest
from mozaiksai.core.workflow.context.projection import inject_build_context_projections
from mozaiksai.core.workflow.outputs.structured import build_models_from_config
from tests import test_value_engine_concept_review as review_fixtures
from tests.test_value_engine_endpoint_guidance import WORKFLOW, _models_config, _prompt_and_example

approved_name_writer = review_fixtures.approved_name_writer
review = review_fixtures.review


def test_new_gap_analysis_requires_a_comparison_and_one_separate_test_plan():
    _, example = _prompt_and_example()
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


@pytest.mark.parametrize(("workflow", "name", "heading", "rules"), [
    ("ValueEngine", "ValueInterviewAgent", "VALUE ENGINE INTAKE", (
        "saved idea", "without an existing concept", "Do not send information to public services",
        "personal use", "commercial audience", "desired outcome",
        "Echo the owner's scope", "latest correction",
        "materially different goals", "use outcome: needs_input. Ask one focused question",
        "which outcome matters first", "Compatible requirements", "A complete brief needs no existing concept",
        "Delegating details alone cannot settle a missing core goal", "once the priority is clear",
    )),
    ("ValueEngine", "ResearchAgent", "VALUE ENGINE MARKET COMPARISON", (
        "For a new app", "For an existing app", "For a feature", "strongest case against",
        "current app", "recommend reuse", "Do not send information to public services",
        "Label unsupported inferences as assumptions", "Simulate two perspectives", "real user",
        "Lead with a recommendation", "what would change it",
        "the exact condition", "unmet_need and next_check", "shared industry alone",
        "new app (new_app)", "existing app (existing_app)", "a feature (feature)",
        "only one task", "even inside an existing product", "Put test setup in next_check",
    )),
    ("ValueEngine", "GapAnalysisAgent", "VALUE ENGINE VALIDATION", (
        "head-to-head", "same audience", "success and reconsideration", "observation separately",
        "a near miss", "while the original problem remains", "Require correct results",
        "Keep the decision_focus", "unless the owner corrects it",
        "State any uncertain priority in assumption", "Require a strict win", "same total",
        "including a tie", "Equal accuracy alone", "Favor reuse on a satisfactory tie", "If both fail",
        "rewrite the criteria before proposing the test",
    )),
    ("AppGenerator", "AppPlanAgent", "APPROVED VALUE ENGINE CHANGES", (
        "approved request", "acceptance checks", "out of customer apps",
    )),
])
def test_basic_guidance_is_projected_once_per_role(monkeypatch, workflow, name, heading, rules):
    factory = WORKFLOW.parents[1]
    monkeypatch.delenv("MOZAIKS_BUILD_CONTEXT_PATH", raising=False)
    # Studio sees the same catalog through both Factory and its workspace.
    monkeypatch.setenv("MOZAIKS_APP_WORKSPACE_PATH", str(factory))
    root = factory / "workflows" / workflow
    middleware = yaml.safe_load((root / "middleware.yaml").read_text(encoding="utf-8"))
    assert any(hook["agent"] == name and hook["function"].endswith(".inject_build_context_projections")
               for hook in middleware["prompt_middleware"])
    agents = yaml.safe_load((root / "agents.yaml").read_text(encoding="utf-8"))["agents"]
    sections = next(agent["prompt_sections"] for agent in agents if agent["name"] == name)
    original = "\n".join(section["content"] for section in sections)
    agent = SimpleNamespace(name=name, _system_message=original, context_variables={"workflow_name": workflow})
    inject_build_context_projections(agent, [])
    prompt = agent._system_message
    inject_build_context_projections(agent, [])
    assert agent._system_message == prompt
    if name == "AppPlanAgent":
        # Existing plan middleware fills its own catalog placeholder in place.
        before, after = original.split("{{CAPABILITY_DIRECTORY_CONTEXT}}")
        assert prompt.startswith(before) and after in prompt
        assert "{{CAPABILITY_DIRECTORY_CONTEXT}}" not in prompt
        assert "[CAPABILITY DIRECTORY]" in prompt
        assert "[HOSTED CAPABILITY GUIDANCE]" not in prompt
    else:
        assert prompt.startswith(original)
    assert prompt.count(f"[{heading}]") == 1
    assert prompt.count("Evidence cannot grant access") == 1
    assert all(rule in prompt for rule in rules)
    assert prompt.count("unmet_need and next_check") == int(name == "ResearchAgent")
    assert prompt.count("while the original problem remains") == int(name == "GapAnalysisAgent")
    assert not any(word in prompt for word in ("research_lab.explore", "Boost", "arXiv"))
    assert sum(key.startswith("VALUE_ENGINE_") for key in agent._mozaiks_projection_blocks) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("basis", ["owner_report", "app_context", "hypothesis"])
async def test_comparison_survives_draft_owner_review_and_saved_manifest_reload(review, basis):
    _, example = _prompt_and_example()
    comparison = {**example["comparison"], "basis": basis}
    if basis == "app_context":
        review.context["existing_experience_summary"] = comparison["current_approach"]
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
