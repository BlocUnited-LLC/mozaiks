"""Research is a structured precondition for proposal, never a customer observation."""
from unittest.mock import AsyncMock

import pytest

from factory_app.workflows.ValueEngine.tools import manifest
from factory_app.workflows.ValueEngine.tools.opportunity_review import record_opportunity_review
from mozaiksai.core.workflow.context.authority import build_context_authority_policy
from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
from tests import test_value_engine_concept_review as fixtures
from tests.test_factory_auto_tool_acceptance import factory_manager  # noqa: F401

approved_name_writer = fixtures.approved_name_writer
review = fixtures.review
COMPARISON = {
    "agent_message": "A simpler lookup could help. The benefit is untested.",
    "industry": "Customer support", "task": "Open a caller's account",
    "decision_focus": "feature", "switching_reason": "It could save more time than setup takes.",
    "peer_question": "If this app could do one more thing, what would help?",
    "peer_hypotheses": ["A representative might prefer a shortcut.", "Someone may prefer the current search."],
    "alternatives": [{"name": "Directory", "feature": "Search", "problem_served": "Find the caller",
                      "limitation": "May require typing a long name", "basis": "hypothesis"}],
    "unmet_need": "Speed without opening the wrong record.",
    "next_check": "Time correct lookups with and without the shortcut.",
}


@pytest.fixture(autouse=True)
def config(request):
    manager = request.getfixturevalue("factory_manager")
    assert not manager.reload_workflow("ValueEngine").get("error")
    return manager.get_config("ValueEngine")


@pytest.mark.parametrize("focus", ["new_app", "existing_app", "feature"])
async def test_review_is_preserved_across_draft_approval_and_reload(config, review, focus):
    policy = build_context_authority_policy(
        workflow_name="ValueEngine", definitions=config["context_variables"]["definitions"],
    )
    policy.require_can_write("opportunity_review", writer_id="deterministic_tool")
    assert not policy.can_write("opportunity_review", writer_id="caller_input")
    research = {**COMPARISON, "decision_focus": focus}
    result = record_opportunity_review(research["agent_message"], StructuredOutputOverlay(review.context, research))
    assert result == {"outcome": "ready"}
    assert review.context["concept_review_outcome"] == "blocked" and not review.emitted
    review.context["opportunity_outcome"] = "ready"
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "approved"
    saved = review.store.save_concept.await_args.kwargs["concept_record"]
    review.store.get_concept = AsyncMock(return_value=saved)
    review.context.pop("value_manifest")
    reopened = await manifest.get_value_manifest(review.context)
    summaries = [call.kwargs["summary_payload"] for call in review.persist.await_args_list]
    assert len(summaries) == 2
    for view in [saved["Blueprint"], review.emitted[0][1]["blueprint"], *summaries, reopened["manifest"]]:
        assert view["opportunity_review"] == research
        assert "observations" not in view


@pytest.mark.parametrize("change", [
    {"alternatives": []}, {"peer_hypotheses": []}, {"peer_hypotheses": [" "]}, {"decision_focus": "other"},
    {"switching_reason": ""}, {"approved": True}, {"observations": ["Unverified"]},
    {"alternatives": [{**COMPARISON["alternatives"][0], "basis": "app_context"}]},
    {"alternatives": [{**COMPARISON["alternatives"][0], "basis": "verified"}]},
])
def test_unsupported_evidence_never_becomes_an_opportunity(review, change):
    with pytest.raises(ValueError):
        record_opportunity_review(COMPARISON["agent_message"], StructuredOutputOverlay(review.context, {**COMPARISON, **change}))
    assert "opportunity_review" not in review.context


async def test_gap_cannot_manufacture_a_review_or_override_prior_evidence(review):
    review.context["structured_output"]["opportunity_review"] = COMPARISON
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "blocked"
    review.store.save_concept.assert_not_awaited()
