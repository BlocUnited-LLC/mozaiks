"""No host endpoint or live provider. Exercise the server-owned session boundary."""

from __future__ import annotations

import asyncio
import os
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from mozaiksai.core.dashboard.actions import OverviewIntent, OverviewUnavailable
from mozaiksai.core.session import launcher, overview
from mozaiksai.core.session.model import RoutingDecision, TriggerInput
from tests import test_dashboard_actions as dashboard
from tests.test_session_launcher import _ChatSessionPersistenceAdapter
from tests.test_session_router import _make_pack, _MemoryCollection

owner, review, source = dashboard.owner, dashboard.review, dashboard.source
pytestmark = pytest.mark.asyncio


class Sessions(_MemoryCollection):
    """Existing fake plus dotted receipt updates, strict inserts and unset."""

    async def insert_one(self, doc):
        assert doc["_id"] not in self._docs
        self._docs[doc["_id"]] = deepcopy(doc)

    async def update_one(self, query, update, upsert=False):
        assert upsert is False
        doc = self._docs.get(query["_id"])
        if not doc or not self._matches(doc, query):
            return SimpleNamespace(matched_count=0)
        for op, fields in update.items():
            assert op in ("$set", "$unset")
            for path, value in fields.items():
                *parts, key = path.split(".")
                dest = doc
                for part in parts:
                    dest = dest.setdefault(part, {})
                if op == "$set":
                    dest[key] = deepcopy(value)
                else:
                    dest.pop(key, None)
        return SimpleNamespace(matched_count=1)


@pytest.fixture
async def case(review, owner, source, monkeypatch, request):
    actions, _, _, chats = review
    scope = source.scope
    router = actions._router.for_target(scope.binding.target_app_id)
    persistence = router._persistence
    args = dict(app_id=scope.host_app_id, user_id=scope.owner_user_id)
    state = await router._store.load(**args, target_app_id=scope.binding.target_app_id)
    change = review[1].return_value.change
    restart = getattr(request, "param", True)
    change.router_decision["is_full_restart"] = restart
    action = dashboard.RUN
    if not restart:
        action = "run_recommended_workflow"
        portal = next(p for p in source.manifest.app.portals if p.id == "overview")
        portal.actions[0].id = action
        recorded = change.router_decision["harness_decision"]
        recorded.update(decision_type="fallback_workflow", requires_confirmation=False)
        recorded["actions"][0].update(action_id=action, action_type="run_workflow")
        pending = state.pending_harness_decision
        pending.decision_type, pending.requires_confirmation = "fallback_workflow", False
        pending.actions[0].action_id, pending.actions[0].action_type = action, "run_workflow"
        review[1].return_value = replace(review[1].return_value, available_action_ids=frozenset([action]))
    changes = {change.id: change}

    async def read_change(*, app_id, change_request_id):
        assert app_id == scope.binding.target_app_id
        return deepcopy(changes.get(change_request_id))

    store = SimpleNamespace(get_change_request=read_change, get_build_record=AsyncMock(return_value=None))
    monkeypatch.setattr(overview, "get_build_record_store", lambda: store)
    sessions = Sessions()
    persistence._named["SessionRouterState"] = sessions
    pack = _make_pack()
    for module in (overview, launcher):
        monkeypatch.setattr(module, "load_global_pack_graph", lambda: pack)
    new_binding = scope.binding.model_copy(update={"build_id": "next"}).model_dump()
    registry = AsyncMock()
    allocations = []

    async def fields(**kwargs):
        if kwargs.get("phase") == "route":
            return {"target_app_id": scope.binding.target_app_id}
        baseline = kwargs["expected_baseline"]
        assert (baseline.build_id, baseline.artifact_version_id) == ("build", "artifact")
        assert kwargs["build_registry_id"] == scope.binding.build_registry_id
        assert kwargs["source_chat_id"] == scope.source_chat_id
        allocations.append(kwargs["chat_id"])
        active = dict(active_chat_id=kwargs["chat_id"], active_workflow_id=kwargs["workflow_name"])
        registry.return_value = dict(
            **active, app_id=scope.binding.target_app_id, chat_app_id=scope.host_app_id,
            owner_user_id=scope.owner_user_id, build_registry_id=scope.binding.build_registry_id,
            current_build_run=dict(**active, build_id="next", phase="refinement"),
        )
        return {"run_build_binding": new_binding}

    async def bind(**kwargs):
        chats[kwargs["chat_id"]].update(kwargs["fields"])

    adapter = _ChatSessionPersistenceAdapter(persistence)
    adapter._coll = persistence._coll
    adapter.persist_server_owned_session_fields = AsyncMock(side_effect=bind)
    monkeypatch.setattr(launcher, "_PERSISTENCE_MANAGER", adapter)
    hooks = SimpleNamespace(call_chat_prereqs=AsyncMock(return_value=(True, None)), call_chat_session_fields=fields)
    for module in (overview, launcher):
        monkeypatch.setattr(module, "get_platform_hooks", lambda: hooks)

    async def stage():
        await router.persist_revision_intent(
            trigger=TriggerInput(**args, trigger_source="refinement"),
            decision=RoutingDecision(
                workflow_id="DesignDocs", requested_workflow_id="DesignDocs", journey_id="build",
                context_seed={"build_mode": "revision", "change_request_id": "change", "revision_id": "revision"},
                is_full_restart=restart, lifecycle_state=overview.SessionLifecycle.STALE,
            ),
            pending_harness_decision=state.pending_harness_decision, overview_scope=scope,
        )
        choice = dashboard._selection(await actions.propose(owner, "dashboard", OverviewIntent(action_id=action)))
        return await actions.revalidate_for_claim(owner, "dashboard", choice)

    return SimpleNamespace(
        artifacts=store, pending=state.pending_harness_decision,
        changes=changes, router=router, review=await stage(), stage=stage, registry=registry, sessions=sessions, chats=chats,
        args=args, adapter=adapter, allocations=allocations, authorize=AsyncMock(return_value=True),
    )


