"""Research is a structured precondition for proposal, never a customer observation."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft7Validator

from factory_app.workflows.ValueEngine.tools import manifest, opportunity_review
from factory_app.workflows.ValueEngine.tools.opportunity_review import record_opportunity_review
from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
from mozaiksai.core.workflow.context.authority import (
    PERSISTED_REPLAY_WRITER,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
from mozaiksai.core.workflow.declarative.contracts import ToolOutcomeSpec
from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome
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
    result = await record_opportunity_review(research["agent_message"], StructuredOutputOverlay(review.context, research))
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
    {"alternatives": [{**COMPARISON["alternatives"][0], "basis": "verified"}]},
])
async def test_unsupported_evidence_never_becomes_an_opportunity(review, change):
    with pytest.raises(ValueError):
        await record_opportunity_review(COMPARISON["agent_message"], StructuredOutputOverlay(review.context, {**COMPARISON, **change}))
    assert "opportunity_review" not in review.context


@pytest.mark.parametrize("key", ["opportunity_review", "market_evidence"])
async def test_gap_cannot_manufacture_a_review_or_override_prior_evidence(review, key):
    review.context["structured_output"][key] = COMPARISON
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "blocked"
    review.store.save_concept.assert_not_awaited()


INVITE = {"review_id": "a" * 64}
REPORT = {"report_id": "b" * 64, "summary": "Account lookup may be available through a directory.",
          "market_decision": {"decision": "try_existing", "baseline": "Directory"}}
CHOICE = {"action": "use_evidence", **INVITE, "report_id": REPORT["report_id"]}


@pytest.fixture
def market(monkeypatch):
    hooks = PlatformHookRegistry()
    provider = AsyncMock(side_effect=[INVITE, REPORT])
    hooks.register_bundle({"workflow_evidence": provider}, source="test")
    monkeypatch.setattr(PlatformHookRegistry, "_instance", hooks)
    inline = AsyncMock(return_value=CHOICE)
    monkeypatch.setattr(opportunity_review, "use_ui_tool", inline)
    return SimpleNamespace(hooks=hooks, provider=provider, inline=inline)


@pytest.mark.parametrize("select_report", [False, True])
@pytest.mark.parametrize("missing", [{}, {
    "app_context_summary": {"available": False, "warnings": ["Lookup failed"]},
    "app_intelligence_catalog": {"present": False, "reason": "missing"},
}])
async def test_unfounded_app_claims_recover_in_one_interview_and_stay_tentative(config, market, review, select_report, missing):
    alternative = COMPARISON["alternatives"][0]
    raw = {**COMPARISON, "alternatives": [
        {**alternative, "basis": "app_context"},
        {**alternative, "name": "Call log", "basis": "owner_report"},
        {**alternative, "name": "Contact list", "basis": "app_context"},
    ]}
    review.context.update(existing_experience_summary="  ", saved_idea="Find callers", **missing)
    if not select_report:
        market.inline.return_value = {"action": "continue", **INVITE}
    result = await record_opportunity_review(raw["agent_message"], StructuredOutputOverlay(review.context, raw))
    assert result == {"outcome": "ready"}
    corrected = review.context["opportunity_review"]
    assert [a["basis"] for a in corrected["alternatives"]] == ["hypothesis", "owner_report", "hypothesis"]
    assert raw["alternatives"][0]["basis"] == "app_context"
    market.inline.assert_awaited_once()
    payload = market.inline.await_args.args[1]
    entry = next(tool for tool in config["tools"] if tool["agent"] == "ResearchAgent")
    Draft7Validator(entry["ui_contract"]["payload_schema"]).validate(payload)
    assert payload["unverified_app_context"] is True and payload["opportunity_review"] == corrected
    assert [call.kwargs["phase"] for call in market.provider.await_args_list] == (
        ["prepare", "resolve"] if select_report else ["prepare"]
    )
    assert all(call.kwargs["opportunity_review"] == corrected for call in market.provider.await_args_list)
    assert review.context["market_evidence"] == (REPORT if select_report else None)
    review.store.save_concept.assert_not_awaited()

    comparison = {
        "current_approach": "Open a directory", "limitation": "Long names require typing",
        "proposed_difference": "Lookup by number", "outcome_measure": "Seconds to open", "basis": "app_context",
    }
    review.context["structured_output"]["comparison"] = comparison
    review.context["opportunity_outcome"] = "ready"
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "approved"
    assert comparison["basis"] == "app_context"
    saved = review.store.save_concept.await_args.kwargs["concept_record"]["Blueprint"]
    for view in (saved, review.emitted[0][1]["blueprint"], review.context["value_manifest"]):
        assert view["opportunity_review"] == corrected
        assert view["comparison"]["basis"] == "hypothesis"


@pytest.mark.parametrize(("key", "value"), [
    ("app_intelligence_catalog", {"features": ["Directory"]}), ("app_context_summary", {"version": "one"}),
    ("existing_experience_summary", "Search the directory"), ("app_intelligence_summary", "Directory indexed"),
])
async def test_supplied_context_preserves_app_attribution(market, review, key, value):
    review.context.update(app_context_summary={"available": False}, app_intelligence_catalog={"present": False})
    review.context[key] = value
    raw = {**COMPARISON, "alternatives": [{**COMPARISON["alternatives"][0], "basis": "app_context"}]}
    await record_opportunity_review(raw["agent_message"], StructuredOutputOverlay(review.context, raw))
    assert review.context["opportunity_review"] == raw
    assert "unverified_app_context" not in market.inline.await_args.args[1]


async def test_unverified_app_claim_cannot_recover_a_different_turn(market, review):
    raw = {**COMPARISON, "alternatives": [{**COMPARISON["alternatives"][0], "basis": "app_context"}]}
    with pytest.raises(ValueError, match="current research turn"):
        await record_opportunity_review("Stale", StructuredOutputOverlay(review.context, raw))
    market.provider.assert_not_awaited()
    assert "opportunity_review" not in review.context


async def test_selected_report_survives_replay_and_approval_without_researching_again(config, market, review):
    policy = build_context_authority_policy(
        workflow_name="ValueEngine", definitions=config["context_variables"]["definitions"],
    )
    policy.require_can_write("market_evidence", writer_id="deterministic_tool")
    for writer in ("caller_input", "agent_text", "transition_router"):
        assert not policy.can_write("market_evidence", writer_id=writer)
    entry = next(tool for tool in config["tools"] if tool["agent"] == "ResearchAgent")
    assert entry["ui"]["component"] == "MarketDiscovery" and entry["ui"]["mode"] == "inline"
    tool = wrap_tool_outcome(record_opportunity_review, ToolOutcomeSpec.model_validate(entry["outcome"]))
    review.context.update(opportunity_attempts=0, opportunity_outcome="blocked")
    assert await tool(COMPARISON["agent_message"], StructuredOutputOverlay(review.context, COMPARISON)) == {"outcome": "ready"}
    assert review.context["market_evidence"] == REPORT and review.context["concept_review_outcome"] == "blocked"
    review.store.save_concept.assert_not_awaited()
    assert market.inline.await_args.args[1] == {"chat_id": "chat-review", **INVITE, "opportunity_review": COMPARISON}
    persisted = policy.filter_for_persistence({key: review.context[key] for key in (
        "market_evidence", "opportunity_review", "opportunity_attempts", "opportunity_outcome",
    )})
    restored = policy.filter_for_replay(persisted, writer_id=PERSISTED_REPLAY_WRITER)
    assert restored["market_evidence"] == REPORT
    replay = fixtures.Context(restored)
    rejected = await tool(COMPARISON["agent_message"], StructuredOutputOverlay(replay, COMPARISON))
    assert rejected["outcome_error"] == "attempts_exhausted"
    assert replay["market_evidence"] == REPORT
    review.context.update(restored)
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "approved"
    saved = review.store.save_concept.await_args.kwargs["concept_record"]
    review.store.get_concept = AsyncMock(return_value=saved)
    review.context.pop("value_manifest")
    reopened = await manifest.get_value_manifest(review.context)
    summaries = [call.kwargs["summary_payload"] for call in review.persist.await_args_list]
    for view in [saved["Blueprint"], review.emitted[0][1]["blueprint"], *summaries, reopened["manifest"]]:
        assert view["market_evidence"] == REPORT
    market.inline.assert_awaited_once()
    assert market.provider.await_count == 2


@pytest.mark.parametrize(("invitation", "reply", "resolution", "shown", "calls"), [
    (None, CHOICE, REPORT, False, 1),
    (RuntimeError("service unavailable"), CHOICE, REPORT, False, 1),
    ({"review_id": "bad"}, CHOICE, REPORT, False, 1),
    ({**INVITE, "tenant_id": "partial"}, CHOICE, REPORT, False, 1),
    (INVITE, {"action": "continue", **INVITE}, REPORT, True, 1),
    (INVITE, {**CHOICE, "review_id": "9" * 64}, REPORT, True, 1),
    (INVITE, {**CHOICE, "report_id": "invalid"}, REPORT, True, 1),
    (INVITE, {**CHOICE, "summary": "Forged"}, REPORT, True, 1),
    (INVITE, {**CHOICE, "market_decision": REPORT["market_decision"]}, REPORT, True, 1),
    (INVITE, {**CHOICE, "workspace_id": "other"}, REPORT, True, 1),
    (INVITE, {**CHOICE, "approved": True}, REPORT, True, 1),
    (INVITE, CHOICE, PermissionError("grant expired"), True, 2),
    (INVITE, CHOICE, None, True, 2),
    (INVITE, CHOICE, {**REPORT, "report_id": "e" * 64}, True, 2),
    (INVITE, CHOICE, {**REPORT, "summary": " "}, True, 2),
    (INVITE, CHOICE, {**REPORT, "market_decision": {"decision": "approve", "baseline": "A"}}, True, 2),
    (INVITE, CHOICE, {**REPORT, "market_decision": {**REPORT["market_decision"], "assessment": "supports"}}, True, 2),
    (INVITE, CHOICE, {**REPORT, "market_decision": {**REPORT["market_decision"], "baseline": "https://example.org"}}, True, 2),
    (INVITE, CHOICE, {**REPORT, "summary": "x" * 6001}, True, 2),
    (INVITE, CHOICE, {**REPORT, "approved": True}, True, 2),
])
async def test_unsupported_report_leaves_private_comparison_intact(market, review, invitation, reply, resolution, shown, calls):
    market.provider.side_effect = [invitation, resolution]
    market.inline.return_value = reply
    result = await record_opportunity_review(COMPARISON["agent_message"], StructuredOutputOverlay(review.context, COMPARISON))
    assert market.provider.await_count == calls and market.inline.await_count == int(shown)
    assert result == {"outcome": "ready"} and review.context["opportunity_review"] == COMPARISON
    assert not review.context.get("market_evidence") and not review.emitted
    assert review.context["concept_review_outcome"] == "blocked"
    review.store.save_concept.assert_not_awaited()


async def test_multiple_hosts_cannot_receive_private_comparisons(market, review):
    other = AsyncMock()
    market.hooks.register_bundle(SimpleNamespace(workflow_evidence=other), source="other")
    assert market.hooks.summary()["workflow_evidence_hooks"] == 2
    result = await record_opportunity_review(COMPARISON["agent_message"], StructuredOutputOverlay(review.context, COMPARISON))
    assert result["outcome"] == "ready"
    market.provider.assert_not_awaited()
    other.assert_not_awaited()
    market.inline.assert_not_awaited()
