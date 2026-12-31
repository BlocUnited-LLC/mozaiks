"""Disposable replica-set proof for Studio's exact-attempt completion boundary."""

import asyncio
import os
from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

from mozaiksai.core.artifacts.models import BuildRecord, ChangeRequestDoc
from mozaiksai.core.dashboard.actions import OverviewSelection, OverviewUnavailable
from mozaiksai.hosts.overview_artifacts import OverviewArtifacts
from tests import test_studio_overview_handoff as studio

bridge, case, owner, source, review = studio.bridge, studio.case, studio.owner, studio.source, studio.review
pytestmark = pytest.mark.asyncio


async def provision(bridge, db):
    """Only the model, change preparation, and allocation are scripted."""
    c = bridge.case
    c.router._persistence._named["SessionRouterState"] = db.SessionRouterState
    record = bridge.records[bridge.source.scope.artifact_version_id].model_dump(by_alias=True)
    await db.ArtifactVersions.insert_many([
        *(item.model_dump(by_alias=True) for item in bridge.records.values()),
        dict(record, _id="unrelated", app_id="another-target"), dict(record, _id="later", version_number=2),
    ])

    async def load(*, app_id, build_record_id):
        doc = await db.ArtifactVersions.find_one({"app_id": app_id, "_id": build_record_id})
        return BuildRecord.model_validate(doc) if doc else None

    c.artifacts.get_build_record.side_effect = load
    change = bridge.source.change
    await db.ChangeRequests.insert_one(change.model_dump(by_alias=True))
    stored = ChangeRequestDoc.model_validate(await db.ChangeRequests.find_one({"_id": "change"}))
    c.changes["change"] = stored
    bridge.source = replace(bridge.source, change=stored)
    bridge.host.source.return_value = bridge.source
    effects = OverviewArtifacts(db)
    bridge.effects = effects
    bridge.proofs = []

    async def materialize(proof):
        # Mirror the scripted launcher's resulting registration and chat documents once.
        if not bridge.proofs:
            reg = deepcopy(c.registry.return_value)
            reg.update(_id=reg.pop("build_registry_id"), lifecycle_state="building")
            reg["current_build_run"]["status"] = "building"
            await db.AppRegistryRecords.insert_one(reg)
            for chat in ("advisor", "original-chat", proof.chat_id):
                await db.ChatSessions.insert_one(deepcopy(c.chats[chat]))
        bridge.proofs.append(proof)
        return await effects.finish_once(proof)

    bridge.host = replace(bridge.host, load_artifact=load, finished=effects.finished, finish_once=materialize)
    bridge.handoff = replace(bridge.handoff, host=bridge.host)
    return bridge


@pytest.fixture
async def durable(bridge):
    if not os.environ.get("MOZAIKS_OVERVIEW_REPLICA_URI"):
        pytest.skip("Needs a disposable local replica set")
    client = AsyncIOMotorClient(os.environ["MOZAIKS_OVERVIEW_REPLICA_URI"], serverSelectionTimeoutMS=2500)
    db = client["overview_finish_" + uuid4().hex]
    try:
        assert (await client.admin.command("hello")).get("setName")
        await provision(bridge, db)
        await bridge.stage()
        view = await bridge.handoff.read()
        yield db, bridge, OverviewSelection(action_id=view["action_id"], version=view["version"])
    finally:
        await client.drop_database(db.name)
        client.close()


