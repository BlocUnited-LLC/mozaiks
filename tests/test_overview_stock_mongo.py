"""Optional replica-set proof from actual Factory exports through Studio's completion transaction.

The advisor, registry and next-build allocation are scripted as in test_studio_overview_mongo.
Nothing rewrites exported IDs, metadata, statuses or input references.
"""

import os
from dataclasses import replace
from uuid import uuid4

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

from mozaiksai.core.dashboard.actions import OverviewIntent, OverviewSelection
from mozaiksai.hosts.overview_artifacts import applicable_families, rebuild_evidence
from mozaiksai.hosts.studio import _baseline_state
from tests import test_studio_overview_handoff as studio
from tests import test_studio_overview_mongo as mongo
from tests.test_overview_stock_exports import stock, verify

bridge, case, owner, source, review = mongo.bridge, mongo.case, mongo.owner, mongo.source, mongo.review


@pytest.fixture
async def stock_db():
    uri = os.environ.get("MOZAIKS_OVERVIEW_REPLICA_URI")
    if not uri:
        pytest.skip("Needs a disposable local replica set")
    client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=2500)
    db = client["overview_stock_" + uuid4().hex]
    try:
        assert (await client.admin.command("hello")).get("setName")
        yield db
    finally:
        await client.drop_database(db.name)
        client.close()


@pytest.mark.asyncio
async def test_absence_recorded_only_without_a_capture(stock_db, monkeypatch):
    args = dict(app="target", build="build", registry="registry", user="owner", theme=False, database=stock_db)
    app, rows = await stock(monkeypatch, **args)
    proof = await verify(app, rows)
    assert proof.absent == ("theme_capture",) and len(proof.refs) == 5
    await stock_db.producer_ThemeCaptures.insert_one({"app_id": "target", "artifact_version_id": None})
    with pytest.raises(ValueError, match="ambiguous theme"):
        await stock(monkeypatch, **args)


