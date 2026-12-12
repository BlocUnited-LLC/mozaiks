"""Real-Mongo registry CAS proofs; no workflow or artifact validation is simulated.

Opt in with MOZAIKS_SETTINGS_RECOVERY_TEST_MONGO_URI. Required real-Mongo CI
may instead supply its explicit MONGO_URI. There is no default connection.
Every fixture claims and verifies its own UUID database and collection before
injecting that collection into one repository instance. Only that owned
namespace is removed; a safe namespace receipt survives in pytest's tmp_path.
"""
from __future__ import annotations

import asyncio
import json
import os
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from motor.motor_asyncio import AsyncIOMotorClient

pytestmark = pytest.mark.asyncio

_URI_ENV = "MOZAIKS_SETTINGS_RECOVERY_TEST_MONGO_URI"



def _test_uri():
    required = os.getenv("MOZAIKS_REQUIRE_REAL_MONGO") == "1"
    uri = os.getenv(_URI_ENV)
    source = _URI_ENV
    if not uri and required:
        uri, source = os.getenv("MONGO_URI"), "MONGO_URI (required test service)"
    if not uri:
        if required:
            pytest.fail("Settings recovery CAS requires an explicit local test Mongo URI")
        pytest.skip(f"Set {_URI_ENV} to run isolated settings recovery CAS proofs")
    try:
        parsed = urlsplit(uri)
        valid = (
            parsed.scheme == "mongodb" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            and parsed.port is not None and parsed.port > 0
            and parsed.username is None and parsed.password is None
            and "," not in parsed.netloc and not parsed.fragment
            and (not parsed.query or parse_qsl(parsed.query) == [("directConnection", "true")])
        )
    except ValueError:
        valid = False
    if not valid:
        pytest.fail("Settings recovery CAS refuses a non-local or implicit-port Mongo destination")
    return uri, {"source": source, "host": parsed.hostname, "port": parsed.port}