async def answer(case, accepted=True):
    return await overview.resolve_overview(
        case.router, case.review, accepted=accepted, authorize=case.authorize, registry=case.registry,
    )


async def recover(case):
    return await overview.reconcile_overview(
        case.router, case.review.scope, case.review.decision_id, registry=case.registry,
    )


def receipt(case):
    doc = case.sessions._docs[case.review.session_id]
    return next(iter(doc["overview_receipts"].values()))


@pytest.mark.parametrize("accepted", [True, False])
async def test_no_generic_resolution_or_stale_save_even_after_release(case, accepted):
    stale = await case.router._store.load(**case.args, target_app_id=case.review.scope.binding.target_app_id)
    with pytest.raises(ValueError, match="resolved or changed"):
        await case.router.resolve_pending_harness_decision(**case.args, decision_id="change", accepted=accepted)
    with pytest.raises(ValueError):
        await case.router._store.upsert(deepcopy(stale))
    outcome = await answer(case, accepted)
    assert outcome == await recover(case)
    assert receipt(case)["phase"] == ("published" if accepted else "dismissed")
    assert case.allocations == ([outcome] if accepted else [])
    with pytest.raises(ValueError):
        await case.router._store.upsert(stale)
    with pytest.raises(ValueError):
        await case.stage()
    assert (await case.router.get_session_snapshot(**case.args))["pending_harness_decision"] is None


async def test_revision_context_reaches_existing_launcher(case, monkeypatch):
    dispatch = AsyncMock(wraps=overview.launch_prepared_workflow)
    monkeypatch.setattr(overview, "launch_prepared_workflow", dispatch)
    assert await answer(case) == case.allocations[0]
    launch = dispatch.await_args.args[0]
    assert launch.routing_decision.is_full_restart
    assert launch.routing_decision.lifecycle_state == overview.SessionLifecycle.STALE
    for key, expected in (("build_mode", "revision"), ("change_request_id", "change"), ("revision_id", "revision")):
        assert launch.routing_decision.context_seed[key] == expected


async def test_dismiss_after_registry_drift_uses_original_stamp(case, monkeypatch):
    monkeypatch.setattr(overview, "load_global_pack_graph", lambda: None)
    assert await answer(case, False) is None and receipt(case)["phase"] == "dismissed"