async def _prepare(bridge, db, monkeypatch, *, theme=True, stage=True):
    scope, change = bridge.source.scope, bridge.source.change
    binding = scope.binding
    bundle, records = await stock(
        monkeypatch, app=binding.target_app_id, build=binding.build_id,
        registry=binding.build_registry_id, user=scope.owner_user_id, database=db, theme=theme,
    )
    _, others = await stock(
        monkeypatch, app="same-owner-second-app", build="other-build",
        registry="other-registry", user=scope.owner_user_id, database=db,
    )
    assert records.keys().isdisjoint(others) and others
    assert all(r.app_id == "same-owner-second-app" and r.commit_metadata.author_user_id == scope.owner_user_id
               for r in others.values())
    assert bundle.source_chat_id == scope.source_chat_id
    refs = {**bundle.canonical_inputs_version, "app_bundle": bundle.id}
    assert set(refs) == set(bridge.host.check_harness()) - (set() if theme else {"theme_capture"})
    assert all(records[key].build_family == family for family, key in refs.items())
    from factory_app.workflows._shared.rebuild_provenance import verify_rebuild_inputs

    async def load(*, app_id, build_record_id):
        assert app_id == bundle.app_id
        return records[build_record_id]

    assert dict((await verify_rebuild_inputs(
        binding=binding.model_copy(update={"phase": "genesis"}), owner=scope.owner_user_id,
        source_chat_id=scope.source_chat_id, artifact_version_id=bundle.id, load=load,
    )).refs) == refs
    bridge.records = {**records, **others}
    binding = binding.model_copy(update={"phase": bundle.commit_metadata.metadata["phase"]})
    scope = scope.model_copy(update={"artifact_version_id": bundle.id, "binding": binding})
    bridge.case.chats[scope.source_chat_id]["run_build_binding"] = binding.model_dump()
    change.build_record_id = change.refinement_request.build_record_id = bundle.id
    change.refinement_request.extra["canonical_inputs_version"] = bundle.canonical_inputs_version.copy()
    change.router_decision["baseline_state"] = _baseline_state(bundle)
    evidence = await rebuild_evidence(scope, load)
    change.router_decision["overview_inputs"] = evidence
    change.impact_set.affected_declarative_families = applicable_families(bridge.host.check_harness(), evidence)
    bridge.source = replace(bridge.source, scope=scope, baseline_state=_baseline_state(bundle))
    await mongo.provision(bridge, db)

    studio.bind_allocation(bridge, monkeypatch)
    if not stage:
        return refs, None
    turn = bridge.admission()
    payload = {**turn.pending.trigger_payload, "refinement_request": change.refinement_request.model_dump(mode="json")}
    await bridge.handoff.propose(
        OverviewIntent(action_id="confirm_recommended_workflow"), decision=turn.decision,
        overview_turn=studio.committed_turn(), subject=lambda: bridge.owner,
        trigger=replace(turn.trigger, trigger_payload=payload), pending=replace(turn.pending, trigger_payload=payload),
    )
    view = await bridge.handoff.read()
    assert view["state"] == "pending" and not bridge.case.allocations
    return refs, OverviewSelection(action_id=view["action_id"], version=view["version"])


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", [False, True])
async def test_stock_mid_invalidation_rolls_back_then_reconciles_once(stock_db, bridge, monkeypatch, theme):
    db = stock_db
    refs, choice = await _prepare(bridge, db, monkeypatch, theme=theme)

    async def snapshot():
        return {row["_id"]: row async for row in db.ArtifactVersions.find({})}

    before = await snapshot()
    change = await db.ChangeRequests.find_one({"_id": "change"})
    assert "overview_completion" not in change["router_decision"]
    completed_writes = []
    collection = type(db.ArtifactVersions)
    update_one = collection.update_one

    async def interrupt(coll, query, update, **kwargs):
        result = await update_one(coll, query, update, **kwargs)
        if (coll.full_name == db.ArtifactVersions.full_name
                and update.get("$set", {}).get("lifecycle_status") == "stale"):
            assert kwargs["session"].in_transaction and result.modified_count == 1
            completed_writes.append(query["_id"])
            if len(completed_writes) == 2:
                raise RuntimeError("interrupted after two real writes")
        return result

    with monkeypatch.context() as fault:
        fault.setattr(collection, "update_one", interrupt)
        with pytest.raises(RuntimeError, match="interrupted after two real writes"):
            await bridge.handoff.answer(choice, accepted=True)
    proof, = bridge.proofs
    assert proof.identity["original"]["affected_refs"] == refs
    assert len(set(completed_writes)) == 2 and set(completed_writes) < set(refs.values())
    assert await snapshot() == before
    assert await db.ChangeRequests.find_one({"_id": "change"}) == change
    assert (await db.SessionRouterState.find_one({}))["overview_guard"] == {
        "phase": "finalizing", "attempt_id": proof.attempt_id,
    }
    for coll in (db.AppRegistryRecords, db.ChatSessions, db.SessionRouterState):
        assert not await coll.count_documents({"_overview_fence": {"$exists": True}})

    result = await bridge.handoff.reconcile(choice)
    after = await snapshot()
    assert result == {"state": "launched", "chat_id": proof.chat_id, "workflow_id": "ValueEngine"}
    assert after.keys() == before.keys()
    assert {key for key in before if before[key] != after[key]} == set(refs.values())
    for key in refs.values():
        assert after[key]["lifecycle_status"] == "stale"
        assert after[key]["invalidation_reason"] == "change_request:change"
    committed = await db.ChangeRequests.find_one({"_id": "change"})
    assert committed["router_decision"]["overview_completion"]["attempt_id"] == proof.attempt_id
    assert "overview_guard" not in await db.SessionRouterState.find_one({})
    assert await bridge.handoff.reconcile(choice) == result
    assert bridge.case.allocations == [proof.chat_id]
    assert await snapshot() == after
    assert await db.ChangeRequests.find_one({"_id": "change"}) == committed
