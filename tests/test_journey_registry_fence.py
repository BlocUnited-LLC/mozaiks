"""An existing journey never advances under a different workflow registry."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mozaiksai.core.session import router as router_module
from mozaiksai.core.session.model import TriggerInput
from mozaiksai.core.session.persistence import SessionStateStore
from mozaiksai.core.session.router import SessionRouter
from mozaiksai.core.workflow.pack.schema import parse_global_pack_graph
from tests.test_session_router import _FakePersistence
from tests.test_workflow_inputs import fixture


async def router_for(monkeypatch, pack, state, docs):
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {document["_id"]: document for document in docs}
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    import mozaiksai.core.artifacts.store as artifacts

    monkeypatch.setattr(
        artifacts, "get_artifact_store",
        lambda: SimpleNamespace(get_current_build_record_refs=AsyncMock(return_value={})),
    )
    return router, store, sessions


def test_registry_digest_is_canonical_and_tracks_topology_and_input_contracts():
    raw, pack, _, _, _ = fixture()
    reordered = {key: raw[key] for key in reversed(raw)}
    assert parse_global_pack_graph(reordered).registry_digest() == pack.registry_digest()
    for mutation in ("input", "phase"):
        changed = copy.deepcopy(raw)
        if mutation == "input":
            changed["workflows"][-1]["inputs"][0]["source"]["context_key"] = "other_result"
        else:
            changed["workflow_sequences"][0]["steps"][1]["workflows"].reverse()
        assert parse_global_pack_graph(changed).registry_digest() != pack.registry_digest()


@pytest.mark.asyncio
@pytest.mark.parametrize("unpinned", [False, True])
async def test_changed_or_unpinned_journey_cannot_advance_or_rebind(monkeypatch, unpinned):
    _, pack, _, state, docs = fixture()
    if unpinned:
        state.journey_registry_digest = None
    else:
        pack.workflows[-1].inputs[0].source.context_key = "another_result"
    router, store, _ = await router_for(monkeypatch, pack, state, docs)
    before = await store.load(app_id=state.app_id, user_id=state.user_id)
    with pytest.raises(ValueError, match="Start a new journey"):
        await router.advance_journey_after_run_complete(
            app_id=state.app_id, user_id=state.user_id, workflow_id="A", chat_id="chat_A",
        )
    with pytest.raises(ValueError, match="Start a new journey"):
        await router.bind_workflow_session(
            app_id=state.app_id, user_id=state.user_id, workflow_id="A", chat_id="chat_A",
            journey_id="review", journey_position=1,
        )
    with pytest.raises(ValueError, match="Start a new journey"):
        await router._input_context(pack, pack.journeys[0], state, "C")
    assert await store.load(app_id=state.app_id, user_id=state.user_id) == before
    # Existing transcripts remain available even when automatic advancement is fenced.
    assert (await router.resolve_resume(
        app_id=state.app_id, user_id=state.user_id, requested_chat_id="chat_A",
    ))["chat_id"] == "chat_A"


@pytest.mark.asyncio
@pytest.mark.parametrize("unpinned", [False, True])
async def test_explicit_initial_workflow_starts_a_fresh_pinned_journey(monkeypatch, unpinned):
    _, pack, _, state, docs = fixture()
    state.journey_registry_digest = None if unpinned else "old-registry"
    router, store, sessions = await router_for(monkeypatch, pack, state, docs)
    await router.route_trigger(TriggerInput(
        app_id=state.app_id, user_id=state.user_id, workflow_id="Start",
        journey_id="review", trigger_source="manual",
    ))
    started = await store.load(app_id=state.app_id, user_id=state.user_id)
    assert started.journey_instance_id != state.journey_instance_id
    assert started.journey_registry_digest == pack.registry_digest()
    assert started.journey_position == 0
    sessions._docs["fresh_start"] = {
        "_id": "fresh_start", "app_id": state.app_id, "user_id": state.user_id,
        "workflow_name": "Start", "status": 1,
    }
    await router.bind_workflow_session(
        app_id=state.app_id, user_id=state.user_id, workflow_id="Start", chat_id="fresh_start",
        journey_id="review", journey_position=0,
    )
    advance = await router.advance_journey_after_run_complete(
        app_id=state.app_id, user_id=state.user_id, workflow_id="Start", chat_id="fresh_start",
    )
    assert advance.next_workflows == ["A", "B"]
    persisted = await store.load(app_id=state.app_id, user_id=state.user_id)
    assert persisted.journey_registry_digest == started.journey_registry_digest
    snapshot = await router.get_session_snapshot(app_id=state.app_id, user_id=state.user_id)
    assert snapshot["journey_registry_digest"] == started.journey_registry_digest


@pytest.mark.asyncio
@pytest.mark.parametrize("transition_type", ["user_choice", "user_choice_context", "user_choice_route", "confirm"])
async def test_transition_drift_is_fenced_and_initial_choice_can_start_fresh(monkeypatch, transition_type):
    raw, _, _, state, docs = fixture()
    raw["transitions"] = [{
        "id": "entry", "transition_type": transition_type,
        "ui": {"component": "LauncherScreen"},
        "options": [{"id": "go", "route_to": "Start"}],
    }, {
        "id": "later", "transition_type": "chat_session", "route_to": "C",
    }]
    if transition_type == "confirm":
        raw["transitions"][0].pop("options")
        raw["transitions"][0]["confirm_route"] = "Start"
    raw["workflow_sequences"][0]["steps"].insert(0, {"transition": "entry"})
    pack = parse_global_pack_graph(raw)
    state.journey_registry_digest = "old-registry"
    router, store, _ = await router_for(monkeypatch, pack, state, docs)
    with pytest.raises(ValueError, match="Start a new journey"):
        await router.resolve_transition(
            app_id=state.app_id, user_id=state.user_id, transition_id="later", journey_id="review",
        )
    resolution = await router.resolve_transition(
        app_id=state.app_id, user_id=state.user_id, transition_id="entry",
        option_id="confirm" if transition_type == "confirm" else "go", journey_id="review",
    )
    assert resolution.routing_decision.workflow_id == "Start"
    fresh = await store.load(app_id=state.app_id, user_id=state.user_id)
    assert fresh.journey_instance_id != state.journey_instance_id
    assert fresh.journey_registry_digest == pack.registry_digest()


@pytest.mark.asyncio
async def test_registry_version_error_is_actionable_in_existing_chat_error(monkeypatch):
    from mozaiksai.core.session.model import JourneyRegistryMismatchError
    from mozaiksai.core.workflow.pack.journey_orchestrator import JourneyOrchestrator

    orchestrator = JourneyOrchestrator()
    transport = SimpleNamespace(send_event_to_ui=AsyncMock())
    monkeypatch.setattr(
        orchestrator, "_handle_run_complete_inner",
        AsyncMock(side_effect=JourneyRegistryMismatchError()),
    )
    monkeypatch.setattr(
        orchestrator, "_get_transport_conn",
        AsyncMock(return_value=({"websocket": object()}, transport)),
    )
    await orchestrator.handle_run_complete({"chat_id": "source", "status": "completed"})
    event, chat_id = transport.send_event_to_ui.await_args.args
    assert chat_id == "source"
    assert event["data"]["error_code"] == "JOURNEY_ADVANCE_FAILED"
    assert "Start a new journey" in event["data"]["message"]


@pytest.mark.asyncio
async def test_confirm_declared_approval_restarts_while_cancel_preserves_existing_journey(monkeypatch):
    raw, _, _, state, docs = fixture()
    raw["transitions"] = [{
        "id": "entry", "transition_type": "confirm",
        "ui": {"component": "LauncherScreen"},
        "options": [{"id": "approve", "route_to": "Start"}],
        "confirm_route": "Start",
        "cancel_route": "Start",
    }]
    raw["workflow_sequences"][0]["steps"].insert(0, {"transition": "entry"})
    pack = parse_global_pack_graph(raw)
    state.journey_registry_digest = "old-registry"
    router, store, _ = await router_for(monkeypatch, pack, state, docs)
    before = await store.load(app_id=state.app_id, user_id=state.user_id)
    with pytest.raises(ValueError, match="Start a new journey"):
        await router.resolve_transition(
            app_id=state.app_id, user_id=state.user_id, transition_id="entry",
            option_id="cancel", journey_id="review",
        )
    assert await store.load(app_id=state.app_id, user_id=state.user_id) == before

    resolution = await router.resolve_transition(
        app_id=state.app_id, user_id=state.user_id, transition_id="entry",
        option_id="approve", journey_id="review",
    )
    assert resolution.routing_decision.workflow_id == "Start"
    fresh = await store.load(app_id=state.app_id, user_id=state.user_id)
    assert fresh.journey_instance_id != before.journey_instance_id
    assert fresh.journey_registry_digest == pack.registry_digest()