async def test_stale_ordinary_save_after_ordinary_resolution():
    from tests.test_session_pending_decision_cas import _pending_router

    router, store, _, _ = await _pending_router()
    stale = await store.load(app_id="host", user_id="alice", target_app_id="target-a")
    await router.resolve_pending_harness_decision(app_id="host", user_id="alice", decision_id="decision")
    with pytest.raises(ValueError):
        await store.upsert(stale)


@pytest.mark.parametrize("second", [True, False])
async def test_concurrent_answers_have_one_winner(case, second, monkeypatch):
    await race(case, second, monkeypatch)


async def race(case, second, monkeypatch):
    coll = await case.router._store._coll()
    barrier = asyncio.Barrier(2)
    original = coll.update_one

    async def competing(query, update, **kwargs):
        if query.get("overview_guard", {}).get("phase") == "pending":
            await asyncio.wait_for(barrier.wait(), timeout=5)
        return await original(query, update, **kwargs)

    monkeypatch.setattr(coll, "update_one", competing)
    results = await asyncio.gather(answer(case), answer(case, second), return_exceptions=True)
    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(errors) == 1 and isinstance(errors[0], OverviewUnavailable), results
    result = await recover(case)
    assert result in results and case.allocations == ([result] if result else [])
    assert bool(result) or not second


@pytest.mark.parametrize("stage", ["claim", "fence", "binding", "publish"])
async def test_committed_update_lost_ack_never_redrives(case, stage, monkeypatch):
    original = case.sessions.update_one

    async def lost(query, update, **kwargs):
        result = await original(query, update, **kwargs)
        if ((stage == "claim" and query.get("overview_guard", {}).get("phase") == "pending")
                or (stage == "fence" and "allocating" in update["$set"].values())
                or (stage == "binding" and any(k.endswith(".binding") for k in update["$set"]))
                or (stage == "publish" and "published" in update["$set"].values())):
            assert result.matched_count == 1
            raise ConnectionError
        return result

    monkeypatch.setattr(case.sessions, "update_one", lost)
    with pytest.raises(ConnectionError):
        await answer(case)
    saved = receipt(case)
    assert saved["phase"] == {"claim": "claimed", "fence": "not_started", "binding": "uncertain", "publish": "published"}[stage]
    if stage == "publish":
        assert await recover(case) == saved["identity"]["chat_id"]
    else:
        with pytest.raises(OverviewUnavailable):
            await recover(case)
    with pytest.raises(ValueError):
        await answer(case)
    assert len(case.allocations) == int(stage in ("binding", "publish"))
    if stage == "fence":
        assert "overview_guard" not in case.sessions._docs[case.review.session_id]
    if stage == "claim":
        with pytest.raises(overview.OverviewNotStarted):
            await overview.reconcile_overview(
                case.router, case.review.scope, case.review.decision_id, registry=case.registry, abort_unstarted=True,
            )
        assert receipt(case)["phase"] == "not_started" and not case.allocations


@pytest.mark.parametrize("changed", ["stamp", "snapshot", "decision", "cursor", "version", "permission", "dependency"])
async def test_no_side_effect_if_review_or_authority_changed(case, changed):
    row = case.sessions._docs[case.review.session_id]
    if changed == "stamp":
        del row["overview_guard"]
    if changed == "snapshot":
        case.review = replace(case.review, scope=case.review.scope.model_copy(update={"workspace_id": "other"}))
    if changed == "decision":
        row["pending_harness_decision"]["message"] = "different"
    if changed == "cursor":
        row["current_chat_id"] = "other-chat"
    if changed == "version":
        case.review = replace(case.review, session_updated_at="stale")
    if changed == "permission":
        case.authorize.return_value = False
    if changed == "dependency":
        case.chats.clear()
    before = deepcopy(row)
    with pytest.raises(ValueError):
        await answer(case)
    assert before == row and not case.allocations


async def test_recheck_after_claim_prevents_redirect(case):
    async def revoke(review):
        if case.authorize.await_count == 2:
            case.chats.clear()
        return True

    case.authorize.side_effect = revoke
    with pytest.raises(ValueError):
        await answer(case)
    assert not case.allocations and receipt(case)["phase"] == "not_started"
    assert "overview_guard" not in case.sessions._docs[case.review.session_id]
    with pytest.raises(overview.OverviewNotStarted):
        await recover(case)


