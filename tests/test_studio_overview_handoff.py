"""Studio adapter with the protected router, scripted transport and disposable identities."""

import time
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, WebSocket
from httpx import ASGITransport, AsyncClient

from mozaiksai.core.auth.websocket_auth import WebSocketUser
from mozaiksai.core.dashboard.actions import OverviewIntent, OverviewSelection, OverviewUnavailable
from mozaiksai.core.data.models import WorkflowStatus
from mozaiksai.core.events.runtime_events import (
    RUNTIME_AGENT_OUTPUT_VALIDATED,
    build_runtime_agent_output_validated_event,
)
from mozaiksai.core.events.unified_event_dispatcher import UnifiedEventDispatcher
from mozaiksai.core.session.model import (
    RoutingDecision,
    SequenceStatus,
    SessionLifecycle,
    TriggerInput,
)
from mozaiksai.core.session.overview import OverviewTurn
from mozaiksai.core.transport.handlers.input_handlers import handle_user_input_submit
from mozaiksai.hosts.overview_producer import AdmittedProposal, OverviewProducer, register_overview
from mozaiksai.hosts.studio_overview import OverviewHost, create_overview_router
from tests import test_overview_launch as ag

owner, review, source, case = ag.owner, ag.review, ag.source, ag.case
pytestmark = pytest.mark.asyncio
PATH = "/api/studio/apps/dashboard/advisor/advisor/review"


