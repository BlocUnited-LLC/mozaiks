"""Stock Factory routing through the protected Overview proposal, without dispatch."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from mozaiksai.control_plane import (
    ChangeClassifierResult,
    FirstPartyHarnessDecisionPolicy,
    RefinementTriggerRouteResolver,
    app_context,
    load_refinement_harness,
)
from mozaiksai.core.artifacts.models import ChangeIntentDoc, ImpactSetDoc, RefinementRequestPayload
from mozaiksai.core.dashboard.actions import OverviewUnavailable
from mozaiksai.core.session.model import PendingDecisionAction
from mozaiksai.hosts.overview_producer import OverviewProducer
from tests import test_studio_overview_handoff as studio

owner, review, source, case, bridge = studio.owner, studio.review, studio.source, studio.case, studio.bridge


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [None, ("ValueEngine", "conceptual_replan"), ("ValueEngine", "full_rebuild")])
async def test_factory_core_restart_needs_exact_free_grant(bridge, monkeypatch, grant):
    turn, change = bridge.admission(), bridge.source.change
    root = bridge.host.app_root
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(root.parent / "workflows"))
    summary = app_context.AppContextSummary(app_id=change.app_id)
    monkeypatch.setattr(app_context, "get_current_app_context_summary", AsyncMock(return_value=summary))
    classifier = AsyncMock()
    classifier.classify.return_value = ChangeClassifierResult(
        change_class="core", rationale="A different audience and purpose.", confidence=0.95, signals=["pivot"],
    )
    resolver = RefinementTriggerRouteResolver(
        classifier=classifier, pack_loader=lambda: load_refinement_harness(app_root=root),
    )
    original = change.refinement_request.model_dump()
    original["extra"]["files_manifest"] = ["app/config/ai.json"]
    request = resolver.request_from_payload(
        payload={"refinement_request": original}, app_id=turn.trigger.app_id,
        target_app_id=change.app_id, user_id=turn.principal.user_id,
    )
    assert request is not None and request.build_family == "app_bundle"
    route = await resolver.route(request)
    decision = FirstPartyHarnessDecisionPolicy().for_workflow_route(route)
    assert route.is_full_restart and route.impact_set.requires_rebuild
    assert (route.workflow_id, route.workflow_sequence) == ("ValueEngine", "full_rebuild")
    assert set(route.impact_set.affected_declarative_families) == set(bridge.host.check_harness())
    assert decision.decision_type == "core_restart" and decision.requires_confirmation
    choice, = decision.actions
    assert (choice.action_id, choice.action_type, choice.workflow_id) == (
        "confirm_recommended_workflow", "confirm_workflow", route.workflow_id,
    )

    # Bind the independently recorded change and the single admitted turn to the real policy result.
    change.refinement_request = RefinementRequestPayload.model_validate(request.model_dump())
    change.impact_set = ImpactSetDoc.model_validate(route.impact_set.model_dump())
    change.change_intent = ChangeIntentDoc.model_validate(route.change_intent.model_dump())
    change.router_decision.update(harness_decision=decision.model_dump(), is_full_restart=route.is_full_restart)
    payload = {**turn.pending.trigger_payload, "refinement_request": request.model_dump()}
    pending = replace(
        turn.pending, **decision.model_dump(exclude={"metadata", "actions"}),
        actions=[PendingDecisionAction(**choice.model_dump())], journey_id=route.workflow_sequence,
        metadata={**decision.metadata, **turn.pending.metadata}, trigger_payload=payload,
    )
    admitted = replace(turn, pending=pending, trigger=replace(turn.trigger, trigger_payload=payload))
    bridge.host.source.return_value = replace(bridge.source, free_routes=frozenset([grant] if grant else []))
    producer = OverviewProducer(bridge.host, AsyncMock(return_value=admitted))
    event = studio.committed_turn()
    if grant == ("ValueEngine", "full_rebuild"):
        await producer.committed(event, lambda: bridge.owner)
        assert (await bridge.handoff.read())["state"] == "pending"
    else:
        with pytest.raises(OverviewUnavailable):
            await producer.committed(event, lambda: bridge.owner)
        assert await bridge.handoff.read() == {"state": "idle"}
    assert not bridge.case.allocations


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "grant", "replaced", "switched"])
async def test_first_party_turn_records_exact_proposal_without_launch(bridge, monkeypatch, fault):
    from mozaiksai.core.artifacts.store import BuildRecordStore
    from mozaiksai.hosts.overview_admission import FactoryAdmission

    root = bridge.host.app_root
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(root.parent / "workflows"))
    summary = app_context.AppContextSummary(app_id=bridge.source.scope.binding.target_app_id)
    monkeypatch.setattr(app_context, "get_current_app_context_summary", AsyncMock(return_value=summary))
    classifier = AsyncMock()
    classifier.classify.return_value = ChangeClassifierResult(
        change_class="core", rationale="A different audience and purpose.", confidence=0.95, signals=["pivot"],
    )
    resolver = RefinementTriggerRouteResolver(
        classifier=classifier, pack_loader=lambda: load_refinement_harness(app_root=root),
    )
    selected = replace(bridge.source, change=None)
    if fault == "grant":
        selected = replace(selected, free_routes=frozenset())
    later = selected
    if fault == "replaced":
        later = replace(selected, scope=selected.scope.model_copy(update={"revision_id": "another"}))
    actor = bridge.owner
    select = AsyncMock(side_effect=[selected, later])
    store = BuildRecordStore()
    changes = studio.ag.Sessions()
    monkeypatch.setattr(store, "_coll", AsyncMock(return_value=changes))

    async def source(principal, dashboard, action, change_id):
        change = await store.get_change_request(app_id=selected.scope.binding.target_app_id, change_request_id=change_id)
        bridge.case.changes[change_id] = change
        return replace(selected, change=change)

    host = replace(bridge.host, source=source)
    producer = OverviewProducer(host, FactoryAdmission(host, select, resolver, store))

    def subject():
        return replace(actor, user_id="other") if fault == "switched" and select.await_count == 2 else actor

    if fault:
        with pytest.raises(OverviewUnavailable):
            await producer.committed(studio.committed_turn(), subject)
        assert not changes._docs and not bridge.case.sessions._docs
        if fault == "grant":
            classifier.classify.assert_not_called()
    else:
        await producer.committed(studio.committed_turn(), subject)
        view = await host.for_chat(actor, "dashboard", "advisor").read()
        assert view["state"] == "pending"
        change, = changes._docs.values()
        assert change["router_decision"]["overview_inputs"] == bridge.source.change.router_decision["overview_inputs"]
        row, = bridge.case.sessions._docs.values()
        assert row["overview_guard"]["turn"]["decision_id"] == change["_id"]
        await producer.committed(studio.committed_turn(), subject)
        assert select.await_count == 2 and len(changes._docs) == 1
        classifier.classify.assert_awaited_once()
        usage = classifier.classify.await_args.kwargs["usage_context"]
        assert (usage.app_id, usage.user_id) == ("host", actor.user_id)
        assert (usage.tenant_id, usage.workspace_id) == ("tenant", "studio")
        assert "usage_context" not in change["refinement_request"]
    assert not bridge.case.allocations