async def test_launcher_preflight_denied_before_allocation(case, monkeypatch):
    hooks = launcher.get_platform_hooks()
    denied = AsyncMock(side_effect=ValueError("no owned target"))
    monkeypatch.setattr(hooks, "call_chat_session_fields", denied)
    with pytest.raises(ValueError, match="no owned target"):
        await answer(case)
    assert denied.await_count == 1 and denied.await_args.kwargs["phase"] == "route"
    assert not case.allocations and receipt(case)["phase"] == "not_started"
    assert "overview_guard" not in case.sessions._docs[case.review.session_id]
    with pytest.raises(OverviewUnavailable):
        await answer(case)
    assert denied.await_count == 1


async def test_explicit_recovery_fences_a_delayed_claim_winner(case):
    async def abandon(review):
        if case.authorize.await_count == 2:
            with pytest.raises(overview.OverviewNotStarted):
                await overview.reconcile_overview(
                    case.router, review.scope, review.decision_id, registry=case.registry, abort_unstarted=True,
                )
        return True

    case.authorize.side_effect = abandon
    with pytest.raises(OverviewUnavailable):
        await answer(case)
    assert not case.allocations and receipt(case)["phase"] == "not_started"


async def test_lost_allocation_reply_is_not_a_preflight_failure(case, monkeypatch):
    hooks = launcher.get_platform_hooks()
    original = hooks.call_chat_session_fields

    async def lost(**kwargs):
        result = await original(**kwargs)
        if kwargs.get("phase") != "route":
            raise ConnectionError
        return result

    monkeypatch.setattr(hooks, "call_chat_session_fields", lost)
    with pytest.raises(ConnectionError):
        await answer(case)
    with pytest.raises(OverviewUnavailable):
        await overview.reconcile_overview(
            case.router, case.review.scope, case.review.decision_id, registry=case.registry, abort_unstarted=True,
        )
    assert len(case.allocations) == 1 and receipt(case)["phase"] == "uncertain"
    assert "overview_guard" in case.sessions._docs[case.review.session_id]


async def test_do_not_adopt_unrelated_existing_chat(case, monkeypatch):
    async def occupy(**kwargs):
        case.chats[kwargs["chat_id"]] = {
            "_id": kwargs["chat_id"], **case.args, "workflow_name": "DesignDocs", "trigger_meta": {},
        }

    monkeypatch.setattr(case.adapter, "create_chat_session", occupy)
    with pytest.raises(ValueError, match="identity"):
        await answer(case)
    case.adapter.persist_server_owned_session_fields.assert_not_awaited()
    assert receipt(case)["phase"] == "uncertain"


@pytest.mark.parametrize("missing", ["binding", "attempt", "registry", "router", "journey"])
async def test_readback_requires_all_evidence_after_lost_reply(case, missing):
    case.registry.side_effect = ConnectionError
    with pytest.raises(ConnectionError):
        await answer(case)
    assert receipt(case)["phase"] == "uncertain"
    case.registry.side_effect = None
    chat, = case.allocations
    doc = case.chats[chat]
    row = case.sessions._docs[case.review.session_id]
    table, field = {
        "binding": (doc, "run_build_binding"), "attempt": (doc["trigger_meta"], "overview_attempt_id"),
        "registry": (case.registry.return_value["current_build_run"], "build_id"),
        "router": (row, "current_chat_id"), "journey": (doc, "journey_instance_id"),
    }[missing]
    value = table.pop(field)
    with pytest.raises(OverviewUnavailable):
        await recover(case)
    table[field] = value
    assert await recover(case) == chat == await recover(case)
    assert case.allocations == [chat] and receipt(case)["phase"] == "published"