@pytest.fixture
async def bridge(case, review, owner, monkeypatch):
    # Reuse the reviewed session fixture's route, not its already-stamped proposal.
    router = case.router
    state = await router._store.load(**case.args, target_app_id=case.review.scope.binding.target_app_id)
    pending = state.pending_harness_decision
    case.sessions._docs.clear()
    source = review[1].return_value
    # Use the mounted Factory declaration and the only expressly free route.
    source = ag.replace(
        source,
        manifest=ag.dashboard.load_dashboard_manifest(ag.dashboard.Path(__file__).resolve().parents[1] / "factory_app/app"),
        free_routes=frozenset({("ValueEngine", "full_rebuild")}),
        available_action_ids=frozenset({ag.dashboard.RUN}),
    )
    review[1].return_value = source
    pending.recommended_workflow_id, pending.journey_id = "ValueEngine", "full_rebuild"
    pending.actions[0].workflow_id = "ValueEngine"
    source.change.impact_set.workflow_sequence = pending.journey_id
    route = source.change.router_decision
    route.update(workflow_id="ValueEngine", workflow_sequence="full_rebuild")
    route["harness_decision"]["recommended_workflow_id"] = "ValueEngine"
    route["harness_decision"]["actions"][0]["workflow_id"] = "ValueEngine"
    from mozaiksai.hosts.overview_artifacts import applicable_families, rebuild_evidence
    from mozaiksai.hosts.studio import _baseline_state
    from tests.test_overview_stock_exports import stock

    scope = source.scope
    binding = scope.binding
    bundle, records = await stock(
        monkeypatch, app=binding.target_app_id, build=binding.build_id, registry=binding.build_registry_id,
        user=scope.owner_user_id, sequence="full_rebuild",
    )
    assert bundle.source_chat_id == scope.source_chat_id
    scope = scope.model_copy(update={"artifact_version_id": bundle.id})
    source = ag.replace(source, scope=scope)
    review[1].return_value = source
    source.change.build_record_id = source.change.refinement_request.build_record_id = bundle.id
    source.change.refinement_request.extra["canonical_inputs_version"] = bundle.canonical_inputs_version.copy()
    pending.trigger_payload["refinement_request"] = source.change.refinement_request.model_dump(mode="json")

    async def load(*, app_id, build_record_id):
        assert app_id == scope.binding.target_app_id
        return records.get(build_record_id)

    case.artifacts.get_build_record.side_effect = load
    source.baseline_state.clear()
    source.baseline_state.update(_baseline_state(bundle))
    route["baseline_state"] = source.baseline_state.copy()
    case.registry.return_value = dict(
        app_id=scope.binding.target_app_id, chat_app_id=scope.host_app_id,
        owner_user_id=scope.owner_user_id, build_registry_id=scope.binding.build_registry_id,
    )
    case.chats["advisor"] = dict(
        _id="advisor", app_id="host", user_id=owner.user_id, workflow_name="StudioAdvisor",
        project_registry_id="registry", status=int(WorkflowStatus.IN_PROGRESS),
    )
    case.chats["original-chat"] = dict(
        _id="original-chat", app_id="host", user_id=owner.user_id, run_build_binding=scope.binding.model_dump(),
    )
    completed = {}

    async def registry(principal, dashboard):
        if dashboard != scope.dashboard_app_id or principal.user_id != scope.owner_user_id:
            raise OverviewUnavailable
        return await case.registry(scope)

    async def may_resume(principal, original, action, workflow, journey):
        current = await review[1](principal, original.dashboard_app_id, action)
        return (original.owner_user_id == principal.user_id and action in current.available_action_ids
                and (workflow, journey) in current.free_routes)

    async def finished(proof):
        return completed.get(proof.attempt_id) == proof.chat_id

    async def finish(proof):
        original, decision, chat = proof.scope, proof.attempt_id, proof.chat_id
        assert original.advisor_chat_id == "advisor" and original.source_chat_id == "original-chat"
        assert chat == case.allocations[0]
        return completed.setdefault(decision, chat) == chat

    host = OverviewHost(
        Path(__file__).resolve().parents[1] / "factory_app/app", load,
        "host", router, registry, review[1], may_resume, finished, finish,
        registrations=frozenset({(scope.dashboard_app_id, "registry", scope.binding.target_app_id)}),
    )
    route["overview_inputs"] = await rebuild_evidence(scope, load)
    source.change.impact_set.affected_declarative_families = applicable_families(
        host.check_harness(), route["overview_inputs"],
    )
    handoff = host.for_chat(owner, scope.dashboard_app_id, "advisor")

    def admission():
        return AdmittedProposal(
            owner, scope.dashboard_app_id, "advisor", "channel", "facts", source.change.raw_user_request,
            trigger=TriggerInput(**case.args, trigger_source="refinement", trigger_payload=pending.trigger_payload),
            decision=RoutingDecision(
                workflow_id="ValueEngine", requested_workflow_id="ValueEngine", journey_id="full_rebuild",
                context_seed={"build_mode": "revision", "change_request_id": "change", "revision_id": "revision"},
                is_full_restart=True, lifecycle_state=SessionLifecycle.STALE,
            ),
            pending=pending,
        )

    async def stage(action=ag.dashboard.RUN):
        turn = admission()
        return await bridge.handoff.propose(OverviewIntent(action_id=action), trigger=turn.trigger,
                                     decision=turn.decision, pending=turn.pending,
                                     overview_turn=committed_turn(), subject=lambda: owner)

    app = FastAPI()
    app.state.overview_handoffs = host
    app.include_router(create_overview_router(lambda: owner))
    bridge = SimpleNamespace(records=records, admission=admission, stage=stage, handoff=handoff,
                             completed=completed, case=case, source=source, app=app, host=host, owner=owner)
    bind_allocation(bridge, monkeypatch)
    return bridge


def bind_allocation(bridge, monkeypatch):
    """Script allocation only after checking the exact selected stock export."""
    scope = bridge.source.scope
    binding = scope.binding
    async def fields(**kwargs):
        assert kwargs["build_registry_id"] == binding.build_registry_id
        assert kwargs["workflow_name"] == "ValueEngine"
        if kwargs.get("phase") == "route":
            return {"target_app_id": binding.target_app_id}
        assert kwargs["source_chat_id"] == scope.source_chat_id
        baseline = kwargs["expected_baseline"]
        assert (baseline.build_id, baseline.artifact_version_id) == (binding.build_id, scope.artifact_version_id)
        bridge.case.allocations.append(kwargs["chat_id"])
        active = dict(active_chat_id=kwargs["chat_id"], active_workflow_id=kwargs["workflow_name"])
        next_build = binding.model_copy(update={"phase": "refinement", "build_id": "next"})
        bridge.case.registry.return_value.update(
            **active, current_build_run=dict(**active, build_id=next_build.build_id, phase=next_build.phase),
        )
        return {"run_build_binding": next_build.model_dump()}

    monkeypatch.setattr(ag.launcher.get_platform_hooks(), "call_chat_session_fields", fields)

