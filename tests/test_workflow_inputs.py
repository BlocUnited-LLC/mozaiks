"""Declared cross-workflow inputs stay pinned to one completed journey/build."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mozaiksai.core.session import router as router_module
from mozaiksai.core.session.model import SessionState
from mozaiksai.core.session.persistence import SessionStateStore
from mozaiksai.core.session.router import SessionRouter
from mozaiksai.core.session.workflow_inputs import (
    resolve_workflow_inputs,
    validate_workflow_input_contracts,
    validate_workflow_inputs_snapshot,
)
from mozaiksai.core.workflow.pack.schema import parse_global_pack_graph
from tests.test_session_router import _FakePersistence


def fixture():
    bindings = [{"name": name.lower(), "workflow": name, "source": {"kind": "context", "context_key": "result"}}
                for name in ("A", "B")]
    raw = {"version": 3, "workflows": [{"id": "Start"}, {"id": "A"}, {"id": "B"},
           {"id": "C", "dependencies": ["A", "B"], "inputs": bindings}],
           "workflow_sequences": [{"id": "review", "steps": [{"workflows": ["Start"]},
                                  {"workflows": ["A", "B"]}, {"workflows": ["C"]}]}]}
    pack = parse_global_pack_graph(raw)
    configs = {name: {"context_variables": {"definitions": {
        "result": {"type": "object", "persisted": True, "model_visible": True, "source": {"type": "computed"}},
    }}} for name in ("Start", "A", "B")}
    definitions = {"workflow_inputs": {"type": "object", "persisted": True, "model_visible": False,
                   "authority_class": "closed_writer_routing_state", "writer_ids": ["transition_router"],
                   "source": {"type": "state"}}}
    for binding in bindings:
        definitions[f"{binding['name']}_result"] = {"type": "object", "source": {"type": "data_reference",
            "required": True, "snapshot": {"context_key": "workflow_inputs", "path": f"inputs.{binding['name']}.value"}}}
    configs["C"] = {"context_variables": {"definitions": definitions}}
    state = SessionState(session_id="session_router::app::owner::subject", app_id="app", user_id="owner::subject",
                         journey_key="review", journey_instance_id="instance", journey_position=1,
                         journey_registry_digest=pack.registry_digest())
    docs = [{"_id": f"chat_{name}", "app_id": "app", "user_id": state.user_id, "workflow_name": name,
             "session_router_session_id": state.session_id, "journey_key": "review", "journey_instance_id": "instance",
             "journey_position": 1, "status": 1, "result": {"selected": name}} for name in ("A", "B")]
    return raw, pack, configs, state, docs


async def resolve(configs, state, docs, pack):
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    return await resolve_workflow_inputs(pack=pack, sequence=pack.journeys[0], state=state, workflow_id="C",
        configs=configs, sessions=sessions, artifact_store=SimpleNamespace(get_build_record=AsyncMock()),
        source_chats={}, chat_scope={"app_id": "app"})


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_pins_both_siblings_independent_of_completion_order(reverse):
    _, pack, configs, state, docs = fixture()
    stale = {**docs[0], "_id": "other_build", "journey_instance_id": "old", "result": {"selected": "LATEST"}}
    result = await resolve(configs, state, [*reversed(docs)] if reverse else [*docs, stale], pack)
    inputs = result["workflow_inputs"]["inputs"]
    assert {name: entry["value"] for name, entry in inputs.items()} == {"a": {"selected": "A"}, "b": {"selected": "B"}}
    assert inputs["a"]["source_chat_id"] == "chat_A"
    docs[0]["result"]["selected"] = "mutated"
    assert inputs["a"]["value"] == {"selected": "A"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    lambda docs: docs.pop(),
    lambda docs: docs.append({**docs[0], "_id": "duplicate"}),
    lambda docs: docs[0].update(user_id="another"),
    lambda docs: docs[0].update(app_id="another"),
    lambda docs: docs[0].update(journey_key="another"),
    lambda docs: docs[0].update(journey_instance_id="another"),
    lambda docs: docs[0].update(status=0),
    lambda docs: docs[0].update(run_build_binding={"build_id": "another"}),
    lambda docs: docs[0].update(result=None),
    lambda docs: docs[0].update(result="wrong-type"),
])
async def test_missing_ambiguous_foreign_and_wrong_typed_sources_fail(change):
    _, pack, configs, state, docs = fixture()
    change(docs)
    with pytest.raises(ValueError):
        await resolve(configs, state, docs, pack)


@pytest.mark.parametrize("change", [
    lambda configs: configs["A"]["context_variables"]["definitions"]["result"].update(persisted=False),
    lambda configs: configs["A"]["context_variables"]["definitions"]["result"].update(authorization=True),
    lambda configs: configs["A"]["context_variables"]["definitions"]["result"].update(authority_class="closed_writer_quality_state"),
    lambda configs: configs["A"]["context_variables"]["definitions"]["result"].update(source={"type": "config"}),
    lambda configs: configs["C"]["context_variables"]["definitions"]["a_result"].update(authorization=True),
    lambda configs: configs["C"]["context_variables"]["definitions"]["a_result"].update(authority_class="closed_writer_routing_state"),
    lambda configs: configs["C"]["context_variables"]["definitions"]["a_result"].update(type="unknown"),
    lambda configs: configs["C"]["context_variables"]["definitions"]["a_result"]["source"].update(required=False),
    lambda configs: configs["C"]["context_variables"]["definitions"]["workflow_inputs"].update(writer_ids=["deterministic_tool"]),
])
def test_informational_contract_rejects_authority_or_missing_projection(change):
    _, pack, configs, _, _ = fixture()
    change(configs)
    with pytest.raises(ValueError):
        validate_workflow_input_contracts(pack, configs)


@pytest.mark.parametrize("change", [
    lambda raw: raw["workflows"][-1]["inputs"][0].update(workflow="Unknown"),
    lambda raw: raw["workflows"][-1]["inputs"][0].update(workflow="C"),
    lambda raw: raw["workflows"][-1]["inputs"][0]["source"].update(kind="latest"),
    lambda raw: raw["workflows"][-1]["inputs"][0]["source"].update(artifact_key="forbidden"),
    lambda raw: raw["workflows"][-1]["inputs"].append(copy.deepcopy(raw["workflows"][-1]["inputs"][0])),
    lambda raw: raw["workflow_sequences"][0]["steps"].reverse(),
    lambda raw: raw["workflow_sequences"][0]["steps"][1].update(workflows=[f"W{i}" for i in range(9)]),
])
def test_binding_and_phase_contracts_fail_closed(change):
    raw, _, _, _, _ = fixture()
    change(raw)
    with pytest.raises(ValueError):
        parse_global_pack_graph(raw)


@pytest.mark.asyncio
async def test_completion_claim_has_one_winner_and_replays_do_not_rewind(monkeypatch):
    _, pack, _, state, docs = fixture()
    # No input resolution is needed for this focused existing-store CAS test.
    pack.workflows[-1].inputs = []
    state.journey_registry_digest = pack.registry_digest()
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    import mozaiksai.core.artifacts.store as artifacts
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: SimpleNamespace(get_current_build_record_refs=AsyncMock(return_value={})))
    original = store.claim_journey_advance
    ready = asyncio.Event()
    calls = 0

    async def claim(next_state, *, expected):
        nonlocal calls
        calls += 1
        if calls == 2:
            ready.set()
        await ready.wait()
        return await original(next_state, expected=expected)

    monkeypatch.setattr(store, "claim_journey_advance", claim)
    results = await asyncio.wait_for(asyncio.gather(*[
        router.advance_journey_after_run_complete(app_id="app", user_id=state.user_id, workflow_id=name, chat_id=f"chat_{name}")
        for name in ("A", "B")]), timeout=5)
    assert sum(result is not None for result in results) == 1
    assert next(result for result in results if result is not None).next_workflows == ["C"]
    assert await router.advance_journey_after_run_complete(app_id="app", user_id=state.user_id,
                                                         workflow_id="A", chat_id="chat_A") is None
    assert (await store.load(app_id="app", user_id=state.user_id)).journey_position == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["completed_prior_phase", "foreign_instance", "missing", "current"])
async def test_resume_selects_a_chat_without_rewinding_or_republishing_the_journey(monkeypatch, selection):
    _, pack, _, state, docs = fixture()
    pack.workflows[-1].inputs = []
    state.journey_registry_digest = pack.registry_digest()
    state.journey_position = 2
    state.current_workflow_id, state.current_chat_id = "C", "chat_C"
    docs.append({**docs[0], "_id": "chat_C", "workflow_name": "C", "journey_position": 2, "status": 0})
    if selection == "foreign_instance":
        docs[0].update(journey_instance_id="older-instance", status=0)
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    monkeypatch.setattr(store, "upsert", AsyncMock(wraps=store.upsert))
    before = await router.get_session_snapshot(app_id="app", user_id=state.user_id)
    requested = "chat_missing" if selection == "missing" else "chat_C" if selection == "current" else "chat_A"
    workflow = "C" if selection == "current" else "A"
    result = await router.resolve_resume(app_id="app", user_id=state.user_id,
                                         requested_chat_id=requested, requested_workflow_id=workflow)
    assert result["chat_id"] == requested
    assert result["session_state"] == before
    assert await router.get_session_snapshot(app_id="app", user_id=state.user_id) == before
    store.upsert.assert_not_awaited()
    assert await router.advance_journey_after_run_complete(app_id="app", user_id=state.user_id,
                                                           workflow_id="A", chat_id="chat_A") is None
    with pytest.raises(ValueError, match="phase changed"):
        await router.annotate_workflow_chat(app_id="app", user_id=state.user_id, workflow_id="A", chat_id="chat_A",
                                            journey_id="review", journey_position=1)
    store.upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_new_entry_after_completion_mints_an_independent_repeatable_journey(monkeypatch):
    from datetime import UTC, datetime

    from mozaiksai.core.session.model import SequenceStatus, TriggerInput

    _, pack, _, state, docs = fixture()
    pack.workflows[-1].inputs = []
    state.journey_registry_digest = pack.registry_digest()
    state.journey_position = 2
    state.sequence_status = SequenceStatus.COMPLETED
    state.sequence_completed_at = datetime.now(UTC)
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    await router.route_trigger(TriggerInput(app_id="app", user_id=state.user_id, workflow_id="Start",
                                            journey_id="review", trigger_source="manual"))
    fresh = await store.load(app_id="app", user_id=state.user_id)
    assert fresh.journey_instance_id != state.journey_instance_id
    assert fresh.journey_position == 0 and fresh.sequence_status == SequenceStatus.IN_PROGRESS
    assert fresh.sequence_completed_at is None and fresh.current_chat_id is None
    sessions._docs["chat_new_start"] = {"_id": "chat_new_start", "app_id": "app", "user_id": state.user_id,
                                       "workflow_name": "Start", "status": 1}
    await router.bind_workflow_session(app_id="app", user_id=state.user_id, workflow_id="Start", chat_id="chat_new_start",
                                       journey_id="review", journey_position=0)
    advance = await router.advance_journey_after_run_complete(app_id="app", user_id=state.user_id,
                                                             workflow_id="Start", chat_id="chat_new_start")
    assert advance.next_workflows == ["A", "B"] and advance.journey_instance_id == fresh.journey_instance_id
    assert await router.advance_journey_after_run_complete(app_id="app", user_id=state.user_id,
                                                           workflow_id="A", chat_id="chat_A") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("intermediate", [False, True])
async def test_completed_journey_can_start_again_at_its_declared_initial_choice(monkeypatch, intermediate):
    from mozaiksai.core.session.model import SequenceStatus, TriggerInput

    raw, _, _, state, _ = fixture()
    raw["workflows"][-1]["inputs"] = []
    raw["transitions"] = [{"id": "entry", "transition_type": "user_choice", "ui": {"component": "LauncherScreen"}, "options": [
        {"id": "go", "route_to": "gate" if intermediate else "Start"},
    ]}]
    prefix = [{"transition": "entry"}]
    if intermediate:
        raw["transitions"].append({"id": "gate", "transition_type": "chat_session", "route_to": "Start"})
        prefix.append({"transition": "gate"})
    raw["workflow_sequences"][0]["steps"] = prefix + raw["workflow_sequences"][0]["steps"]
    pack = parse_global_pack_graph(raw)
    state.sequence_status = SequenceStatus.COMPLETED
    state.journey_position = len(pack.journeys[0].steps) - 1
    persistence = _FakePersistence()
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    resolution = await router.resolve_transition(app_id="app", user_id=state.user_id, transition_id="entry",
                                                  option_id="go", journey_id="review")
    started = await store.load(app_id="app", user_id=state.user_id)
    assert started.journey_instance_id != state.journey_instance_id
    assert started.sequence_status == SequenceStatus.IN_PROGRESS
    if intermediate:
        assert resolution.resolution_type == "transition"
        resolution = await router.resolve_transition(app_id="app", user_id=state.user_id, transition_id="gate",
                                                      journey_id="review")
    assert resolution.routing_decision.workflow_id == "Start"
    await router.route_trigger(TriggerInput(app_id="app", user_id=state.user_id, workflow_id="Start",
                                            journey_id="review", trigger_source="transition"))
    launched = await store.load(app_id="app", user_id=state.user_id)
    assert launched.journey_instance_id == started.journey_instance_id
    assert launched.journey_position == len(prefix)
    assert launched.sequence_status == SequenceStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_exact_artifact_manifest_and_provenance(monkeypatch):
    raw, _, configs, state, docs = fixture()
    source = raw["workflows"][-1]["inputs"][0]["source"]
    source.update(kind="artifact", context_key="record_id", artifact_family="research", artifact_key="summary")
    pack = parse_global_pack_graph(raw)
    configs["A"]["context_variables"]["definitions"]["record_id"] = {
        "type": "string", "persisted": True, "source": {"type": "computed"}}
    docs[0]["record_id"] = "av_exact"
    payload = {"selected": "exact"}
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    metadata = SimpleNamespace(source_chat_id="chat_A", source_workflow="A", author_user_id=state.user_id,
                               metadata={"summary_payload": payload})
    record = SimpleNamespace(id="av_exact", app_id="app", source_chat_id="chat_A", source_workflow="A",
        commit_metadata=metadata, build_family="research", build_key="summary", lifecycle_status="draft", validation_status="pending",
        files_manifest=[SimpleNamespace(path="summary.json", size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())])
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    store = SimpleNamespace(get_build_record=AsyncMock(return_value=record))
    kwargs = dict(pack=pack, sequence=pack.journeys[0], state=state, workflow_id="C", configs=configs,
                  sessions=sessions, artifact_store=store, source_chats={}, chat_scope={"app_id": "app"})
    result = await resolve_workflow_inputs(**kwargs)
    assert result["workflow_inputs"]["inputs"]["a"]["build_record_id"] == "av_exact"
    store.get_build_record.assert_awaited_once_with(app_id="app", build_record_id="av_exact")
    record.files_manifest[0].sha256 = "0" * 64
    with pytest.raises(ValueError, match="manifest"):
        await resolve_workflow_inputs(**kwargs)
    record.commit_metadata.author_user_id = "foreign"
    with pytest.raises(ValueError, match="provenance"):
        await resolve_workflow_inputs(**kwargs)


@pytest.mark.asyncio
async def test_router_resolves_and_admits_all_sibling_inputs_before_claim(monkeypatch):
    _, pack, configs, state, docs = fixture()
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    import mozaiksai.core.artifacts.store as artifacts
    from mozaiksai.core.workflow.workflow_manager import workflow_manager
    monkeypatch.setattr(workflow_manager, "get_config", lambda name: configs[name])
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: SimpleNamespace(get_current_build_record_refs=AsyncMock(return_value={})))
    result = await router.advance_journey_after_run_complete(app_id="app", user_id=state.user_id, workflow_id="A", chat_id="chat_A")
    snapshot = result.input_context_by_workflow["C"]["workflow_inputs"]
    assert snapshot["inputs"]["a"]["value"] == {"selected": "A"}
    assert snapshot["inputs"]["b"]["value"] == {"selected": "B"}
    assert validate_workflow_inputs_snapshot(snapshot, workflow_id="C", app_id="app", user_id=state.user_id,
        journey_key="review", journey_instance_id="instance", binding=None) == snapshot
    snapshot["inputs"]["a"]["value"]["selected"] = "corrupt"
    with pytest.raises(ValueError, match="checksum"):
        validate_workflow_inputs_snapshot(snapshot, workflow_id="C", app_id="app", user_id=state.user_id,
            journey_key="review", journey_instance_id="instance", binding=None)


@pytest.mark.asyncio
async def test_invalid_consumer_input_does_not_claim_phase(monkeypatch):
    _, pack, configs, state, docs = fixture()
    configs["C"]["context_variables"]["definitions"]["a_result"]["type"] = "string"
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    from mozaiksai.core.workflow.workflow_manager import workflow_manager
    monkeypatch.setattr(workflow_manager, "get_config", lambda name: configs[name])
    with pytest.raises(ValueError, match="producer type|consumer type"):
        await router.advance_journey_after_run_complete(app_id="app", user_id=state.user_id, workflow_id="A", chat_id="chat_A")
    assert (await store.load(app_id="app", user_id=state.user_id)).journey_position == 1


@pytest.mark.parametrize("producer_type,consumer_type,valid", [
    ("str", "string", True), ("int", "integer", True), ("int", "number", True),
    ("bool", "boolean", True), ("float", "number", True), ("object", "string", False),
    ("number", "integer", False), ("boolean", "integer", False),
])
def test_static_full_value_type_contract(producer_type, consumer_type, valid):
    _, pack, configs, _, _ = fixture()
    configs["A"]["context_variables"]["definitions"]["result"]["type"] = producer_type
    configs["C"]["context_variables"]["definitions"]["a_result"]["type"] = consumer_type
    if valid:
        validate_workflow_input_contracts(pack, configs)
    else:
        with pytest.raises(ValueError, match="producer type"):
            validate_workflow_input_contracts(pack, configs)


@pytest.mark.asyncio
async def test_initial_parallel_entry_rejected_before_allocation(monkeypatch):
    from mozaiksai.core.session import launcher
    from mozaiksai.core.workflow.pack import config
    _, pack, _, _, _ = fixture()
    monkeypatch.setattr(config, "load_global_pack_graph", lambda: pack)
    hook = AsyncMock(side_effect=AssertionError("host allocation must not run"))
    monkeypatch.setattr(launcher, "get_platform_hooks", lambda: SimpleNamespace(call_chat_session_fields=hook))
    with pytest.raises(ValueError, match="before initial allocation"):
        await launcher.prepare_routed_workflow_launch(workflow_id="A", app_id="app", user_id="owner", journey_id="review")
    hook.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("completed,position,trigger_source", [(True, 2, "run_complete"), (False, 2, "manual"), (False, 1, "run_complete")])
async def test_consumer_cannot_reenter_completed_or_unclaimed_phase(monkeypatch, completed, position, trigger_source):
    from mozaiksai.core.session.model import SequenceStatus, TriggerInput

    _, pack, _, state, docs = fixture()
    state.journey_position = position
    if completed:
        state.sequence_status = SequenceStatus.COMPLETED
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    with pytest.raises(ValueError, match="new journey|current journey handoff"):
        await router.route_trigger(TriggerInput(app_id="app", user_id=state.user_id, trigger_source=trigger_source,
                                                workflow_id="C", journey_id="review"))
    assert (await store.load(app_id="app", user_id=state.user_id)).journey_position == position


@pytest.mark.asyncio
async def test_bound_producers_and_snapshot_require_exact_target_build():
    _, pack, configs, state, docs = fixture()
    state.target_app_id = "target"
    binding = {"build_registry_id": "registry", "target_app_id": "target", "build_id": "build", "phase": "genesis"}
    for doc in docs:
        doc["run_build_binding"] = dict(binding)
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    kwargs = dict(pack=pack, sequence=pack.journeys[0], state=state, workflow_id="C", configs=configs,
                  sessions=sessions, artifact_store=None, source_chats={}, chat_scope={"app_id": "app"}, expected_binding=binding)
    snapshot = (await resolve_workflow_inputs(**kwargs))["workflow_inputs"]
    assert validate_workflow_inputs_snapshot(snapshot, workflow_id="C", app_id="app", user_id=state.user_id,
        journey_instance_id="instance", journey_key="review", binding=binding) == snapshot
    for field, changed in [("app_id", "foreign"), ("user_id", "foreign"), ("journey_instance_id", "foreign"),
                           ("journey_key", "foreign"), ("consumer_workflow", "foreign"), ("target_app_id", "foreign")]:
        with pytest.raises(ValueError, match="consumer session"):
            validate_workflow_inputs_snapshot({**snapshot, field: changed}, workflow_id="C", app_id="app", user_id=state.user_id,
                journey_instance_id="instance", journey_key="review", binding=binding)
    sessions._docs["chat_B"]["run_build_binding"]["build_id"] = "another-build"
    kwargs["source_chats"] = {}
    with pytest.raises(ValueError, match="another build"):
        await resolve_workflow_inputs(**kwargs)


@pytest.mark.asyncio
async def test_transition_event_round_trip_recomputes_private_inputs_at_http_boundary(monkeypatch):
    import httpx
    from fastapi import FastAPI

    import mozaiksai.core.artifacts.store as artifacts
    from mozaiksai.core.auth import UserPrincipal, require_user_scope
    from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
    from mozaiksai.core.session import launcher
    from mozaiksai.core.workflow.pack import journey_orchestrator as journey_module
    from mozaiksai.core.workflow.workflow_manager import workflow_manager
    from mozaiksai.hosts.routers import transitions

    raw, _, configs, state, docs = fixture()
    raw["transitions"] = [{"id": "review_gate", "transition_type": "chat_session", "route_to": "C"}]
    raw["workflow_sequences"][0]["steps"].insert(2, {"transition": "review_gate"})
    configs["C"]["context_variables"]["definitions"]["handoff_receipt"] = {
        "type": "object", "authority_class": "closed_writer_routing_state", "writer_ids": ["transition_router"],
        "source": {"type": "state"}, "persisted": True,
    }
    for doc in docs:
        doc["handoff_receipt"] = {"selected": "server-owned"}
    pack = parse_global_pack_graph(raw)
    state.journey_registry_digest = pack.registry_digest()
    persistence = _FakePersistence()
    sessions = await persistence._coll()
    sessions._docs = {doc["_id"]: doc for doc in docs}
    store = SessionStateStore(persistence)
    await store.upsert(state)
    router = SessionRouter(persistence=persistence, store=store)
    monkeypatch.setattr(router_module, "load_global_pack_graph", lambda: pack)
    monkeypatch.setattr(journey_module, "load_global_pack_graph", lambda: pack)
    from mozaiksai.core.workflow.pack import config as pack_config

    monkeypatch.setattr(pack_config, "load_global_pack_graph", lambda: pack)
    monkeypatch.setattr(launcher, "load_global_pack_graph", lambda: pack)
    monkeypatch.setattr(workflow_manager, "get_config", lambda name: configs[name])
    monkeypatch.setattr(workflow_manager, "get_all_workflow_names", lambda: list(configs))
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: SimpleNamespace(get_current_build_record_refs=AsyncMock(return_value={})))
    allocations = []
    hooks = PlatformHookRegistry()
    async def session_fields(**kwargs):
        allocations.append(kwargs)
        return {}
    hooks.register_bundle({"chat_session_fields": session_fields}, source="test")
    monkeypatch.setattr(launcher, "get_platform_hooks", lambda: hooks)
    monkeypatch.setattr(launcher, "get_session_router", lambda: router, raising=False)
    monkeypatch.setattr(router_module, "get_session_router", lambda: router)
    monkeypatch.setattr(launcher, "_PERSISTENCE_MANAGER", persistence)
    created = []

    async def create_chat_session(chat_id, app_id, workflow_name, user_id, extra_fields=None, **_):
        created.append(chat_id)
        sessions._docs[chat_id] = {"_id": chat_id, "app_id": app_id, "user_id": user_id,
                                  "workflow_name": workflow_name, "status": 0, **(extra_fields or {})}

    monkeypatch.setattr(persistence, "create_chat_session", create_chat_session, raising=False)
    events = []
    async def send_event(event, chat_id):
        events.append(event)
    transport = SimpleNamespace(_get_or_create_persistence_manager=lambda: persistence, send_event_to_ui=send_event)
    orchestrator = journey_module.JourneyOrchestrator()
    async def get_conn(chat_id):
        return {"websocket": object(), "ws_id": 77}, transport
    async def get_router(**_):
        return router
    monkeypatch.setattr(orchestrator, "_get_transport_conn", get_conn)
    monkeypatch.setattr(journey_module, "get_session_router_for_chat", get_router)
    await orchestrator.handle_run_complete({"chat_id": "chat_A", "workflow_name": "A", "app_id": "app",
                                             "user_id": state.user_id, "status": 1, "run_completed": True})
    assert len(events) == 1 and events[0]["type"] == "chat.transition_requested"
    data = events[0]["data"]
    assert "workflow_inputs" not in data["context_variables"]
    principal = UserPrincipal(user_id=state.user_id, app_id="app", roles=["admin"],
                              email=None, name=None, scopes=[], raw_claims={})
    app = FastAPI()
    app.include_router(transitions.router)
    app.dependency_overrides[require_user_scope] = lambda: principal
    body = {"transition_id": data["transition_id"], "journey_id": data["journey_key"],
            "source_chat_id": "chat_A", "context_variables": data["context_variables"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        rejected = await client.post("/api/transitions/resolve", json={**body, "context_variables": {"workflow_inputs": {}}})
        assert rejected.status_code == 400
        assert created == []
        assert allocations == []
        native_receipt = await client.post("/api/transitions/resolve", json={**body, "context_variables": {"handoff_receipt": {"selected": "forged"}}})
        assert native_receipt.status_code == 400
        assert "caller_input" in native_receipt.text
        assert created == allocations == []
        response = await client.post("/api/transitions/resolve", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["resolution_type"] == "chat_session"
    assert "workflow_inputs" not in response.json()["context_variables"]
    assert len(created) == 1
    root = sessions._docs[created[0]]["workflow_inputs"]
    assert sessions._docs[created[0]]["handoff_receipt"] == {"selected": "server-owned"}
    assert {name: value["value"] for name, value in root["inputs"].items()} == {"a": {"selected": "A"}, "b": {"selected": "B"}}


@pytest.mark.asyncio
async def test_caller_only_permission_survives_separate_router_admission(monkeypatch):
    from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
    from mozaiksai.core.session import launcher
    from mozaiksai.core.session.model import RoutingDecision
    from mozaiksai.core.workflow.pack import config
    from mozaiksai.core.workflow.workflow_manager import workflow_manager

    definition = {"context_variables": {"definitions": {"caller_value": {"type": "string", "writer_ids": ["caller_input"], "source": {"type": "state"}}}}}
    monkeypatch.setattr(config, "load_global_pack_graph", lambda: None)
    monkeypatch.setattr(workflow_manager, "get_config", lambda _: definition)
    monkeypatch.setattr(launcher, "get_platform_hooks", lambda: PlatformHookRegistry())
    monkeypatch.delenv("MOZAIKS_LAUNCH_CONTEXT_PROVIDER", raising=False)
    class Router:
        async def route_trigger(self, trigger):
            return RoutingDecision(workflow_id="CallerWorkflow", requested_workflow_id="CallerWorkflow")
    prepared = await launcher.prepare_routed_workflow_launch(workflow_id="CallerWorkflow", app_id="app", user_id="owner",
        context_variables={"caller_value": "allowed"}, session_router=Router())
    assert prepared.validated_context == {"caller_value": "allowed"}