@pytest.mark.parametrize("second", [True, False])
async def test_real_mongo_overview_competing_answers(case, second, monkeypatch):
    from motor.motor_asyncio import AsyncIOMotorClient

    uri = os.getenv("MONGO_URI")
    if not uri:
        if os.getenv("MOZAIKS_REQUIRE_REAL_MONGO"):
            pytest.fail("Real Mongo required")
        pytest.skip("MONGO_URI is not configured")
    client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=1500)
    db = client["overview_cas_" + uuid4().hex]
    try:
        await client.admin.command("ping")
        coll = db["SessionRouterState"]
        case.router._persistence._named["SessionRouterState"] = coll
        # Reread the BSON timestamps after insertion, before the actual race.
        case.review = await case.stage()
        await race(case, second, monkeypatch)
    finally:
        await client.drop_database(db.name)
        client.close()


async def propose_successor(case, pending):
    replacement = deepcopy(pending)
    replacement.decision_id = replacement.change_request_id = "second"
    replacement.revision_id = "revision2"
    replacement.trigger_payload.update(change_request_id="second", revision_id="revision2")
    case.changes["second"] = case.changes["change"].model_copy(update={"id": "second"}, deep=True)
    case.changes["second"].impact_set.workflow_sequence = "build"
    await case.router.persist_revision_intent(
        trigger=TriggerInput(**case.args, trigger_source="refinement"),
        decision=RoutingDecision(
            workflow_id="DesignDocs", requested_workflow_id="DesignDocs", journey_id="build",
            context_seed={"build_mode": "revision", "change_request_id": "second", "revision_id": "revision2"},
            is_full_restart=True, lifecycle_state=overview.SessionLifecycle.STALE,
        ),
        pending_harness_decision=replacement,
        overview_scope=case.review.scope.model_copy(update={"revision_id": "revision2"}),
    )


async def test_published_launch_cannot_be_displaced_before_completion(case):
    original = await case.router._store.load(**case.args, target_app_id=case.review.scope.binding.target_app_id)
    chat = await answer(case)
    assert receipt(case)["phase"] == "published"
    with pytest.raises(ValueError):
        await propose_successor(case, original.pending_harness_decision)
    assert await recover(case) == chat
    assert case.allocations == [chat]


@pytest.mark.parametrize("case", [False, True], indirect=True)
async def test_saved_target_has_reviewed_retry_provenance(case):
    chat = await answer(case)
    assert case.chats[chat]["change_request_id"] == "change" and case.chats[chat]["revision_id"] == "revision"
    meta = case.chats[chat]["trigger_meta"]
    for field, value in {"build_record_id": "artifact", "build_family": "app_bundle",
                         "change_class": "core", "workflow_sequence": "build"}.items():
        assert meta.get(field) == value
    assert "retry_of_chat_id" not in meta


async def finish(case, chat, finished, finish_once, **changes):
    kwargs = dict(scope=case.review.scope, decision_id="change", version=case.review.projection.version, chat_id=chat,
                  registry=case.registry, finished=finished, finish_once=finish_once)
    return await overview.finish_overview(case.router, **{**kwargs, **changes})


async def test_two_reconcilers_release_one_attempt_and_preserve_original_impact(case):
    state = await case.router._store.load(**case.args, target_app_id=case.review.scope.binding.target_app_id)
    target = await answer(case)
    barrier = asyncio.Barrier(2)
    effects = {}
    lifecycle = case.sessions._docs[case.review.session_id]
    assert lifecycle["overview_guard"]["phase"] == "finalizing"

    async def verified(proof):
        return effects.get(proof.attempt_id) == proof

    async def commit(proof):
        await asyncio.wait_for(barrier.wait(), timeout=5)
        assert proof.scope == case.review.scope
        assert proof.chat_id == target and proof.decision_id == "change"
        assert proof.binding.build_id == "next" and proof.scope.binding.build_id == "build"
        assert proof.identity["original"]["impact_set"]["workflow_sequence"] == "build"
        assert proof.identity["original"]["affected_refs"] == {"app_bundle": "artifact"}
        proof.identity["original"]["affected_refs"].clear()
        assert proof.identity["original"]["affected_refs"] == {"app_bundle": "artifact"}
        # Represents the durable host writer's unique key, not a distributed lock.
        return effects.setdefault(proof.attempt_id, proof) == proof

    case.changes["change"].impact_set.workflow_sequence = "later"
    assert await asyncio.gather(*(finish(case, target, verified, commit) for _ in range(2))) == [target, target]
    assert len(effects) == 1 and case.allocations == [target]
    assert receipt(case)["completed"] and "overview_guard" not in lifecycle
    await propose_successor(case, state.pending_harness_decision)
    before = deepcopy(lifecycle)
    with pytest.raises(OverviewUnavailable):
        await finish(case, target, verified, commit)
    assert lifecycle == before and len(effects) == 1