async def test_http_explicit_review_and_recovery(bridge):
    async with AsyncClient(transport=ASGITransport(app=bridge.app), base_url="http://test") as client:
        await bridge.stage(None)
        assert (await client.get(PATH)).json() == {"state": "idle"}
        assert not bridge.case.sessions._docs
        await bridge.stage()
        view = (await client.get(PATH)).json()
        assert view["state"] == "pending"
        assert view == (await client.get(PATH)).json()
        assert "trigger_payload" not in view
        choice = {k: view[k] for k in ("action_id", "version")}
        for extra in ({"workflow": "AppGenerator"}, {"accepted": True}, {"url": "/chat"}):
            assert (await client.post(PATH + "/confirm", json={**choice, **extra})).status_code == 422
        assert (await client.post(PATH + "/confirm", json={**choice, "version": "0"*64})).status_code == 409
        assert (await client.get(PATH.replace("dashboard", "other"))).status_code == 409
        assert (await client.get(PATH.replace("/advisor/review", "/other/review"))).status_code == 409
        assert not bridge.case.allocations
        launched = (await client.post(PATH + "/confirm", json=choice)).json()
        assert launched == {"state": "launched", "chat_id": bridge.case.allocations[0], "workflow_id": "ValueEngine"}
        assert (await client.post(PATH + "/confirm", json=choice)).status_code == 409
        assert (await client.post(PATH + "/cancel", json=choice)).status_code == 409
        assert (await client.post(PATH + "/reconcile", json=choice)).json() == launched
        assert len(bridge.case.allocations) == len(bridge.completed) == 1


async def test_cancel_never_launches(bridge):
    await bridge.stage()
    view = await bridge.handoff.read()
    selection = OverviewSelection(action_id=view["action_id"], version=view["version"])
    assert await bridge.handoff.answer(selection, accepted=False) == {"state": "idle"}
    assert await bridge.handoff.read() == {"state": "idle"}
    with pytest.raises(OverviewUnavailable):
        await bridge.handoff.answer(selection, accepted=True)
    assert not bridge.case.allocations and not bridge.completed


@pytest.mark.parametrize("drift", ["revision", "grant", "advisor", "source", "other_owner", "workspace", "manifest"])
async def test_changed_authority_rejects_confirmation(bridge, drift):
    await bridge.stage()
    view = await bridge.handoff.read()
    choice = OverviewSelection(action_id=view["action_id"], version=view["version"])
    actor = deepcopy(bridge.owner)
    if drift == "revision":
        bridge.source.baseline_state["updated_at"] = "different"
    elif drift == "grant":
        bridge.host.source.return_value = ag.replace(bridge.source, free_routes=frozenset())
    elif drift == "advisor":
        bridge.case.chats["advisor"]["project_registry_id"] = "other"
    elif drift == "source":
        bridge.case.chats["original-chat"].pop("run_build_binding")
    elif drift == "other_owner":
        actor.user_id = "eve"
    elif drift == "workspace":
        actor.workspace_id = "other"
    else:
        next(p for p in bridge.source.manifest.app.portals if p.id == 'overview').actions.clear()
    with pytest.raises(OverviewUnavailable):
        await bridge.host.for_chat(actor, "dashboard", "advisor").answer(choice, accepted=True)
    assert not bridge.case.allocations and not bridge.completed


async def test_no_host_is_unavailable_even_for_owner(bridge):
    del bridge.app.state.overview_handoffs
    async with AsyncClient(transport=ASGITransport(app=bridge.app), base_url="http://test") as client:
        assert (await client.get(PATH)).status_code == 404
        assert (await client.post(PATH + "/confirm", json={})).status_code == 404
    assert not bridge.case.allocations