async def test_committed_effect_lost_reply_recreate_service_and_compete(durable, monkeypatch):
    db, b, choice = durable
    actual = b.effects.finish_once

    async def lose_ack(proof):
        assert await actual(proof)
        raise TimeoutError

    monkeypatch.setattr(b.effects, "finish_once", lose_ack)
    with pytest.raises(TimeoutError):
        await b.handoff.answer(choice, accepted=True)
    state = await db.SessionRouterState.find_one({})
    assert state["overview_guard"] == {"phase": "finalizing", "attempt_id": b.proofs[0].attempt_id}
    committed = await db.ArtifactVersions.find_one({"_id": b.source.scope.artifact_version_id})
    assert committed["lifecycle_status"] == "stale" and committed["invalidation_reason"] == "change_request:change"
    fresh = OverviewArtifacts(db)
    resume = replace(b.handoff, host=replace(b.host, finished=fresh.finished, finish_once=fresh.finish_once))
    results = await asyncio.gather(*(resume.reconcile(choice) for _ in range(2)), return_exceptions=True)
    launched = await resume.reconcile(choice)
    assert launched in results and launched["chat_id"] == b.case.allocations[0]
    assert len(b.case.allocations) == 1
    assert await db.ArtifactVersions.find_one({"_id": b.source.scope.artifact_version_id}) == committed
    assert await db.ArtifactVersions.count_documents({"_id": {"$in": ["unrelated", "later"]},
                                                       "lifecycle_status": {"$in": ["current", "draft"]}}) == 2
    assert await db.ArtifactVersions.count_documents({
        "lifecycle_status": "stale", "invalidation_reason": "change_request:change", "updated_at": committed["updated_at"],
    }) == 6
    assert "overview_guard" not in await db.SessionRouterState.find_one({})
    route = ChangeRequestDoc.model_validate(await db.ChangeRequests.find_one({})).router_decision
    assert route["execution_mode"] == "workflow" and route["is_full_restart"] is True
    assert route["workflow_sequence"] == "full_rebuild" and route["requested_workflow_id"] == "ValueEngine"
    assert route["overview_completion"]["attempt_id"] == b.proofs[0].attempt_id
    meta = (await db.ChatSessions.find_one({"_id": launched["chat_id"]}))["trigger_meta"]
    assert all(meta[k] == v for k, v in b.proofs[0].identity["original"]["retry"].items())


@pytest.mark.parametrize("row,field", [
    ("SessionRouterState", "overview_guard.attempt_id"),
    ("AppRegistryRecords", "current_build_run.build_id"),
    ("ChangeRequests", "raw_user_request"),
    ("ChatSessions", "trigger_meta.overview_attempt_id"),
    ("ArtifactVersions", "commit_metadata.metadata.build_registry_id"),
    ("ArtifactVersions", "invalidation_reason"),
    ("ArtifactVersions", "commit_metadata.metadata.rebuild_inputs.sha256"),
])
async def test_exact_completion_cannot_commit_after_replacement(durable, monkeypatch, row, field):
    db, b, choice = durable
    actual = b.effects.finish_once

    async def race(proof):
        query = {"ChatSessions": {"_id": proof.chat_id}, "ArtifactVersions": {"_id": b.source.scope.artifact_version_id}}.get(row, {})
        if field == "invalidation_reason":
            query = {"_id": proof.identity["original"]["affected_refs"]["workflow_bundle"]}
        assert (await db[row].update_one(query, {"$set": {field: "replacement"}})).matched_count == 1
        return await actual(proof)

    monkeypatch.setattr(b.effects, "finish_once", race)
    with pytest.raises(OverviewUnavailable):
        await b.handoff.answer(choice, accepted=True)
    assert len(b.case.allocations) == 1
    assert await db.ArtifactVersions.count_documents({"lifecycle_status": {"$in": ["current", "draft"]}}) == 8
    assert not await db.ChangeRequests.count_documents({"router_decision.overview_completion": {"$exists": True}})
    assert (await db.SessionRouterState.find_one({}))["overview_guard"]["phase"] == "finalizing"


async def test_two_first_finishers_only_one_mutation(durable, monkeypatch):
    from pymongo.errors import OperationFailure

    db, b, choice = durable
    finish = b.effects.finish_once

    async def compete(proof):
        outcomes = await asyncio.gather(finish(proof), finish(proof), return_exceptions=True)
        assert True in outcomes
        for outcome in outcomes:
            if outcome is not True:
                assert isinstance(outcome, OperationFailure) and outcome.has_error_label("TransientTransactionError")
        return True

    monkeypatch.setattr(b.effects, "finish_once", compete)
    launched = await b.handoff.answer(choice, accepted=True)
    assert launched["chat_id"] == b.case.allocations[0] and len(b.case.allocations) == 1
    first = await db.ArtifactVersions.find_one({"_id": b.source.scope.artifact_version_id})
    assert first["lifecycle_status"] == "stale"
    assert await finish(b.proofs[0]) is True
    assert await db.ArtifactVersions.find_one({"_id": b.source.scope.artifact_version_id}) == first
    await db.ChangeRequests.update_one({"_id": "change"}, {"$set": {"raw_user_request": "replaced"}})
    with pytest.raises(OverviewUnavailable):
        await b.handoff.reconcile(choice)