@pytest.mark.parametrize("loss", ["host", "release"])
async def test_lost_completion_ack_only_reads_durable_result(case, monkeypatch, loss):
    target = await answer(case)
    effects = []
    original = case.sessions.update_one

    async def lose(query, update, **kwargs):
        result = await original(query, update, **kwargs)
        if loss == "release" and "$unset" in update:
            assert result.matched_count == 1
            raise ConnectionError
        return result

    async def commit(proof):
        effects.append(proof)
        if loss == "host":
            raise ConnectionError
        return True

    async def verified(proof):
        return effects == [proof]

    monkeypatch.setattr(case.sessions, "update_one", lose)
    with pytest.raises(ConnectionError):
        await finish(case, target, verified, commit)
    assert ("overview_guard" in case.sessions._docs[case.review.session_id]) == (loss == "host")
    assert await finish(case, target, verified, commit) == target
    assert len(effects) == 1 and case.allocations == [target] and receipt(case)["completed"]


@pytest.mark.parametrize("failure", ["owner", "workspace", "source", "version", "target", "receipt", "unknown", "moved", "moved_before_write"])
async def test_completion_denies_stale_or_unverified_evidence(case, failure):
    chat = await answer(case)
    changes = {}
    if failure in ("owner", "workspace", "source"):
        field = {"owner": "owner_user_id", "workspace": "workspace_id", "source": "source_chat_id"}[failure]
        changes["scope"] = case.review.scope.model_copy(update={field: "other"})
    if failure == "version":
        changes["version"] = "0" * 64
    if failure == "target":
        chat = case.review.scope.source_chat_id
    if failure == "receipt":
        case.chats[chat]["trigger_meta"]["change_class"] = "other"

    async def verify(proof):
        if failure in ("moved", "moved_before_write"):
            case.registry.return_value["current_build_run"]["build_id"] = "other"
            return failure == "moved"
        return None

    writer = AsyncMock()
    with pytest.raises(OverviewUnavailable):
        await finish(case, chat, verify, writer, **changes)
    writer.assert_not_awaited()
    assert case.sessions._docs[case.review.session_id]["overview_guard"]["phase"] == "finalizing"
    assert not receipt(case).get("completed") and len(case.allocations) == 1


@pytest.mark.parametrize("drift", ["impact", "owner", "route", "baseline"])
async def test_change_reloaded_before_allocation(case, drift):
    change = case.changes["change"]
    if drift == "impact":
        change.impact_set.affected_declarative_families = ["concept"]
    if drift == "owner":
        change.created_by_user_id = "other"
    if drift == "route":
        change.router_decision["workflow_id"] = "other"
    if drift == "baseline":
        change.build_record_id = "other"
    with pytest.raises(OverviewUnavailable):
        await answer(case)
    assert not case.allocations and receipt(case)["phase"] == "not_started"


async def test_explicit_abort_never_releases_published_work(case):
    await answer(case)
    before = deepcopy(case.sessions._docs)
    with pytest.raises(OverviewUnavailable):
        await overview.reconcile_overview(
            case.router, case.review.scope, "change", registry=case.registry, abort_unstarted=True,
        )
    assert before == case.sessions._docs


@pytest.mark.parametrize("field", ["change_request_id", "revision_id", "action_id"])
async def test_missing_or_swapped_saved_identity_blocks_completion(case, field):
    chat = await answer(case)
    target = case.chats[chat]
    if field == "action_id":
        target["trigger_meta"][field] = "other"
    elif field == "revision_id":
        target.pop(field, None)
    else:
        target[field] = "other"
    writer = AsyncMock(return_value=True)
    with pytest.raises(OverviewUnavailable):
        await finish(case, chat, AsyncMock(side_effect=[False, True]), writer)
    writer.assert_not_awaited()
    assert case.sessions._docs[case.review.session_id]["overview_guard"]["phase"] == "finalizing"