async def test_cancel_does_not_block_another_valid_thread(bridge):
    other = bridge.host.for_chat(bridge.owner, "dashboard", "other")
    bridge.case.chats["other"] = dict(bridge.case.chats["advisor"], _id="other")
    await bridge.stage()
    view = await bridge.handoff.read()
    answer = OverviewSelection(action_id=view["action_id"], version=view["version"])
    with pytest.raises(OverviewUnavailable):
        await other.answer(answer, accepted=False)
    await bridge.handoff.answer(answer, accepted=False)
    assert await other.read() == {"state": "idle"}
    with pytest.raises(OverviewUnavailable):
        await other.reconcile(answer)
    assert not bridge.case.allocations


async def test_resume_requires_new_authorization_and_verified_completion(bridge):
    await bridge.stage()
    view = await bridge.handoff.read()
    answer = OverviewSelection(action_id=view["action_id"], version=view["version"])
    effects = []

    async def lose_response(proof):
        if not await bridge.host.finished(proof):
            effects.append((proof.attempt_id, proof.chat_id))
            await bridge.host.finish_once(proof)
            raise TimeoutError
        return True

    async def no_confirmation(*args):
        return False

    origin = bridge.handoff
    disconnected = ag.replace(origin, host=ag.replace(bridge.host, finish_once=lose_response))
    with pytest.raises(TimeoutError):
        await disconnected.answer(answer, accepted=True)
    unknown = ag.replace(origin, host=ag.replace(bridge.host, finished=no_confirmation))
    assert (await unknown.read())["state"] == "uncertain"
    with pytest.raises(OverviewUnavailable):
        await unknown.reconcile(answer)
    assert (await disconnected.read())["state"] == "uncertain"
    assert (await disconnected.reconcile(answer))["chat_id"] == bridge.case.allocations[0]
    assert (await disconnected.read())["state"] == "check"
    bridge.host.source.return_value = ag.replace(bridge.source, free_routes=frozenset())
    with pytest.raises(OverviewUnavailable):
        await origin.read()
    with pytest.raises(OverviewUnavailable):
        await origin.reconcile(answer)
    assert len(effects) == len(bridge.case.allocations) == 1


@pytest.mark.parametrize("workflow", [None, "ThemeCapture"])
async def test_completed_launch_does_not_offer_previous_chat_after_advance(bridge, workflow):
    await bridge.stage()
    view = await bridge.handoff.read()
    choice = OverviewSelection(action_id=view["action_id"], version=view["version"])
    launched = await bridge.handoff.answer(choice, accepted=True)
    assert (await bridge.handoff.read())["state"] == "check"
    row, = bridge.case.sessions._docs.values()
    assert row["current_chat_id"] == launched["chat_id"] and row["journey_position"] == 0
    row.update(journey_position=1, current_workflow_id=workflow, current_chat_id="next-chat" if workflow else None)
    before = deepcopy(row)
    assert await bridge.handoff.read() == {"state": "idle"}
    with pytest.raises(OverviewUnavailable):
        await bridge.handoff.reconcile(choice)
    assert row == before and len(bridge.completed) == len(bridge.case.allocations) == 1
    row["journey_instance_id"] = "unrelated"
    with pytest.raises(OverviewUnavailable):
        await bridge.handoff.read()


async def test_only_a_verified_terminal_advisor_without_outstanding_work_can_be_left(bridge):
    async with AsyncClient(transport=ASGITransport(app=bridge.app), base_url="http://test") as client:
        advisor = bridge.case.chats["advisor"]
        advisor["status"] = int(WorkflowStatus.FAILED)
        closed = await client.get(PATH)
        assert closed.status_code == 200 and closed.json() == {"state": "closed"}
        advisor["user_id"] = "outsider"
        assert (await client.get(PATH)).status_code == 409
        advisor.update(user_id=bridge.owner.user_id, status=int(WorkflowStatus.IN_PROGRESS))
        await bridge.stage()
        view = (await client.get(PATH)).json()
        choice = {"action_id": view["action_id"], "version": view["version"]}
        advisor["status"] = int(WorkflowStatus.COMPLETED)
        assert (await client.get(PATH)).status_code == 409
        for op in ("confirm", "cancel", "reconcile"):
            assert (await client.post(PATH + "/" + op, json=choice)).status_code == 409
        assert not bridge.case.allocations