@pytest_asyncio.fixture
async def recovery_registry(tmp_path, monkeypatch):
    uri, endpoint = _test_uri()
    database_uuid, collection_uuid = uuid4().hex, uuid4().hex
    database_name = f"settings_recovery_cas_{database_uuid}"
    collection_name = f"AppRegistryRecords_{collection_uuid}"
    marker = {
        "_id": f"namespace_claim_{collection_uuid}",
        "app_id": f"proof_{collection_uuid}",
        "owner_user_id": f"proof_{database_uuid}",
        "fixture": "settings_recovery_cas", "database": database_name, "collection": collection_name,
    }
    receipt = {
        "scope": "Registry-only CAS, no workflow/provider/artifact execution",
        "endpoint": endpoint, "database": database_name, "collection": collection_name,
        "database_uuid": database_uuid, "collection_uuid": collection_uuid,
        "namespace_claimed": False, "cleanup_confirmed": False,
    }
    receipt_path = tmp_path / "settings-recovery-cas-namespace.json"
    mongo = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=1500, connectTimeoutMS=1000)
    collection = mongo[database_name][collection_name]
    claimed = False
    try:
        try:
            existing = await collection.find_one({})
        except Exception:
            if os.getenv("MOZAIKS_REQUIRE_REAL_MONGO") == "1":
                pytest.fail("The explicit settings recovery test Mongo service is unavailable")
            pytest.skip("The explicit settings recovery test Mongo service is unavailable")
        assert existing is None, "Refuse to claim a pre-existing populated UUID collection"
        inserted = await collection.insert_one(marker)
        assert inserted.acknowledged is True
        assert await collection.find_one({"_id": marker["_id"]}) == marker
        claimed = True
        receipt["namespace_claimed"] = True
        receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")

        from factory_app.app.modules.app_registry.backend.repo import AppRegistryRepo
        from factory_app.app.modules.app_registry.backend.service import AppRegistryService
        from mozaiksai.core.session.build_binding import ExpectedBuildBaseline

        repo = AppRegistryRepo.__new__(AppRegistryRepo)

        async def owned_collection():
            assert collection.database.name == database_name and collection.name == collection_name
            return collection

        monkeypatch.setattr(repo, "_collection", owned_collection)
        service = AppRegistryService(repo=repo)
        owner, host = f"owner_{database_uuid}", f"factory_{database_uuid}"
        source_build, source_artifact = f"source_{collection_uuid}", "av_" + uuid4().hex[:24]
        source_path = f"owned-fixture/{collection_uuid}/original.zip"
        original = (await service.create_app_record(
            owner_user_id=owner, name="Recovery CAS app", app_id=f"target_{database_uuid}",
            chat_app_id=host, status="review",
            current_build_run={"build_id": source_build, "phase": "genesis", "workflow_sequence": "build"},
        ))["app"]
        original = (await service.update_build_status(
            owner_user_id=owner, build_registry_id=original["build_registry_id"], status="review",
            artifact_version_id=source_artifact, bundle_path=source_path, expected_build_id=source_build,
        ))["app"]
        binding = await service.begin_refinement_run(
            owner_user_id=owner, app_id=host, build_registry_id=original["build_registry_id"],
            workflow_name="ThemeCapture", chat_id=f"failed_{collection_uuid}",
            expected_baseline=ExpectedBuildBaseline(build_id=source_build, artifact_version_id=source_artifact),
        )
        failed = await service.update_build_status(
            owner_user_id=owner, build_registry_id=original["build_registry_id"], status="needs_revision",
            expected_build_id=binding.build_id, workflow_sequence="app_theme_revision",
        )
        assert failed["success"] is True
        assert failed["app"]["current_build_run"].get("artifact_version_id") is None
        yield SimpleNamespace(
            service=service, collection=collection, owner=owner, original=original,
            refinement_build_id=binding.build_id, registry_id=original["build_registry_id"], marker=marker,
        )
    finally:
        try:
            if claimed:
                # Never drop a namespace whose identity or claim no longer matches.
                assert UUID(database_uuid).hex == database_uuid and UUID(collection_uuid).hex == collection_uuid
                assert database_name == "settings_recovery_cas_" + database_uuid
                assert collection_name == "AppRegistryRecords_" + collection_uuid
                assert collection.database.name == database_name and collection.name == collection_name
                assert await collection.find_one({"_id": marker["_id"]}) == marker
                await mongo.drop_database(database_name)
                receipt["cleanup_confirmed"] = True
        finally:
            mongo.close()
            receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")


async def _snapshot(world):
    return (await world.service.get_app_record(
        owner_user_id=world.owner, build_registry_id=world.registry_id,
    ))["app"]


def _restore_args(world, snapshot):
    original = world.original
    return {
        "owner_user_id": world.owner, "build_registry_id": world.registry_id,
        "status": original["lifecycle_state"], "current_build_run": deepcopy(original["current_build_run"]),
        "artifact_version_id": original["current_build_run"]["artifact_version_id"],
        "bundle_path": original["current_build_run"]["bundle_path"],
        "expected_state": deepcopy(snapshot),
    }


@pytest.mark.parametrize("explicit_null", [False, True], ids=["missing-artifact", "null-artifact"])
async def test_snapshot_restore_returns_original_build_and_preserves_failed_history(recovery_registry, explicit_null):
    world = recovery_registry
    if explicit_null:
        await world.collection.update_one(
            {"_id": world.registry_id}, {"$set": {"current_build_run.artifact_version_id": None}},
        )
    snapshot = await _snapshot(world)
    before = deepcopy(snapshot)
    failed_run = next(run for run in snapshot["build_runs"] if run["build_id"] == world.refinement_build_id)
    result = await world.service.update_build_status(**_restore_args(world, snapshot))
    assert result["success"] is True
    restored = result["app"]
    original_run = world.original["current_build_run"]
    for key in ("build_id", "phase", "workflow_sequence", "artifact_version_id", "bundle_path", "status"):
        assert restored["current_build_run"][key] == original_run[key]
    for key in ("active_chat_id", "active_workflow_id"):
        assert restored.get(key) == world.original.get(key)
        assert restored["current_build_run"].get(key) == original_run.get(key)
    assert next(run for run in restored["build_runs"] if run["build_id"] == world.refinement_build_id) == failed_run
    assert snapshot == before, "The trusted caller snapshot must not be mutated"
    assert await world.collection.count_documents({}) == 2


