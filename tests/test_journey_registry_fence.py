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


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [False, True])
async def test_explicit_sequence_rejects_nonmember_during_preflight(monkeypatch, persist):
    raw, _, _, state, docs = fixture()
    raw["workflows"].append({"id": "Other"})
    pack = parse_global_pack_graph(raw)
    state.journey_registry_digest = pack.registry_digest()
    router, store, _ = await router_for(monkeypatch, pack, state, docs)
    before = await store.load(app_id=state.app_id, user_id=state.user_id)
    with pytest.raises(ValueError, match="not part of journey"):
        await router.route_trigger(
            TriggerInput(app_id=state.app_id, user_id=state.user_id, workflow_id="Other",
                         journey_id="review", trigger_source="page"),
            persist=persist,
        )
    assert await store.load(app_id=state.app_id, user_id=state.user_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("journey,workflow,error", [
    ("missing", "Start", "Unknown journey_id"),
    ("review", "Other", "not part of journey"),
])
async def test_explicit_sequence_rejected_before_host_hooks(monkeypatch, journey, workflow, error):
    from mozaiksai.core.session import launcher
    from mozaiksai.core.workflow.pack import config

    raw, _, _, _, _ = fixture()
    raw["workflows"].append({"id": "Other"})
    pack = parse_global_pack_graph(raw)
    monkeypatch.setattr(config, "load_global_pack_graph", lambda: pack)
    monkeypatch.setattr(launcher, "validate_context_for_workflow", lambda _workflow, values, **_: values)
    hooks = SimpleNamespace(call_chat_prereqs=AsyncMock(), call_chat_session_fields=AsyncMock())
    monkeypatch.setattr(launcher, "get_platform_hooks", lambda: hooks)
    with pytest.raises(ValueError, match=error):
        await launcher.prepare_routed_workflow_launch(
            workflow_id=workflow, app_id="app", user_id="owner", journey_id=journey,
        )
    hooks.call_chat_prereqs.assert_not_awaited()
    hooks.call_chat_session_fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger_source", ["page", "action", "manual", "chat"])
async def test_explicit_initial_new_chat_has_its_own_active_journey(monkeypatch, trigger_source):
    _, pack, _, state, docs = fixture()
    router, store, _ = await router_for(monkeypatch, pack, state, docs)
    await router.route_trigger(TriggerInput(
        app_id=state.app_id, user_id=state.user_id, workflow_id="Start",
        journey_id="review", trigger_source=trigger_source,
    ))
    fresh = await store.load(app_id=state.app_id, user_id=state.user_id)
    assert fresh.journey_instance_id != state.journey_instance_id
    assert fresh.journey_position == 0
    assert fresh.journey_registry_digest == state.journey_registry_digest


@pytest.mark.asyncio
async def test_trusted_initial_retry_preserves_the_existing_journey(monkeypatch):
    from mozaiksai.core.session.trigger_routing import TriggerRoutingContribution

    _, pack, _, state, docs = fixture()
    state.journey_position = 0
    router, store, _ = await router_for(monkeypatch, pack, state, docs)
    await router.route_trigger(
        TriggerInput(app_id=state.app_id, user_id=state.user_id, workflow_id="Start",
                     journey_id="review", trigger_source="manual"),
        contribution=TriggerRoutingContribution(
            workflow_id="Start", journey_id="review", require_exact_route=True,
        ),
    )
    continued = await store.load(app_id=state.app_id, user_id=state.user_id)
    assert continued.journey_instance_id == state.journey_instance_id
    assert continued.journey_registry_digest == state.journey_registry_digest
    assert continued.journey_position == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_explicit_page_sequence_checks_outside_prerequisite_before_hooks(monkeypatch, completed):
    from mozaiksai.core.session import launcher
    from mozaiksai.core.workflow.pack import config
    from mozaiksai.core.workflow.workflow_manager import workflow_manager

    raw, _, configs, state, docs = fixture()
    raw["workflows"].append({"id": "Outside"})
    raw["workflows"][0]["dependencies"] = ["Outside"]
    pack = parse_global_pack_graph(raw)
    state.journey_registry_digest = pack.registry_digest()
    if completed:
        docs.append({"_id": "outside", "app_id": state.app_id, "user_id": state.user_id,
                     "workflow_name": "Outside", "status": 1})
    router, _, _ = await router_for(monkeypatch, pack, state, docs)
    monkeypatch.setattr(config, "load_global_pack_graph", lambda: pack)
    monkeypatch.setattr(router_module, "get_session_router", lambda: router)
    monkeypatch.setattr(workflow_manager, "get_config", lambda name: configs.get(name) or {})
    hooks = SimpleNamespace(
        call_chat_prereqs=AsyncMock(return_value=(True, "")),
        call_chat_session_fields=AsyncMock(return_value={}),
    )
    monkeypatch.setattr(launcher, "get_platform_hooks", lambda: hooks)
    if completed:
        prepared = await launcher.prepare_routed_workflow_launch(
            workflow_id="Start", app_id=state.app_id, user_id=state.user_id,
            journey_id="review", trigger_source="page",
        )
        assert prepared.workflow_id == "Start"
        assert prepared.journey_id == "review"
        hooks.call_chat_prereqs.assert_awaited_once()
    else:
        with pytest.raises(ValueError, match="outside its selected sequence"):
            await launcher.prepare_routed_workflow_launch(
                workflow_id="Start", app_id=state.app_id, user_id=state.user_id,
                journey_id="review", trigger_source="page",
            )
        hooks.call_chat_prereqs.assert_not_awaited()
        hooks.call_chat_session_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_build_review_transition_binds_and_completes_its_phase(monkeypatch):
    from pathlib import Path

    from mozaiksai.core.workflow.pack.config import (
        load_global_pack_graph,
        require_workflow_sequence_member,
    )
    from mozaiksai.core.workflow.pack.schema import normalize_step_groups

    pack = load_global_pack_graph(
        workflows_root=Path(__file__).resolve().parents[1] / "factory_app" / "workflows",
    )
    sequence = require_workflow_sequence_member(pack, "build", "AppReview")
    groups = normalize_step_groups(sequence.steps, pack=pack)
    assert sequence.steps[-1].transition == "app_review"
    assert groups[-1] == ["AppReview"]
    _, _, _, state, _ = fixture()
    state.journey_key = "build"
    state.journey_registry_digest = pack.registry_digest()
    state.journey_position = len(groups) - 2
    source_workflow = groups[-2][0]
    docs = [{
        "_id": "before_review", "app_id": state.app_id, "user_id": state.user_id,
        "workflow_name": source_workflow, "status": 1,
        "session_router_session_id": state.session_id, "journey_instance_id": state.journey_instance_id,
        "journey_key": "build", "journey_position": state.journey_position,
    }]
    router, store, sessions = await router_for(monkeypatch, pack, state, docs)
    monkeypatch.setattr(router, "_find_first_unmet_dependency", AsyncMock(return_value=None))

    selected = await router.route_trigger(
        TriggerInput(app_id=state.app_id, user_id=state.user_id, workflow_id="AppReview",
                     journey_id="build", trigger_source="page"),
        persist=False,
    )
    assert selected.workflow_id == "AppReview" and selected.journey_id == "build"
    next_step = await router.advance_journey_after_run_complete(
        app_id=state.app_id, user_id=state.user_id, workflow_id=source_workflow, chat_id="before_review",
    )
    assert next_step.next_transition_id == "app_review"
    resolution = await router.resolve_transition(
        app_id=state.app_id, user_id=state.user_id, transition_id="app_review", journey_id="build",
    )
    assert resolution.routing_decision.workflow_id == "AppReview"
    sessions._docs["review"] = {
        "_id": "review", "app_id": state.app_id, "user_id": state.user_id,
        "workflow_name": "AppReview", "status": 0,
    }
    await router.bind_workflow_session(
        app_id=state.app_id, user_id=state.user_id, workflow_id="AppReview", chat_id="review",
        journey_id="build",
    )
    sessions._docs["review"]["status"] = 1
    finished = await router.advance_journey_after_run_complete(
        app_id=state.app_id, user_id=state.user_id, workflow_id="AppReview", chat_id="review",
    )
    assert finished.completed
    assert (await store.load(app_id=state.app_id, user_id=state.user_id)).journey_position == len(groups) - 1


@pytest.mark.asyncio
async def test_transition_only_consumer_resolves_its_declared_sibling_inputs():
    from tests.test_workflow_inputs import resolve

    raw, _, configs, state, docs = fixture()
    raw["transitions"] = [{"id": "review", "transition_type": "chat_session", "route_to": "C"}]
    raw["workflow_sequences"][0]["steps"][-1] = {"transition": "review"}
    pack = parse_global_pack_graph(raw)
    state.journey_registry_digest = pack.registry_digest()
    resolved = await resolve(configs, state, docs, pack)
    assert set(resolved["workflow_inputs"]["inputs"]) == {"a", "b"}
    assert resolved["workflow_inputs"]["consumer_workflow"] == "C"


@pytest.mark.parametrize("steps", [
    [{"transition": "review"}, {"workflows": ["B"]}, {"workflows": ["A"]}],
    [{"transition": "review"}, {"workflows": ["A", "B"]}],
])
def test_ambiguous_chat_transition_workflow_phase_is_rejected(steps):
    with pytest.raises(ValueError, match="more than once"):
        parse_global_pack_graph({
            "version": 3, "workflows": [{"id": "A"}, {"id": "B"}],
            "transitions": [{"id": "review", "transition_type": "chat_session", "route_to": "A"}],
            "workflow_sequences": [{"id": "build", "steps": steps}],
        })


def test_chat_transition_keeps_adjacent_explicit_single_workflow_phase():
    from mozaiksai.core.workflow.pack.schema import normalize_step_groups

    pack = parse_global_pack_graph({
        "version": 3, "workflows": [{"id": "A"}],
        "transitions": [{"id": "review", "transition_type": "chat_session", "route_to": "A"}],
        "workflow_sequences": [{"id": "build", "steps": [
            {"transition": "review"}, {"workflows": ["A"]},
        ]}],
    })
    assert normalize_step_groups(pack.journeys[0].steps, pack=pack) == [[], ["A"]]


def test_backend_only_workflow_cannot_enter_sequence_through_chat_transition():
    with pytest.raises(ValueError, match="includes BackendOnly"):
        parse_global_pack_graph({
            "version": 3, "workflows": [{"id": "Worker", "startup_mode": "BackendOnly"}],
            "transitions": [{"id": "run", "transition_type": "chat_session", "route_to": "Worker"}],
            "workflow_sequences": [{"id": "build", "steps": [{"transition": "run"}]}],
        })