async def test_registration_is_exact_and_never_grants_access(bridge):
    rows = [
        {"app_id": "dashboard", "chat_app_id": "host", "build_registry_id": "registry"},
        {"app_id": "other", "chat_app_id": "host", "build_registry_id": "registry"},
        {"app_id": "dashboard", "chat_app_id": "other", "build_registry_id": "registry"},
        {"app_id": "dashboard", "chat_app_id": "host", "build_registry_id": "replacement"},
    ]
    disabled = ag.replace(bridge.host, registrations=frozenset())
    disabled.advertise(bridge.owner, rows)
    assert all("overview_reviews" not in row for row in rows)
    with pytest.raises(OverviewUnavailable):
        await disabled.for_chat(bridge.owner, "dashboard", "advisor").read()
    bridge.host.advertise(bridge.owner, rows)
    assert [row.get("overview_reviews") for row in rows] == [True, None, None, None]
    outsider = deepcopy(bridge.owner)
    outsider.user_id = "not-owner"
    with pytest.raises(OverviewUnavailable):
        await bridge.host.for_chat(outsider, "dashboard", "advisor").read()


@pytest.mark.parametrize("drift", ["grant", "baseline", "manifest"])
async def test_exact_owner_declines_obsolete_proposal_without_new_eligibility(bridge, drift):
    await bridge.stage()
    view = await bridge.handoff.read()
    selected = OverviewSelection(action_id=view["action_id"], version=view["version"])
    if drift == "grant":
        bridge.host.source.return_value = ag.replace(bridge.source, free_routes=frozenset())
    elif drift == "baseline":
        bridge.source.baseline_state["updated_at"] = "later"
    else:
        next(p for p in bridge.source.manifest.app.portals if p.id == "overview").actions.clear()
    assert await bridge.handoff.read() == {"state": "dismiss_only", **selected.model_dump()}
    with pytest.raises(OverviewUnavailable):
        await bridge.handoff.answer(selected, accepted=True)
    with pytest.raises(OverviewUnavailable):
        await bridge.handoff.answer(selected.model_copy(update={"version": "0"*64}), accepted=False)
    assert await bridge.handoff.answer(selected, accepted=False) == {"state": "idle"}
    assert not bridge.case.allocations and not bridge.completed


def packet(user_id, action=ag.dashboard.RUN):
    return build_runtime_agent_output_validated_event(
        agent="AdvisorAgent", model_name="AdvisorReply", validation_passed=True,
        source="ag2_network_orchestration", auto_tool_call=False,
        context={"workflow_name": "StudioAdvisor", "app_id": "host", "user_id": user_id, "chat_id": "advisor"},
        turn_idempotency_key="advisor:channel:AdvisorAgent:packet",
        structured_data={"agent_message": "The design is ready for your review.", "action_id": action},
    )


def committed_turn():
    return OverviewTurn(
        "host", "alice", "advisor", "registry", "channel", "sent", "facts", "reply",
        "Private detail", "Review this rebuild.",
    )