@pytest.mark.parametrize("change", [
    "stage-from-missing", "stage-from-null", "newer-refinement", "host", "target", "owner",
    "top-chat", "run-chat", "top-workflow", "run-workflow", "phase", "lifecycle", "run-status", "timestamp",
])
async def test_snapshot_loses_to_any_intervening_scope_or_cursor_change(recovery_registry, change):
    world = recovery_registry
    if change == "stage-from-null":
        await world.collection.update_one(
            {"_id": world.registry_id}, {"$set": {"current_build_run.artifact_version_id": None}},
        )
    snapshot = await _snapshot(world)
    changes = {
        "stage-from-missing": {"current_build_run.artifact_version_id": "av_" + "a" * 24},
        "stage-from-null": {"current_build_run.artifact_version_id": "av_" + "a" * 24},
        "newer-refinement": {"current_build_run.build_id": "newer_refinement"},
        "host": {"chat_app_id": "another_host"},
        "target": {"app_id": "another_target"},
        "owner": {"owner_user_id": "another_owner"},
        "top-chat": {"active_chat_id": "another_chat"},
        "run-chat": {"current_build_run.active_chat_id": "another_chat"},
        "top-workflow": {"active_workflow_id": "AnotherWorkflow"},
        "run-workflow": {"current_build_run.active_workflow_id": "AnotherWorkflow"},
        "phase": {"current_build_run.phase": "genesis"},
        "lifecycle": {"lifecycle_state": "review"},
        "run-status": {"current_build_run.status": "review"},
    }
    if change == "timestamp":
        current = await world.collection.find_one({"_id": world.registry_id})
        mutation = {"updated_at": current["updated_at"] + timedelta(milliseconds=1)}
    else:
        # Deliberately leave updated_at unchanged: field fences must stand alone.
        mutation = changes[change]
    await world.collection.update_one({"_id": world.registry_id}, {"$set": mutation})
    before = await world.collection.find_one({"_id": world.registry_id})
    result = await world.service.update_build_status(**_restore_args(world, snapshot))
    assert result["success"] is False
    assert await world.collection.find_one({"_id": world.registry_id}) == before
    assert await world.collection.count_documents({}) == 2


async def test_two_competing_snapshot_restores_have_exactly_one_winner(recovery_registry):
    world = recovery_registry
    snapshot = await _snapshot(world)
    outcomes = await asyncio.gather(
        world.service.update_build_status(**_restore_args(world, snapshot)),
        world.service.update_build_status(**_restore_args(world, snapshot)),
    )
    assert sum(result["success"] for result in outcomes) == 1
    final = await _snapshot(world)
    assert final["current_build_run"]["build_id"] == world.original["current_build_run"]["build_id"]
    assert final["current_build_run"]["artifact_version_id"] == world.original["current_build_run"]["artifact_version_id"]
    assert any(run["build_id"] == world.refinement_build_id for run in final["build_runs"])
    assert await world.collection.count_documents({}) == 2