@pytest.mark.parametrize("problem", ["missing", "stale", "foreign", "moved", "valid"])
async def test_impact_uses_only_pinned_build_inputs(case, problem):
    case.sessions._docs.clear()
    change = case.changes["change"]
    change.impact_set.affected_declarative_families = ["concept", "app_bundle"]
    pinned = {"canonical_inputs_version": {"concept": "original"}}
    case.pending.trigger_payload["refinement_request"]["extra"] = deepcopy(pinned)
    change.refinement_request.extra = deepcopy(pinned)
    baseline = SimpleNamespace(
        id="artifact", app_id=change.app_id, build_family="app_bundle", build_key="app_bundle",
        commit_metadata=SimpleNamespace(author_user_id="alice", metadata={
            "build_registry_id": "registry", "target_app_id": change.app_id,
        }),
        canonical_inputs_version={"concept": "original"},
    )
    case.artifacts.get_build_record.return_value = baseline
    if problem == "missing":
        baseline.canonical_inputs_version.clear()
    if problem == "stale":
        baseline.canonical_inputs_version["concept"] = "stale"
    if problem == "foreign":
        baseline.commit_metadata.metadata["build_registry_id"] = "other"
    if problem in ("missing", "stale", "foreign"):
        with pytest.raises(OverviewUnavailable):
            await case.stage()
        assert not case.allocations
        return
    case.review = await case.stage()
    if problem == "moved":
        baseline.canonical_inputs_version.clear()
        with pytest.raises(OverviewUnavailable):
            await answer(case)
        assert not case.allocations
        return
    chat = await answer(case)
    baseline.canonical_inputs_version["concept"] = "newer"
    case.artifacts.get_build_record.reset_mock()
    assert await recover(case) == chat
    assert receipt(case)["identity"]["original"]["affected_refs"] == {"concept": "original", "app_bundle": "artifact"}
    case.artifacts.get_build_record.assert_not_awaited()


@pytest.mark.parametrize("path", ["dismiss", "abort", "preflight"])
async def test_unallocated_review_preserves_the_accepted_revision(case, path, monkeypatch):
    from datetime import UTC, datetime

    sid = case.review.session_id
    prior = {
        "active_revision_id": "accepted-revision", "active_change_request_id": "accepted-change",
        "current_chat_id": "original-chat", "current_workflow_id": "AppGenerator",
        "lifecycle_state": "completed", "sequence_status": "completed",
        "stale_layers": {"theme": "already_stale"}, "artifact_version_refs": {"app_bundle": "artifact-1"},
    }
    case.sessions._docs[sid] = {
        "_id": sid, **case.args, "target_app_id": case.review.scope.binding.target_app_id,
        "updated_at": datetime.now(UTC), "pending_transition_id": None,
        "pending_harness_decision": None, **deepcopy(prior),
    }
    case.review = await case.stage()
    if path == "abort":
        await overview._claim(case.router, case.review, True)
        with pytest.raises(overview.OverviewNotStarted):
            await overview.reconcile_overview(
                case.router, case.review.scope, case.review.decision_id, registry=case.registry, abort_unstarted=True,
            )
    elif path == "preflight":
        monkeypatch.setattr(launcher.get_platform_hooks(), "call_chat_session_fields", AsyncMock(side_effect=ValueError))
        with pytest.raises(ValueError):
            await answer(case)
    else:
        await answer(case, accepted=False)
    with pytest.raises(OverviewUnavailable):
        await answer(case)
    assert not case.allocations
    row = case.sessions._docs[sid]
    assert {key: row[key] for key in prior} == prior
    assert "overview_guard" not in row and row["pending_harness_decision"] is None
    assert receipt(case)["phase"] == ("dismissed" if path == "dismiss" else "not_started")
    restored = await case.router._store.load(**case.args, target_app_id=case.review.scope.binding.target_app_id)
    assert restored.active_revision_id == prior["active_revision_id"]
    assert restored.active_change_request_id == prior["active_change_request_id"]
    assert restored.stale_layers == prior["stale_layers"]
    assert restored.artifact_version_refs == prior["artifact_version_refs"]
    assert restored.sequence_status.value == restored.lifecycle_state.value == "completed"