@pytest.mark.parametrize("fault", [
    "other_user", "wrong_advisor", "other_registry", "rebound_target", "wrong_question", "wrong_cause",
    "no_grant", "no_permission", "changed_source", "tenant", "workspace", "uncommitted", "unavailable",
])
async def test_wrong_replayed_user_or_policy_never_writes(bridge, fault):
    turn, proposal = committed_turn(), bridge.admission()
    if fault == "other_user":
        turn = ag.replace(turn, user_id="other")
    elif fault == "wrong_advisor":
        turn = ag.replace(turn, chat_id="other")
    elif fault == "other_registry":
        turn = ag.replace(turn, registry_id="replacement")
    elif fault == "rebound_target":
        bridge.case.registry.return_value["app_id"] = "another"
    elif fault == "wrong_question":
        turn = ag.replace(turn, question="another question")
    elif fault == "wrong_cause":
        proposal = ag.replace(proposal, causation=turn.human)
    elif fault == "no_grant":
        bridge.host.source.return_value = ag.replace(bridge.source, free_routes=frozenset())
    elif fault == "no_permission":
        bridge.host.source.return_value = ag.replace(bridge.source, available_action_ids=frozenset())
    elif fault == "changed_source":
        bridge.case.chats["original-chat"]["run_build_binding"]["build_id"] = "later"
    elif fault in ("tenant", "workspace"):
        setattr(bridge.owner, fault + "_id", "another")
    elif fault == "uncommitted":
        turn = packet("alice")
    else:
        proposal = None
    claim = AsyncMock(return_value=proposal)
    producer = OverviewProducer(bridge.host, claim)
    if proposal is None:
        await producer.committed(turn, lambda: bridge.owner)
    else:
        with pytest.raises(OverviewUnavailable):
            await producer.committed(turn, lambda: bridge.owner)
    assert not bridge.case.sessions._docs and not bridge.case.allocations


@pytest.mark.parametrize("fault", ["guard", "receipt", "mismatch"])
async def test_pending_requires_atomic_turn_and_receipt(bridge, fault):
    await bridge.stage()
    row, = bridge.case.sessions._docs.values()
    if fault == "guard":
        del row["overview_guard"]["turn"]
    elif fault == "receipt":
        del row["overview_turns"]
    else:
        row["overview_guard"]["turn"]["human"] = "replacement"
    with pytest.raises(OverviewUnavailable):
        await bridge.handoff.read()
    assert not bridge.case.allocations