@pytest_asyncio.fixture
async def recovery_settings_sessions(recovery_registry, tmp_path, monkeypatch):
    world = recovery_registry
    collection_uuid = uuid4().hex
    collection_name = f"ChatSessions_{collection_uuid}"
    chats = world.collection.database[collection_name]
    marker = {"_id": f"chat_namespace_claim_{collection_uuid}", "fixture": "settings_recovery_sessions",
              "database": world.collection.database.name, "collection": collection_name}
    assert await chats.find_one({}) is None, "Refuse a populated UUID chat collection"
    inserted = await chats.insert_one(marker)
    assert inserted.acknowledged is True and await chats.find_one({"_id": marker["_id"]}) == marker
    receipt = {"scope": "Owned settings-session readback only", "database": chats.database.name,
               "collection": collection_name, "collection_uuid": collection_uuid,
               "namespace_claimed": True, "claim_verified_before_parent_teardown": False}
    receipt_path = tmp_path / "settings-recovery-chat-session-namespace.json"
    receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")

    async def owned_chat_collection():
        assert chats.database.name == world.collection.database.name and chats.name == collection_name
        return chats

    # This one repository instance never reaches a default PM or ChatSessions collection.
    monkeypatch.setattr(world.service.repo, "_pm", SimpleNamespace(_coll=owned_chat_collection), raising=False)
    try:
        yield SimpleNamespace(world=world, chats=chats)
    finally:
        assert UUID(collection_uuid).hex == collection_uuid
        assert collection_name == "ChatSessions_" + collection_uuid
        assert chats.database.name == world.collection.database.name and chats.name == collection_name
        assert await chats.find_one({"_id": marker["_id"]}) == marker
        receipt["claim_verified_before_parent_teardown"] = True
        receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        # The parent fixture verifies its database claim before removing this same UUID database.


@pytest.mark.parametrize("source_scope", ["owned", "foreign-owner", "foreign-host"])
async def test_settings_session_fallback_keeps_actual_active_identity_and_scope(recovery_settings_sessions, source_scope):
    from mozaiksai.core.data.models import WorkflowStatus
    from mozaiksai.core.session.build_binding import RunBuildBinding

    world, chats = recovery_settings_sessions.world, recovery_settings_sessions.chats
    host = world.original["chat_app_id"]
    active_id, source_id = "active_" + uuid4().hex, "source_" + uuid4().hex
    binding = RunBuildBinding(
        build_registry_id=world.registry_id, target_app_id=world.original["app_id"],
        build_id=world.refinement_build_id, phase="refinement",
    ).model_dump()
    selection = {
        "kind": "subscription", "dashboard_app_id": world.original["app_id"],
        "build_registry_id": world.registry_id,
        "build_id": world.original["current_build_run"]["build_id"],
        "app_bundle_id": world.original["current_build_run"]["artifact_version_id"],
        "artifact_version_id": "av_" + uuid4().hex[:24],
    }
    source = {
        "_id": source_id, "app_id": host, "user_id": world.owner,
        "workflow_name": "SubscriptionContractDesigner", "status": int(WorkflowStatus.COMPLETED),
        "run_build_binding": deepcopy(binding), "change_request_id": "earlier_change_marker",
        "trigger_meta": {"settings_selection": deepcopy(selection)},
    }
    if source_scope == "foreign-owner":
        source["user_id"] = "another_owner"
    elif source_scope == "foreign-host":
        source["app_id"] = "another_host"
    active = {
        "_id": active_id, "app_id": host, "user_id": world.owner,
        "workflow_name": "AppGenerator", "status": int(WorkflowStatus.FAILED),
        "run_build_binding": deepcopy(binding), "change_request_id": "active_change_marker",
    }
    await chats.insert_many([source, active])
    before = await chats.find({}).sort("_id", 1).to_list(length=None)
    result = await world.service.repo.get_owned_settings_session(
        app_id=host, owner_user_id=world.owner, chat_id=active_id,
    )
    if source_scope == "owned":
        assert result is not None
        for key in ("_id", "status", "workflow_name", "change_request_id", "run_build_binding"):
            assert result[key] == active[key], f"{key} must describe the actual active chat, not the earlier selection source"
        assert result["trigger_meta"]["settings_selection"] == selection
        assert result["_id"] != source_id and result["status"] != source["status"]
    else:
        assert result is None, "A known binding cannot borrow a different owner's or host's settings selection"
    assert await world.service.repo.get_owned_settings_session(
        app_id=host, owner_user_id="another_owner", chat_id=active_id,
    ) is None
    assert await world.service.repo.get_owned_settings_session(
        app_id="another_host", owner_user_id=world.owner, chat_id=active_id,
    ) is None
    assert await chats.find({}).sort("_id", 1).to_list(length=None) == before
    assert await world.collection.count_documents({}) == 2