@pytest.mark.parametrize("fault", [
    None, "lost_ack", "revoked", "unauthenticated", "expired", "other_socket", "disconnected", "changed_user", "switched",
])
async def test_registered_producer_waits_for_first_protected_write(bridge, monkeypatch, fault):
    # Real ASGI scope, submit handler, workflow lease, committed WAL validator,
    # host and session writer. Identity, live run and harness are controlled.
    from mozaiksai.core.transport.session_registry import session_registry
    from tests import test_workflow_bridge as wf

    app = FastAPI()
    app.include_router(create_overview_router(lambda: bridge.owner))
    pm = wf._FakePersistenceManager()
    pm._coll = bridge.case.router._persistence._coll
    transport = wf._DummyTransport(pm)
    transport._get_conn_meta = transport.connections.get
    transport._apply_user_text_context_updates = AsyncMock(return_value={})
    live = wf._FakeLiveRun(result=wf._advisor_reply())
    transport.register_live_ag2_workflow_run("advisor", live)
    app.state.simple_transport = transport
    bridge.owner.raw_claims["exp"] = int(time.time()) + (600 if fault != "expired" else -1)
    identity = WebSocketUser(**asdict(bridge.owner))
    if fault == "unauthenticated":
        identity.auth_provenance = "anonymous"
    if fault == "changed_user":
        identity.user_id = "other"

    async def admit(principal, dashboard, turn, subject):
        assert principal == bridge.owner and dashboard == "dashboard" and turn == committed_turn()
        assert turn.key == "advisor:channel:AdvisorAgent:facts"
        if fault == "revoked":
            bridge.case.chats["advisor"]["user_id"] = "another"
        if fault == "other_socket":
            old = transport.connections["advisor"]
            new = WebSocket({**old["websocket"].scope, "studio.overview_origin": object()},
                            AsyncMock(return_value={"type": "websocket.connect"}), AsyncMock())
            await new.accept()
            transport.connections["advisor"] = dict(old, websocket=new, ws_id=id(new))
        if fault == "switched":
            session_registry.enter_general_mode(transport.connections["advisor"]["ws_id"])
        if fault == "disconnected":
            transport.connections["advisor"]["active"] = False
        return bridge.admission()

    if fault == "lost_ack":
        original = bridge.case.sessions.insert_one

        async def lose_ack(document):
            await original(document)
            raise ConnectionError("after write")

        monkeypatch.setattr(bridge.case.sessions, "insert_one", lose_ack)

    claim = AsyncMock(side_effect=admit)
    producer = OverviewProducer(bridge.host, claim)
    register_overview(app, producer)
    with pytest.raises(OverviewUnavailable):
        register_overview(app, producer)

    @app.websocket("/ws/StudioAdvisor/host/{chat_id}/alice")
    async def submit(ws: WebSocket, chat_id: str):
        await ws.accept()
        ws.state.user = identity
        transport.connections[chat_id] = dict(
            app_id="host", user_id="alice", workflow_name="StudioAdvisor", active=True, websocket=ws,
            ws_id=id(ws), token_exp=bridge.owner.raw_claims["exp"],
        )
        session_registry.add_workflow(ws_id=id(ws), chat_id=chat_id, workflow_name="StudioAdvisor",
                                      app_id="host", user_id="alice", auto_activate=True)
        try:
            await handle_user_input_submit(transport, {
                "text": "Private detail",
                "context": {"turn": "forged", "workspace_id": "wrong", "dashboard": "other"},
            }, chat_id, ws)
            await transport._background_tasks[chat_id]
        finally:
            session_registry.remove_session(id(ws))
        await ws.close()

    async with app.router.lifespan_context(app):
        handler = transport.on_committed_overview_turn
        dispatcher = UnifiedEventDispatcher()
        observer = AsyncMock()
        dispatcher.register_runtime_handler(RUNTIME_AGENT_OUTPUT_VALIDATED, observer)
        for event in (packet("alice"), packet("alice", None), {**packet("alice"), "source": "assistant_text"},
                      {**packet("alice"), "structured_data": {"agent_message": "Go", "action_id": ag.dashboard.RUN,
                                                               "url": "/chat"}}):
            await dispatcher.emit(RUNTIME_AGENT_OUTPUT_VALIDATED, event)
            with pytest.raises(OverviewUnavailable):
                await handler(event)
        assert observer.await_count == 4
        claim.assert_not_called()
        assert await bridge.handoff.read() == {"state": "idle"}
        await app({
            "type": "websocket", "path": "/ws/StudioAdvisor/host/advisor/alice", "headers": [], "query_string": b"",
        }, AsyncMock(return_value={"type": "websocket.connect"}), AsyncMock())
        assert len(live.continued) == 1 and not transport.errors and not pm.failed
        with pytest.raises(OverviewUnavailable):
            await handler(committed_turn())  # Cannot borrow a matching socket outside the submit task.
        if fault in (None, "lost_ack"):
            claim.assert_awaited_once()
            row, = bridge.case.sessions._docs.values()
            assert row["overview_guard"]["phase"] == "pending" and row["pending_harness_decision"]
            proof = row["overview_guard"]["turn"]
            assert (proof["human"], proof["facts"], proof["reply"]) == ("sent", "facts", "reply")
            assert list(row["overview_turns"].values()) == ["change"]
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                view = (await client.get(PATH)).json()
                assert view["state"] == "pending" and view["label"] == "Review full rebuild"
                assert (await client.get(PATH)).json() == view
                choice = {k: view[k] for k in ("action_id", "version")}
                assert (await client.post(PATH + "/cancel", json=choice)).json() == {"state": "idle"}
            await producer.committed(committed_turn(), lambda: bridge.owner)
            claim.assert_awaited_once()
            assert await bridge.handoff.read() == {"state": "idle"}
        else:
            assert not bridge.case.sessions._docs
    assert transport.on_committed_overview_turn is None and not hasattr(app.state, "overview_handoffs")
    assert not bridge.case.allocations


async def test_abort_unallocated_after_eligibility_loss_fences_late_winner(bridge):
    await bridge.stage()
    view = await bridge.handoff.read()
    choice = OverviewSelection(action_id=view["action_id"], version=view["version"])
    snapshot = await bridge.handoff._actions().revalidate_for_claim(bridge.owner, "dashboard", choice)
    await ag.overview._claim(bridge.case.router, snapshot, True)
    bridge.host.source.return_value = ag.replace(bridge.source, free_routes=frozenset())
    assert await bridge.handoff.read() == {"state": "abortable", **choice.model_dump()}
    assert await bridge.handoff.answer(choice, accepted=False) == {"state": "idle"}
    assert ag.receipt(bridge.case)["phase"] == "not_started"
    assert not bridge.case.allocations and not bridge.completed


@pytest.mark.parametrize("missing", ["manifest_family", "version", "registry", "pinned_id", "other_app"])
async def test_all_declared_inputs_must_be_proven_before_pending(bridge, missing):
    record = bridge.records[bridge.source.change.refinement_request.extra["canonical_inputs_version"]["theme_capture"]]
    if missing == "manifest_family":
        bridge.source.change.impact_set.affected_declarative_families.remove("concept")
    elif missing == "version":
        bridge.records.pop(record.id)
    elif missing == "registry":
        record.commit_metadata.metadata["build_registry_id"] = "different"
    elif missing == "other_app":
        record.app_id = "another"
    else:
        bridge.records[bridge.source.scope.artifact_version_id].canonical_inputs_version["theme_capture"] = "other-version"
    with pytest.raises(OverviewUnavailable):
        await bridge.stage()
    assert not bridge.case.sessions._docs and not bridge.case.allocations


async def test_dependent_input_changed_after_review_only_allows_dismissal(bridge):
    await bridge.stage()
    view = await bridge.handoff.read()
    choice = OverviewSelection(action_id=view["action_id"], version=view["version"])
    bridge.records[bridge.source.change.refinement_request.extra["canonical_inputs_version"]["workflow_bundle"]].invalidation_reason = "changed"
    with pytest.raises(OverviewUnavailable):
        await bridge.handoff.answer(choice, accepted=True)
    assert (await bridge.handoff.read())["state"] == "dismiss_only"
    assert await bridge.handoff.answer(choice, accepted=False) == {"state": "idle"}
    assert not bridge.case.allocations


@pytest.mark.parametrize("exit_path", ["decline", "abort", "preflight"])
async def test_cancel_preserves_completed_journey_and_blocks_stale_confirm(bridge, exit_path):
    c = bridge.case
    sid = c.review.session_id
    state = await c.router._load_or_create_state(**c.args)
    state.current_workflow_id, state.current_chat_id = "AppGenerator", "original-chat"
    state.lifecycle_state = SessionLifecycle.COMPLETED
    state.sequence_status = SequenceStatus.COMPLETED
    state.artifact_version_refs = {"app_bundle": bridge.source.scope.artifact_version_id}
    state.last_trigger_source = "run_complete"
    state.sequence_completed_at = state.updated_at
    c.router._complete_active_revision(state)
    state._read_at = state.updated_at
    await c.sessions.insert_one({"_id": sid})
    await c.router._store.upsert(state)

    def previous():
        return {k: deepcopy(v) for k, v in c.sessions._docs[sid].items()
                if k not in {"overview_epoch", "overview_receipts", "overview_turns", "updated_at"}}
    before = previous()
    async with AsyncClient(transport=ASGITransport(app=bridge.app), base_url="http://test") as client:
        await bridge.stage()
        view = (await client.get(PATH)).json()
        selection = OverviewSelection(action_id=view["action_id"], version=view["version"])
        if exit_path == "abort":
            snapshot = await bridge.handoff._actions().revalidate_for_claim(bridge.owner, "dashboard", selection)
            await ag.overview._claim(c.router, snapshot, True)
        if exit_path == "preflight":
            hooks = ag.launcher.get_platform_hooks()

            async def deny(**kwargs):
                raise OverviewUnavailable

            hooks.call_chat_session_fields = deny
            assert (await client.post(PATH + "/confirm", json=selection.model_dump())).status_code == 409
        else:
            assert (await client.post(PATH + "/cancel", json=selection.model_dump())).json() == {"state": "idle"}
        assert (await client.post(PATH + "/confirm", json=selection.model_dump())).status_code == 409
    assert not c.allocations and not bridge.completed
    assert previous() == before
    assert list(c.sessions._docs[sid]["overview_turns"].values()) == ["change"]
    assert ag.receipt(c)["phase"] == ("dismissed" if exit_path == "decline" else "not_started")
