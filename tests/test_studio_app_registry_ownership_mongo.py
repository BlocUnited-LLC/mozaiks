"""Signed-user Studio requests exercise real registry persistence boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import jwt
import pytest
import pytest_asyncio
from motor.motor_asyncio import AsyncIOMotorClient

from factory_app.app.modules.app_registry.backend.handler import AppRegistryModule
from factory_app.app.modules.app_registry.backend.repo import AppRegistryRepo
from factory_app.app.modules.app_registry.backend.schemas import (
    GenesisAcceptanceReceipt,
    GenesisImportClaim,
)
from factory_app.app.modules.app_registry.backend.service import AppRegistryService
from mozaiksai.core.artifacts import ArtifactLifecycleStatus, ArtifactValidationStatus
from mozaiksai.core.artifacts.models import (
    BuildRecord,
    BuildRecordStatus,
    BuildRecordValidationStatus,
)
from mozaiksai.core.artifacts.store import BuildRecordStore
from mozaiksai.core.auth import reset_auth_adapter
from mozaiksai.core.session.build_binding import RunBuildBinding


@pytest_asyncio.fixture
async def registry_host(monkeypatch):
    database_name = f"registry_ownership_{uuid4().hex}"
    mongo = AsyncIOMotorClient(os.getenv("MONGO_URI", "mongodb://127.0.0.1:27017"), serverSelectionTimeoutMS=1500)
    try:
        await mongo.admin.command("ping")
    except Exception:
        mongo.close()
        if os.getenv("MOZAIKS_REQUIRE_REAL_MONGO"):
            pytest.fail("Real Mongo is required for app registry ownership acceptance")
        pytest.skip("Mongo is unavailable")
    collection = mongo[database_name]["AppRegistryRecords"]
    repo = AppRegistryRepo.__new__(AppRegistryRepo)

    async def get_collection():
        return collection

    monkeypatch.setattr(repo, "_collection", get_collection)
    service = AppRegistryService(repo=repo)
    monkeypatch.setenv("PLATFORM_PATH", str(Path(__file__).resolve().parents[1] / "factory_app" / "app"))
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PROVIDER", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "http://127.0.0.1")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    signing_key = uuid4().hex + uuid4().hex
    monkeypatch.setenv("SUPABASE_JWT_SECRET", signing_key)
    reset_auth_adapter()
    from mozaiksai.hosts import studio

    monkeypatch.setattr(studio, "_get_app_registry_service", lambda: service)

    def headers(user):
        now = datetime.now(UTC)
        token = jwt.encode(
            {"sub": user, "aud": "authenticated", "role": "authenticated", "iat": now,
             "exp": now + timedelta(minutes=5)},
            signing_key, algorithm="HS256",
        )
        return {"Authorization": f"Bearer {token}"}

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=studio.app), base_url="http://test") as http:
            yield SimpleNamespace(http=http, service=service, collection=collection, headers=headers)
    finally:
        reset_auth_adapter()
        assert database_name.startswith("registry_ownership_")
        await mongo.drop_database(database_name)
        mongo.close()


async def _create(host, *, owner="alice"):
    response = await host.http.post(
        "/api/studio/apps", headers=host.headers(owner),
        json={"name": "Owner's app"},
    )
    assert response.status_code == 200, response.text
    return response.json()["app"]


@pytest.mark.parametrize("initial_chat,explicit_null", [(None, False), (None, True), ("source-review", False)])
async def test_review_continuation_compare_and_swap_keeps_one_winner(registry_host, initial_chat, explicit_null):
    host = registry_host
    record = (await host.service.create_app_record(
        owner_user_id="alice", status="review", chat_app_id="factory",
        active_chat_id=initial_chat, active_workflow_id="AppReview",
        current_build_run={"build_id": "inline-build", "phase": "refinement"},
    ))["app"]
    if explicit_null:
        await host.collection.update_one({"_id": record["build_registry_id"]}, {"$set": {"active_chat_id": None}})
    async def continue_review(chat_id):
        return await host.service.update_build_status(
            build_registry_id=record["build_registry_id"], owner_user_id="alice",
            status="review", active_chat_id=chat_id, active_workflow_id="AppReview",
            expected_build_id="inline-build", expected_lifecycle_state="review",
            expected_active_chat_id=initial_chat,
        )
    outcomes = await asyncio.gather(continue_review("review-a"), continue_review("review-b"))
    assert sum(outcome["success"] for outcome in outcomes) == 1
    winner = next(outcome["app"]["active_chat_id"] for outcome in outcomes if outcome["success"])
    final = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert final["active_chat_id"] == winner
    assert final["current_build_run"]["active_chat_id"] == winner
    # An omitted constraint keeps existing service callers' semantics.
    unguarded = await host.service.update_build_status(
        build_registry_id=record["build_registry_id"], owner_user_id="alice",
        status="review", active_chat_id="review-explicit", expected_build_id="inline-build",
    )
    assert unguarded["success"] is True


async def test_real_mongo_genesis_claim_blocks_generic_build_start(registry_host):
    host = registry_host
    target = await host.service.register_existing_app_record(
        owner_user_id="alice", app_id="existing-app", chat_app_id="existing-app", name="Existing App",
    )
    claim = GenesisImportClaim(
        build_record_id="av_" + "1" * 24, bundle_name="ExistingApp",
        bundle_sha256="a" * 64, manifest_sha256="b" * 64, content_backend="local",
        source_id="managed/existing", revision_id="c" * 40, tree_id="d" * 40,
    )
    args = {
        "build_registry_id": target["build_registry_id"], "owner_user_id": "alice",
        "app_id": "existing-app", "chat_app_id": "existing-app",
    }
    saved = await host.service.reserve_genesis_import(**args, claim=claim)
    assert saved["genesis_import"] == claim.model_dump(mode="json")
    assert (await host.service.reserve_genesis_import(**args, claim=claim))["build_registry_id"] == target["build_registry_id"]
    changed = claim.model_copy(update={"bundle_sha256": "e" * 64})
    assert await host.service.reserve_genesis_import(**args, claim=changed) is None
    assert (await host.service.update_build_status(
        owner_user_id="alice", build_registry_id=target["build_registry_id"],
        status="building", expected_lifecycle_state="draft",
        current_build_run={"build_id": "build_new", "phase": "genesis"},
    ))["success"] is False
    with pytest.raises(ValueError, match="reserved Genesis import"):
        await host.service.resolve_build_binding(
            owner_user_id="alice", app_id="existing-app", chat_id="chat_new",
            workflow_name="ValueEngine", build_registry_id=target["build_registry_id"],
            allow_create=True,
        )
    current = await host.collection.find_one({"_id": target["build_registry_id"]})
    assert current["lifecycle_state"] == "draft"
    assert current.get("current_build_run") is None


async def test_real_mongo_genesis_review_cas_is_single_and_survives_refinement(registry_host):
    host = registry_host
    target = await host.service.register_existing_app_record(
        owner_user_id="alice", app_id="existing-app", chat_app_id="existing-app", name="Existing App",
    )
    claim = GenesisImportClaim(
        build_record_id="av_" + "1" * 24, bundle_name="ExistingApp",
        bundle_sha256="a" * 64, manifest_sha256="b" * 64, content_backend="local",
        source_id="managed/existing", revision_id="c" * 40, tree_id="d" * 40,
    )
    args = {
        "build_registry_id": target["build_registry_id"], "owner_user_id": "alice",
        "app_id": "existing-app", "chat_app_id": "existing-app", "claim": claim,
    }
    assert await host.service.reserve_genesis_import(**args)
    first = GenesisAcceptanceReceipt(
        accepted_by="alice", accepted_at=datetime.now(UTC), disclosure_sha256="d" * 64,
        validation_sha256="e" * 64,
    )
    competing = first.model_copy(update={"validation_sha256": "f" * 64})
    outcomes = await asyncio.gather(
        host.service.accept_genesis_import(**args, receipt=first),
        host.service.accept_genesis_import(**args, receipt=competing),
    )
    assert sum(outcome is not None for outcome in outcomes) == 1
    winner = first if outcomes[0] is not None else competing
    loser = competing if winner is first else first
    assert await host.service.accept_genesis_import(**args, receipt=loser) is None
    assert (await host.service.accept_genesis_import(**args, receipt=winner))["genesis_import"]["status"] == "accepted"
    assert await host.service.accept_genesis_import(**{**args, "owner_user_id": "mallory"}, receipt=winner) is None
    started = await host.service.update_build_status(
        owner_user_id="alice", build_registry_id=target["build_registry_id"],
        status="building", expected_lifecycle_state="draft",
        current_build_run={"build_id": "build_later", "phase": "refinement"},
    )
    assert started["success"] is True
    persisted = await host.collection.find_one({"_id": target["build_registry_id"]})
    assert persisted["genesis_import"]["acceptance"]["validation_sha256"] == winner.validation_sha256
    assert persisted["current_build_run"]["build_id"] == "build_later"


async def test_real_mongo_genesis_artifact_projection_requires_matching_validation(registry_host):
    versions = registry_host.collection.database["ArtifactVersions"]
    store = BuildRecordStore.__new__(BuildRecordStore)
    store._coll = AsyncMock(return_value=versions)
    record = BuildRecord(
        _id="av_" + "1" * 24, app_id="existing-app", build_family="app_bundle",
        build_key="app_bundle", version_number=1, lineage_root_id="av_" + "1" * 24,
        lifecycle_status=BuildRecordStatus.DRAFT,
        validation_status=BuildRecordValidationStatus.PENDING,
        commit_metadata={"author_user_id": "alice", "metadata": {
            "bundle_mode": "brownfield_genesis_import", "bundle_sha256": "a" * 64,
        }},
    )
    await versions.insert_one(record.model_dump(by_alias=True, mode="python"))
    unvalidated = await store.accept_genesis_build_record(
        app_id="existing-app", build_record_id=record.id, validation_sha256="e" * 64,
    )
    assert unvalidated.lifecycle_status == BuildRecordStatus.DRAFT
    validation = {"bundle_sha256": "a" * 64, "sha256": "e" * 64}
    checked = await store.mark_genesis_build_record_validated(
        app_id="existing-app", build_record_id=record.id, validation=validation,
    )
    assert checked.validation_status == BuildRecordValidationStatus.PASSED
    assert checked.app_validation_status == "passed"
    wrong = await store.accept_genesis_build_record(
        app_id="existing-app", build_record_id=record.id, validation_sha256="f" * 64,
    )
    assert wrong.lifecycle_status == BuildRecordStatus.DRAFT
    accepted = await store.accept_genesis_build_record(
        app_id="existing-app", build_record_id=record.id, validation_sha256="e" * 64,
    )
    assert accepted.lifecycle_status == BuildRecordStatus.CURRENT
    assert (await store.accept_genesis_build_record(
        app_id="existing-app", build_record_id=record.id, validation_sha256="e" * 64,
    )).lifecycle_status == BuildRecordStatus.CURRENT


async def test_real_mongo_imported_genesis_blocks_generic_store_mutations(registry_host):
    versions = registry_host.collection.database["ArtifactVersions"]
    store = BuildRecordStore.__new__(BuildRecordStore)
    store._coll = AsyncMock(return_value=versions)
    record = BuildRecord(
        _id="av_" + "2" * 24, app_id="existing-app", build_family="app_bundle",
        build_key="app_bundle", version_number=1, lineage_root_id="av_" + "2" * 24,
        lifecycle_status=BuildRecordStatus.DRAFT,
        validation_status=BuildRecordValidationStatus.PENDING,
        commit_metadata={"author_user_id": "alice", "metadata": {
            "bundle_mode": "brownfield_genesis_import", "bundle_sha256": "a" * 64,
        }},
    )
    await versions.insert_one(record.model_dump(by_alias=True, mode="python"))
    replacement = {"author_user_id": "alice", "metadata": {"bundle_name": "overwritten"}}
    with pytest.raises(ValueError, match="dedicated owner-reviewed acceptance"):
        await store.accept_build_record(
            app_id=record.app_id, build_record_id=record.id, commit_metadata=replacement,
        )
    assert not await store.set_validation_status_for_build_record(
        app_id=record.app_id, build_record_id=record.id,
        validation_status=ArtifactValidationStatus.PASSED,
        lifecycle_status=ArtifactLifecycleStatus.CURRENT, commit_metadata=replacement,
    )
    assert not await store.set_artifact_lifecycle_status(
        app_id=record.app_id, artifact_version_id=record.id,
        lifecycle_status=ArtifactLifecycleStatus.CURRENT,
    )
    assert not await store.reject_artifact_version(
        app_id=record.app_id, artifact_version_id=record.id, reason="generic rejection",
    )
    assert not await store.mark_build_record_stale(
        app_id=record.app_id, build_record_id=record.id, reason="generic invalidation",
    )
    unchanged = await store.get_build_record(app_id=record.app_id, build_record_id=record.id)
    assert unchanged.lifecycle_status == BuildRecordStatus.DRAFT
    assert unchanged.validation_status == BuildRecordValidationStatus.PENDING
    assert unchanged.commit_metadata.metadata == record.commit_metadata.metadata
    assert (await store.mark_genesis_build_record_validated(
        app_id=record.app_id, build_record_id=record.id,
        validation={"bundle_sha256": "a" * 64, "sha256": "e" * 64},
    )).validation_status == BuildRecordValidationStatus.PASSED
    accepted = await store.accept_genesis_build_record(
        app_id=record.app_id, build_record_id=record.id, validation_sha256="e" * 64,
    )
    assert accepted.lifecycle_status == BuildRecordStatus.CURRENT
    assert not await store.set_validation_status_for_build_record(
        app_id=record.app_id, build_record_id=record.id,
        validation_status=ArtifactValidationStatus.PENDING,
        commit_metadata={"author_user_id": "alice", "metadata": {"bundle_name": "overwritten"}},
    )
    assert (await store.get_build_record(
        app_id=record.app_id, build_record_id=record.id,
    )).commit_metadata.metadata["bundle_mode"] == "brownfield_genesis_import"
    assert await store.mark_build_record_stale(
        app_id=record.app_id, build_record_id=record.id, reason="later refinement",
    )
    assert (await store.get_build_record(
        app_id=record.app_id, build_record_id=record.id,
    )).lifecycle_status == BuildRecordStatus.STALE


async def test_real_mongo_genesis_validation_race_keeps_receipt_projectable(registry_host):
    host = registry_host
    target = await host.service.register_existing_app_record(
        owner_user_id="alice", app_id="existing-app", chat_app_id="existing-app", name="Existing App",
    )
    record_id = "av_" + "3" * 24
    claim = GenesisImportClaim(
        build_record_id=record_id, bundle_name="ExistingApp",
        bundle_sha256="a" * 64, manifest_sha256="b" * 64, content_backend="local",
        source_id="managed/existing", revision_id="c" * 40, tree_id="d" * 40,
    )
    args = {
        "build_registry_id": target["build_registry_id"], "owner_user_id": "alice",
        "app_id": "existing-app", "chat_app_id": "existing-app", "claim": claim,
    }
    assert await host.service.reserve_genesis_import(**args)
    versions = host.collection.database["ArtifactVersions"]
    store = BuildRecordStore.__new__(BuildRecordStore)
    store._coll = AsyncMock(return_value=versions)
    record = BuildRecord(
        _id=record_id, app_id="existing-app", build_family="app_bundle",
        build_key="app_bundle", version_number=1, lineage_root_id=record_id,
        lifecycle_status=BuildRecordStatus.DRAFT,
        validation_status=BuildRecordValidationStatus.PENDING,
        commit_metadata={"author_user_id": "alice", "metadata": {
            "bundle_mode": "brownfield_genesis_import", "bundle_sha256": "a" * 64,
        }},
    )
    await versions.insert_one(record.model_dump(by_alias=True, mode="python"))
    evidences = [
        {"bundle_sha256": "a" * 64, "sha256": "e" * 64},
        {"bundle_sha256": "a" * 64, "sha256": "f" * 64},
    ]
    await asyncio.gather(*(store.mark_genesis_build_record_validated(
        app_id=record.app_id, build_record_id=record.id, validation=evidence,
    ) for evidence in evidences))
    winner = (await store.get_build_record(
        app_id=record.app_id, build_record_id=record.id,
    )).commit_metadata.metadata["genesis_validation"]
    assert winner in evidences
    receipt = GenesisAcceptanceReceipt(
        accepted_by="alice", accepted_at=datetime.now(UTC), disclosure_sha256="d" * 64,
        validation_sha256=winner["sha256"],
    )
    assert await host.service.accept_genesis_import(**args, receipt=receipt)
    loser = next(evidence for evidence in evidences if evidence != winner)
    after_retry = await store.mark_genesis_build_record_validated(
        app_id=record.app_id, build_record_id=record.id, validation=loser,
    )
    assert after_retry.commit_metadata.metadata["genesis_validation"] == winner
    projected = await store.accept_genesis_build_record(
        app_id=record.app_id, build_record_id=record.id, validation_sha256=winner["sha256"],
    )
    assert projected.lifecycle_status == BuildRecordStatus.CURRENT


async def _concept_target(host, *, name=None, name_source=None, description=None):
    record = (await host.service.create_app_record(
        owner_user_id="alice", name=name, name_source=name_source, description=description,
        status="building", chat_app_id="factory-host", active_chat_id="review-chat",
        active_workflow_id="ValueEngine", current_build_run={"build_id": "build-current", "phase": "genesis"},
    ))["app"]
    binding = RunBuildBinding(build_registry_id=record["build_registry_id"], target_app_id=record["app_id"],
                              build_id="build-current", phase="genesis")
    return record, binding


async def test_approved_name_updates_same_record_without_changing_lifecycle_or_build(registry_host):
    host = registry_host
    record, binding = await _concept_target(host)
    before = await host.collection.find_one({"_id": record["build_registry_id"]})
    result = await host.service.apply_approved_concept_identity(
        owner_user_id="alice", execution_app_id="factory-host", binding=binding, name="FocusSprint",
    )
    assert result["success"] is True
    after = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert after["name"] == "FocusSprint"
    assert after["name_status"] == "named"
    assert after["name_source"] == "value_engine_concept"
    assert {key: value for key, value in after.items() if key not in
            {"name", "name_status", "name_source", "named_at", "updated_at"}} == {
        key: value for key, value in before.items() if key not in
        {"name", "name_status", "name_source", "named_at", "updated_at"}}
    response = await host.http.get("/api/studio/apps", headers=host.headers("alice"))
    assert response.status_code == 200, response.text
    row = next(app for app in response.json()["apps"] if app["app_id"] == binding.target_app_id)
    assert row["name"] == "FocusSprint"
    assert row["name_source"] == "value_engine_concept"

    assert row["name_status"] == "named"


async def test_persisted_value_engine_approval_names_the_directory_record(registry_host, monkeypatch):
    from factory_app.workflows.ValueEngine.tools import manifest
    from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore

    host = registry_host
    record, binding = await _concept_target(host)
    before = await host.collection.find_one({"_id": record["build_registry_id"]})
    store = BuilderArtifactStore()
    monkeypatch.setattr(store, "_collection", AsyncMock(return_value=host.collection.database["Concepts"]))
    monkeypatch.setattr(manifest, "BuilderArtifactStore", lambda: store)
    monkeypatch.setattr(manifest, "persist_summary_artifact", AsyncMock())
    monkeypatch.setattr(manifest, "AppRegistryService", lambda: host.service)

    async def approve(_tool, payload, **kwargs):
        assert (await host.collection.find_one({"_id": record["build_registry_id"]}))["name"] is None
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    monkeypatch.setattr(manifest, "use_ui_tool", approve)
    context = {
        "app_id": "factory-host", "user_id": "alice", "chat_id": "review-chat", "workflow_name": "ValueEngine",
        "run_build_binding": binding.model_dump(), "structured_output": {
            "app_name": "FocusSprint", "concept_overview": "A focus timer.", "core_features": ["Save focus sessions"],
        },
    }
    assert (await manifest.save_value_manifest(context))["outcome"] == "approved"
    assert (await store.get_concept(app_id=binding.target_app_id))["status"] == "approved"
    after = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert after["current_build_run"] == before["current_build_run"]
    assert after["build_runs"] == before["build_runs"]
    response = await host.http.get("/api/studio/apps", headers=host.headers("alice"))
    row = next(app for app in response.json()["apps"] if app["build_registry_id"] == binding.build_registry_id)
    assert row["name"] == "FocusSprint"
    assert row["name_source"] == "value_engine_concept"
    assert after["description"] == "A focus timer."
    assert row["description"] == "A focus timer."
    overview = await host.http.get(
        "/api/studio/overview?app_id=factory-host&build_registry_id=" + binding.build_registry_id,
        headers=host.headers("alice"),
    )
    assert overview.status_code == 200, overview.text
    projected = overview.json()["app"]
    assert projected["description"] == "A focus timer."
    assert projected["current_build_run"] == row["current_build_run"]
    assert projected["active_chat_id"] == "review-chat"
    assert projected["chat_app_id"] == "factory-host"
    assert projected["destination"] == (
        "/chat?workflow=ValueEngine&mode=workflow&chat_id=review-chat&app_id=factory-host"
    )


@pytest.mark.parametrize("name", [None, "", "  ", "Untitled app", "My app"])
async def test_concept_name_requires_specific_product_name(registry_host, name):
    host = registry_host
    record, binding = await _concept_target(host)
    before = await host.collection.find_one({"_id": record["build_registry_id"]})
    with pytest.raises(ValueError, match="specific product name"):
        await host.service.apply_approved_concept_identity(
            owner_user_id="alice", execution_app_id="factory-host", binding=binding, name=name,
        )
    assert await host.collection.find_one({"_id": record["build_registry_id"]}) == before


@pytest.mark.parametrize("field,value", [
    ("owner_user_id", "bob"), ("execution_app_id", "foreign-host"),
    ("build_registry_id", "foreign-registry"), ("target_app_id", "foreign-app"), ("build_id", "old-build"),
])
async def test_concept_name_rejects_foreign_or_stale_binding(registry_host, field, value):
    host = registry_host
    record, binding = await _concept_target(host)
    before = await host.collection.find_one({"_id": record["build_registry_id"]})
    args = {"owner_user_id": "alice", "execution_app_id": "factory-host", "binding": binding, "name": "FocusSprint"}
    if field in {"owner_user_id", "execution_app_id"}:
        args[field] = value
    else:
        args["binding"] = binding.model_copy(update={field: value})
    assert (await host.service.apply_approved_concept_identity(**args))["success"] is False
    assert await host.collection.find_one({"_id": record["build_registry_id"]}) == before
    assert await host.collection.count_documents({}) == 1


@pytest.mark.parametrize("source", ["manual", "imported_app"])
async def test_concept_name_preserves_explicit_name_precedence(registry_host, source):
    host = registry_host
    record, binding = await _concept_target(host, name="Owner's chosen name", name_source=source)
    before = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert (await host.service.apply_approved_concept_identity(
        owner_user_id="alice", execution_app_id="factory-host", binding=binding, name="FocusSprint",
    ))["success"] is True
    assert await host.collection.find_one({"_id": record["build_registry_id"]}) == before


@pytest.mark.parametrize("source", ["provisional", "manual", "imported_app"])
async def test_approved_concept_preserves_existing_description(registry_host, source):
    host = registry_host
    record, binding = await _concept_target(
        host, name=None if source == "provisional" else "Owner name", name_source=source,
        description="Owner's explicit product description.",
    )
    result = await host.service.apply_approved_concept_identity(
        owner_user_id="alice", execution_app_id="factory-host", binding=binding,
        name="FocusSprint", description="An approved but different description.",
    )
    assert result["success"] is True
    saved = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert saved["description"] == "Owner's explicit product description."
    assert saved["name"] == ("FocusSprint" if source == "provisional" else "Owner name")


@pytest.mark.parametrize("source", ["manual", "imported_app"])
async def test_approved_concept_fills_empty_description_without_renaming(registry_host, source):
    host = registry_host
    record, binding = await _concept_target(host, name="Owner name", name_source=source)
    before = await host.collection.find_one({"_id": record["build_registry_id"]})
    result = await host.service.apply_approved_concept_identity(
        owner_user_id="alice", execution_app_id="factory-host", binding=binding,
        name="FocusSprint", description="  An approved focus timer.  ",
    )
    assert result["success"] is True
    after = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert after["description"] == "An approved focus timer."
    assert {key: value for key, value in after.items() if key not in {"description", "updated_at"}} == {
        key: value for key, value in before.items() if key not in {"description", "updated_at"}
    }


async def test_concept_identity_cannot_overwrite_concurrent_description(registry_host, monkeypatch):
    host = registry_host
    record, binding = await _concept_target(host)
    original = host.collection.find_one_and_update

    async def describe_before_write(query, update, **kwargs):
        await host.collection.update_one({"_id": record["build_registry_id"]}, {
            "$set": {"description": "Concurrent owner description."},
        })
        return await original(query, update, **kwargs)

    monkeypatch.setattr(host.collection, "find_one_and_update", describe_before_write)
    result = await host.service.apply_approved_concept_identity(
        owner_user_id="alice", execution_app_id="factory-host", binding=binding,
        name="FocusSprint", description="Approved focus timer.",
    )
    assert result["success"] is False
    saved = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert saved["description"] == "Concurrent owner description."
    assert saved["name"] is None


async def test_name_update_cannot_overwrite_concurrent_manual_rename(registry_host, monkeypatch):
    host = registry_host
    record, binding = await _concept_target(host)
    original = host.collection.find_one_and_update

    async def rename_before_write(query, update, **kwargs):
        await host.collection.update_one({"_id": record["build_registry_id"]}, {"$set": {
            "name": "Manual winner", "name_status": "named", "name_source": "manual",
        }})
        return await original(query, update, **kwargs)

    monkeypatch.setattr(host.collection, "find_one_and_update", rename_before_write)
    result = await host.service.apply_approved_concept_identity(
        owner_user_id="alice", execution_app_id="factory-host", binding=binding, name="FocusSprint",
    )
    assert result["success"] is False
    after = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert after["name"] == "Manual winner"
    assert after["current_build_run"]["build_id"] == "build-current"


async def test_name_update_cannot_touch_a_build_superseded_during_approval(registry_host, monkeypatch):
    host = registry_host
    record, binding = await _concept_target(host)
    original = host.collection.find_one_and_update

    async def supersede_before_write(query, update, **kwargs):
        await host.collection.update_one({"_id": record["build_registry_id"]}, {
            "$set": {"current_build_run.build_id": "new-build"},
        })
        return await original(query, update, **kwargs)

    monkeypatch.setattr(host.collection, "find_one_and_update", supersede_before_write)
    result = await host.service.apply_approved_concept_identity(
        owner_user_id="alice", execution_app_id="factory-host", binding=binding, name="FocusSprint",
    )
    assert result["success"] is False
    after = await host.collection.find_one({"_id": record["build_registry_id"]})
    assert after["name"] is None
    assert after["current_build_run"]["build_id"] == "new-build"


async def test_another_user_cannot_take_over_existing_app_id(registry_host):
    host = registry_host
    record = await _create(host)
    before = await host.collection.find_one({"_id": record["build_registry_id"]})
    response = await host.http.post(
        "/api/studio/apps", headers=host.headers("bob"),
        json={"app_id": "owned-app", "name": "Replacement", "owner_user_id": "alice"},
    )
    assert response.status_code == 422
    assert await host.collection.find_one({"_id": record["build_registry_id"]}) == before


@pytest.mark.parametrize("path", ["/api/studio/overview", "/api/studio/build"])
async def test_studio_reads_hide_other_owners_record(registry_host, path):
    host = registry_host
    record = await _create(host)
    response = await host.http.get(path + "?app_id=" + record["app_id"], headers=host.headers("bob"))
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("method", ["DELETE"])
async def test_other_owner_and_anonymous_cannot_mutate_or_purge(registry_host, method):
    host = registry_host
    record = await _create(host)
    before = await host.collection.find_one({"_id": record["build_registry_id"]})
    path = f"/api/studio/apps/{record['build_registry_id']}" + ("/status" if method == "PUT" else "")
    payload = {"status": "active"} if method == "PUT" else None
    assert (await host.http.request(method, path, json=payload)).status_code == 401
    response = await host.http.request(method, path, json=payload, headers=host.headers("bob"))
    assert response.status_code == 404
    assert await host.collection.find_one({"_id": record["build_registry_id"]}) == before


async def test_owner_can_create_distinct_apps_and_delete_record(registry_host):
    host = registry_host
    original = await _create(host)
    reopened = await _create(host)
    assert original["build_registry_id"] != reopened["build_registry_id"]
    assert original["app_id"] != reopened["app_id"]
    path = f"/api/studio/apps/{original['build_registry_id']}"
    updated = await host.http.put(path + "/status", headers=host.headers("alice"), json={"status": "active"})
    assert updated.status_code == 404, updated.text
    deleted = await host.http.delete(path, headers=host.headers("alice"))
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["success"] is True
    assert await host.collection.count_documents({}) == 1


async def test_concurrent_new_app_requests_allocate_distinct_targets(registry_host):
    host = registry_host
    results = await asyncio.gather(*[_create(host) for _ in range(12)])
    assert len({item["build_registry_id"] for item in results}) == 12
    assert len({item["app_id"] for item in results}) == 12
    assert await host.collection.count_documents({}) == 12


async def test_service_reads_and_promotions_require_owner(registry_host):
    host = registry_host
    record = (await host.service.create_app_record(
        owner_user_id="alice", app_id="owned-app", status="review",
        current_build_run={"build_id": "build_1", "phase": "genesis", "artifact_version_id": "av_1"},
    ))["app"]
    for reference in ({"app_id": "owned-app"}, {"build_registry_id": record["build_registry_id"]}):
        assert (await host.service.get_app_record(owner_user_id="bob", **reference))["app"] is None
        assert (await host.service.get_app_record(owner_user_id="alice", **reference))["app"]["app_id"] == "owned-app"
    with pytest.raises(ValueError, match="not found"):
        await host.service.promote_build(
            build_registry_id=record["build_registry_id"], promoted_by="bob",
            expected_build_id="build_1", expected_artifact_version_id="av_1",
        )
    assert (await host.collection.find_one({"app_id": "owned-app"}))["lifecycle_state"] == "review"
    result = await host.service.promote_build(
        build_registry_id=record["build_registry_id"], promoted_by="alice",
        expected_build_id="build_1", expected_artifact_version_id="av_1",
    )
    assert result["app"]["lifecycle_state"] == "active"


async def test_promotion_cannot_activate_a_superseded_build(registry_host):
    host = registry_host
    record = (await host.service.create_app_record(
        owner_user_id="alice", app_id="owned-app", status="review",
        current_build_run={"build_id": "new-build", "phase": "refinement", "artifact_version_id": "new-artifact"},
    ))["app"]
    before = await host.collection.find_one({"app_id": "owned-app"})
    result = await host.service.promote_build(
        build_registry_id=record["build_registry_id"], promoted_by="alice",
        expected_build_id="old-build", expected_artifact_version_id="old-artifact",
    )
    assert result == {"success": False, "app": None}
    assert await host.collection.find_one({"app_id": "owned-app"}) == before


@pytest.mark.parametrize("case", ["success", "changed_step", "owner_conversation", "pending_review",
                                  "newer_attempt", "gate_failed", "lost_ack", "open_tool", "truncated_view"])
async def test_recover_saved_genesis_requires_current_owner_and_verified_files(registry_host, monkeypatch, case):
    from factory_app.workflows._shared.platform import saved_genesis_workbench
    from factory_app.workflows.AppGenerator.tools import recover_saved_bundle as export_module
    from mozaiksai.core.session.launcher import _PERSISTENCE_MANAGER

    host = registry_host
    run = {"build_id": "first", "phase": "genesis", "workflow_sequence": "build",
           "active_chat_id": "design", "active_workflow_id": "DesignDocs"}
    record = (await host.service.create_app_record(
        owner_user_id="alice", app_id="generated", chat_app_id="host", status="building",
        active_chat_id="design", active_workflow_id="DesignDocs", current_build_run=run,
    ))["app"]
    sessions = host.collection.database["ChatSessions"]
    async def collection(name="ChatSessions"):
        return host.collection.database[name]
    monkeypatch.setattr(_PERSISTENCE_MANAGER, "_coll", collection)
    monkeypatch.setattr(host.service.repo, "_pm", _PERSISTENCE_MANAGER, raising=False)
    now = datetime.now(UTC)
    binding = {"build_registry_id": record["build_registry_id"], "target_app_id": "generated",
               "build_id": "first", "phase": "genesis"}
    common = {"app_id": "host", "user_id": "alice", "run_build_binding": binding,
              "journey_key": "build", "journey_instance_id": "journey", "journey_total_steps": 11,
              "session_router_session_id": "session_router::host::alice::generated"}
    await host.collection.database.SessionRouterState.insert_one({
        "_id": common["session_router_session_id"], "app_id": "host", "user_id": "alice", "target_app_id": "generated",
        "journey_instance_id": "journey", "journey_key": "build", "journey_total_steps": 11, "journey_position": 4,
        "current_workflow_id": "DesignDocs", "current_chat_id": "design", "sequence_status": "in_progress", "lifecycle_state": "active",
    })
    source = {"_id": "generator", **common, "created_at": now - timedelta(minutes=2),
              "failed_at": now - timedelta(minutes=1), "status": 2, "workflow_name": "AppGenerator", "journey_position": 7,
              "app_task_batch_status": "completed", "app_assembly_status": "passed",
              "app_bundle_acceptance_status": "pending", "app_bundle_export_outcome": "blocked"}
    await sessions.insert_many([source, {"_id": "design", **common, "created_at": now,
                                         "status": 0, "workflow_name": "DesignDocs", "journey_position": 4}])
    stage = AsyncMock(return_value={"artifact_version_id": "saved", "bundle_path": "verified/path"})
    prepare = AsyncMock()
    monkeypatch.setattr(saved_genesis_workbench, "prepare_saved_genesis_workbench", prepare)
    publish = AsyncMock()
    monkeypatch.setattr(saved_genesis_workbench, "publish_saved_genesis_workbench", publish)
    monkeypatch.setattr(export_module, "stage_saved_genesis_bundle", stage)
    path = "/api/apps/host/chats/design/recover-saved-app"
    alice = host.headers("alice")
    assert (await host.http.post(path)).status_code == 401
    assert (await host.http.post(path, headers=host.headers("bob"))).status_code == 404
    assert (await host.http.get(path, headers=alice)).json() == {"available": True}
    if case == "changed_step":
        await sessions.update_one({"_id": "design"}, {"$set": {"design_docs_artifact_version_id": "new-design"}})
    elif case == "owner_conversation":
        await sessions.update_one({"_id": "design"}, {"$push": {"messages": {"role": "user", "content": "My change"}}})
    elif case == "pending_review":
        await sessions.update_one({"_id": "design"}, {"$set": {"workflow_ui_state.pending_input_request": {"id": "review"}}})
    elif case == "newer_attempt":
        await sessions.insert_one({**source, "_id": "another", "created_at": now + timedelta(seconds=1)})
    elif case == "open_tool":
        await sessions.update_one({"_id": "generator"}, {"$set": {"workflow_ui_state.tool_calls": {"tool": {}}}})
    elif case == "truncated_view":
        prepare.side_effect = ValueError("Incomplete workbench projection")
    elif case == "gate_failed":
        stage.side_effect = ValueError("Docker validation failed")
    elif case == "lost_ack":
        update = host.service.update_build_status
        monkeypatch.setattr(host.service, "update_build_status", AsyncMock(return_value={"success": False}))
        assert (await host.http.post(path, headers=alice)).status_code == 409
        monkeypatch.setattr(host.service, "update_build_status", update)
    result = await host.http.post(path, headers=alice)
    if case in {"changed_step", "owner_conversation", "pending_review", "newer_attempt", "gate_failed", "open_tool", "truncated_view"}:
        assert result.status_code == (409 if case in {"gate_failed", "open_tool", "truncated_view"} else 404)
        assert (await sessions.find_one({"_id": "design"}))["status"] == 0
        assert (await host.collection.find_one({"app_id": "generated"}))["active_chat_id"] == "design"
        cursor = await host.collection.database.SessionRouterState.find_one({"_id": common["session_router_session_id"]})
        assert cursor["current_chat_id"] == "design"
        if case == "open_tool":
            stage.assert_not_awaited()
        publish.assert_not_awaited()
        return
    assert result.status_code == 200, result.text
    assert result.json() == {"artifact_version_id": "saved", "target_app_id": "generated",
                             "source_chat_id": "generator", "build_id": "first", "build_registry_id": record["build_registry_id"]}
    assert (await sessions.find_one({"_id": "design"}))["status"] == 2
    current = (await host.collection.find_one({"app_id": "generated"}))["current_build_run"]
    assert (current["build_id"], current["status"], current["artifact_version_id"]) == ("first", "review", "saved")
    cursor = await host.collection.database.SessionRouterState.find_one({"_id": common["session_router_session_id"]})
    assert (cursor["current_chat_id"], cursor["journey_position"], cursor["sequence_status"]) == ("generator", 7, "in_progress")
    assert prepare.await_args.kwargs["artifact_version_id"] == "saved"
    stage.reset_mock()
    assert (await host.http.post(path, headers=alice)).json() == result.json()
    # Both the retired design and the recovered passive generation are history.
    from mozaiksai.hosts import studio

    for workflow, chat in (("DesignDocs", "design"), ("AppGenerator", "generator")):
        request = studio.WorkflowTriggerRequest(workflow_id=workflow, trigger_source="manual", source_chat_id=chat)
        with pytest.raises(ValueError, match="owned retryable failed run|saved build for review"):
            await studio._failed_workflow_retry_contribution(request, principal=None, app_id="host", user_id="alice")
    reopened = "/api/apps/host/chats/generator/recover-saved-app"
    assert (await host.http.get(reopened, headers=alice)).json() == {"available": True, "published": True}
    assert (await host.http.post(reopened, headers=host.headers("bob"))).status_code == 404
    assert (await host.http.post(reopened, headers=alice)).json() == result.json()
    stage.assert_not_awaited()


async def test_inline_refinement_does_not_inherit_previous_chat(registry_host):
    host = registry_host
    record = (await host.service.create_app_record(
        owner_user_id="alice", app_id="owned-app", status="active",
        active_chat_id="genesis-chat", active_workflow_id="AppGenerator",
        current_build_run={"build_id": "genesis-build", "phase": "genesis"},
    ))["app"]
    updated = await host.service.repo.update_lifecycle_state(
        build_registry_id=record["build_registry_id"], owner_user_id="alice",
        lifecycle_state="building", expected_build_id="genesis-build",
        current_build_run={"build_id": "inline-build", "phase": "refinement"},
    )
    assert updated["current_build_run"]["build_id"] == "inline-build"
    assert updated["active_chat_id"] is None
    assert updated["active_workflow_id"] is None
    assert updated["build_runs"][0]["active_chat_id"] == "genesis-chat"


async def test_ensure_status_cannot_reopen_someone_elses_record(registry_host):
    host = registry_host
    await host.service.create_app_record(owner_user_id="alice", app_id="owned-app")
    before = await host.collection.find_one({"app_id": "owned-app"})
    with pytest.raises(ValueError):
        await host.service.ensure_status_for_app(app_id="owned-app", owner_user_id="bob", status="draft")
    assert await host.collection.find_one({"app_id": "owned-app"}) == before


@pytest.mark.parametrize("owner", [None, "", " "])
async def test_missing_owner_cannot_create_a_record(registry_host, owner):
    with pytest.raises(ValueError, match="owner_user_id"):
        await registry_host.service.create_app_record(owner_user_id=owner, app_id="new-app")
    assert await registry_host.collection.count_documents({}) == 0


async def test_concurrent_different_owners_cannot_share_an_app_id(registry_host):
    host = registry_host
    owners = ["alice", "bob"] * 6
    responses = await asyncio.gather(*[
        host.http.post("/api/studio/apps", headers=host.headers(owner), json={"app_id": "shared-target"})
        for owner in owners
    ])
    assert await host.collection.count_documents({}) == 0
    for response in responses:
        assert response.status_code == 422


async def test_existing_self_target_claim_is_atomic_and_does_not_reset_build(registry_host):
    host = registry_host
    claims = await asyncio.gather(*[
        host.service.register_existing_app_record(
            owner_user_id=owner, app_id="fixed-existing-app",
            chat_app_id="fixed-existing-app", name="Existing App",
        ) for owner in ("alice", "bob")
    ], return_exceptions=True)
    winners = [claim for claim in claims if isinstance(claim, dict)]
    denials = [claim for claim in claims if isinstance(claim, ValueError)]
    assert len(winners) == 1
    assert len(denials) == 1
    winner = winners[0]
    owner = winner["owner_user_id"]
    await host.collection.update_one(
        {"app_id": "fixed-existing-app"},
        {"$set": {
            "lifecycle_state": "active",
            "current_build_run": {"build_id": "build_1", "phase": "refinement"},
        }},
    )
    before = await host.collection.find_one({"app_id": "fixed-existing-app"})
    repeat = await host.service.register_existing_app_record(
        owner_user_id=owner, app_id="fixed-existing-app",
        chat_app_id="fixed-existing-app", name="Changed Name",
    )
    assert repeat["build_registry_id"] == winner["build_registry_id"]
    assert await host.collection.find_one({"app_id": "fixed-existing-app"}) == before


async def test_interrupted_creation_keeps_ownership_and_allows_owner_retry(registry_host, monkeypatch):
    host = registry_host
    original = host.collection.find_one_and_update

    async def interrupted(query, update, **kwargs):
        if "$set" in update:
            raise RuntimeError("interrupted metadata write")
        return await original(query, update, **kwargs)

    monkeypatch.setattr(host.collection, "find_one_and_update", interrupted)
    with pytest.raises(RuntimeError, match="interrupted metadata"):
        await host.service.create_app_record(owner_user_id="alice", app_id="owned-app")
    draft = await host.collection.find_one({"app_id": "owned-app"})
    assert draft["owner_user_id"] == "alice"
    assert draft["lifecycle_state"] == "draft"
    monkeypatch.setattr(host.collection, "find_one_and_update", original)
    with pytest.raises(ValueError, match="not available"):
        await host.service.create_app_record(owner_user_id="bob", app_id="owned-app")
    reopened = (await host.service.create_app_record(owner_user_id="alice", app_id="owned-app"))["app"]
    assert reopened["build_registry_id"] == draft["_id"]


async def test_module_actions_use_context_owner_and_do_not_emit_on_denial(registry_host):
    host = registry_host
    record = await _create(host)
    events = []

    async def emit(*args):
        events.append(args)

    module = AppRegistryModule(service=host.service)
    context = SimpleNamespace(user_id="bob", app_id="studio-host", emit=emit)
    reference = {"build_registry_id": record["build_registry_id"]}
    assert (await module.get_app_record(context, **reference))["app"] is None
    assert not hasattr(module, "update_build_status")
    assert (await module.delete_app(context, **reference))["success"] is False
    assert not hasattr(module, "promote_build")
    assert events == []
    created = await module.create_app_record(context, name="Independent app")
    assert created["app"]["app_id"] != "studio-host"
    assert created["app"]["owner_user_id"] == "bob"


@pytest_asyncio.fixture
async def inline_retry(registry_host, monkeypatch, tmp_path):
    from mozaiksai.core.artifacts.models import canonical_bundle_archive_path
    from mozaiksai.core.validation import generated_app
    from mozaiksai.hosts import studio

    host = registry_host
    record = await _create(host)
    registry_id = record["build_registry_id"]
    store = BuildRecordStore()
    monkeypatch.setattr(store, "_coll", AsyncMock(side_effect=lambda name: host.collection.database[name]))
    monkeypatch.setattr(studio, "get_artifact_store", lambda: store)
    monkeypatch.setenv("MOZAIKS_WORKSPACES_PATH", str(tmp_path / "workspaces"))
    monkeypatch.setattr(studio, "_start_studio_app_intelligence_index_job", AsyncMock(return_value={"status": "queued"}))
    binding = await host.service.begin_refinement_run(
        owner_user_id="alice", app_id=record["chat_app_id"], build_registry_id=registry_id, workflow_name="AppGenerator",
    )

    async def save(name, parent=None):
        path = tmp_path / f"{name}.zip"
        with zipfile.ZipFile(path, "w") as bundle:
            bundle.writestr(f"{name}/app.json", json.dumps({"appId": record["app_id"], "name": name}))
        metadata = {"artifact_path": str(path), "bundle_name": name}
        if parent:
            metadata.update(binding.model_dump(), bundle_mode="staged_refinement_bundle")
        return await store.create_build_record(
            app_id=record["app_id"], build_family="app_bundle", build_key="app_bundle", source_workflow="AppGenerator",
            parent_build_record_id=parent.id if parent else None,
            lifecycle_status=BuildRecordStatus.DRAFT if parent else BuildRecordStatus.CURRENT,
            validation_status=BuildRecordValidationStatus.FAILED if parent else BuildRecordValidationStatus.PASSED,
            app_validation_status="failed" if parent else "passed",
            files_manifest=[{"path": canonical_bundle_archive_path(name), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                             "size_bytes": path.stat().st_size, "content_type": "application/zip"}],
            commit_metadata={"author_user_id": "alice", "source_workflow": "AppGenerator", "metadata": metadata},
        )

    draft = await save("Candidate", await save("Original"))
    await studio._complete_inline_refinement(
        binding=binding, user_id="alice", result=SimpleNamespace(status="failed", metadata={"build_record_id": draft.id}),
    )
    validator = AsyncMock(return_value={
        "validation_status": "passed", "app_bundle_acceptance_result": {"passed": True},
        "app_validation_result": {"validation_status": "passed", "validation_strategy": "docker"},
    })
    monkeypatch.setattr(generated_app, "validate_generated_app_candidate", validator)

    async def request(action, user="alice"):
        return await host.http.request(
            "GET" if action == "review" else "POST", f"/api/studio/build/artifacts/{draft.id}/{action}",
            params={"build_registry_id": registry_id}, headers=host.headers(user),
        )

    async def registry():
        return await host.collection.find_one({"_id": registry_id})

    assert (await registry())["lifecycle_state"] == "needs_revision"
    return SimpleNamespace(request=request, registry=registry, draft=draft, validator=validator,
                           versions=host.collection.database["ArtifactVersions"], binding=binding, host=host)


async def test_inline_retry_restores_review_before_explicit_accept_and_activate(inline_retry):
    case = inline_retry
    assert (await case.request("review", "bob")).status_code == 404
    assert (await case.request("revalidate", "bob")).status_code == 404
    assert (await case.request("accept")).status_code == 409
    assert (await case.request("revalidate")).status_code == 200
    reviewed = await case.registry()
    assert (await case.request("revalidate")).status_code == 200
    case.validator.assert_awaited_once()
    assert (await case.registry()) == reviewed
    assert (await case.request("promote")).status_code == 409
    assert (await case.request("accept")).status_code == 200
    assert (await case.request("review")).json()["review"]["can_promote"] is True
    assert (await case.request("accept")).status_code == 409
    assert (await case.request("promote")).status_code == 200
    assert reviewed["lifecycle_state"] == reviewed["current_build_run"]["status"] == "review"
    assert (await case.registry())["lifecycle_state"] == "active"


@pytest.mark.parametrize("resume", ["revalidate", "accept"])
async def test_inline_retry_resumes_after_registry_conflict_without_running_validation_twice(inline_retry, resume):
    case = inline_retry
    before = await case.registry()

    async def advance_revision(**kwargs):
        # Even the same build and artifact may have a newer registry revision.
        await case.host.collection.update_one({"_id": before["_id"]}, {
            "$set": {"updated_at": before["updated_at"] + timedelta(seconds=1)},
        })
        return case.validator.return_value

    case.validator.side_effect = advance_revision
    assert (await case.request("revalidate")).status_code == 409
    assert (await case.registry())["lifecycle_state"] == "needs_revision"
    reviewed = (await case.request("review")).json()["review"]
    assert reviewed["can_accept"] and not reviewed["can_revalidate"]
    assert (await case.request(resume)).status_code == 200
    if resume == "revalidate":
        assert (await case.request("accept")).status_code == 200
    assert (await case.registry())["lifecycle_state"] == "review"
    assert (await case.request("promote")).status_code == 200
    case.validator.assert_awaited_once()


@pytest.mark.parametrize("field,value", [
    ("current_build_run.build_id", "new-build"), ("current_build_run.artifact_version_id", "other-artifact"),
    ("current_build_run.phase", "genesis"), ("current_build_run.status", "building"),
    ("active_chat_id", "other-chat"), ("current_build_run.active_chat_id", "other-chat"),
    ("active_workflow_id", "AppReview"), ("current_build_run.active_workflow_id", "AppReview"),
    ("lifecycle_state", "active"),
])
async def test_inline_retry_preserves_a_superseding_assignment(inline_retry, field, value):
    case = inline_retry
    registry = case.host.collection

    async def move(**kwargs):
        await registry.update_one({"_id": case.binding.build_registry_id}, {"$set": {field: value}})
        return case.validator.return_value

    before = await case.registry()
    case.validator.side_effect = move
    assert (await case.request("revalidate")).status_code == 409
    moved = await case.registry()
    assert moved != before
    assert (await case.request("revalidate")).status_code == 409
    assert (await case.request("accept")).status_code == 409
    assert await case.registry() == moved
    assert (await case.versions.find_one({"_id": case.draft.id}))["lifecycle_status"] == "draft"
    case.validator.assert_awaited_once()


@pytest.mark.parametrize("failure", ["failed", "inconsistent", "missing", "foreign_author", "archive", "superseded"])
async def test_inline_retry_requires_durable_verified_pass(inline_retry, monkeypatch, failure):
    case = inline_retry
    before = await case.registry()
    if failure == "failed":
        case.validator.return_value = {
            "validation_status": "failed", "app_bundle_acceptance_result": {"passed": False},
            "app_validation_result": {"validation_status": "failed"},
        }
    elif failure == "inconsistent":
        case.validator.return_value["app_bundle_acceptance_result"]["passed"] = False
    elif failure == "foreign_author":
        await case.versions.update_one({"_id": case.draft.id}, {"$set": {"commit_metadata.author_user_id": "bob"}})
    else:
        # Exercise a durable pass with an interrupted or stale registry projection.
        save = BuildRecordStore.record_draft_revalidation

        async def interrupted(store, **kwargs):
            assert await save(store, **kwargs)
            if failure == "archive":
                Path(case.draft.commit_metadata.metadata["artifact_path"]).write_bytes(b"changed")
            else:
                change = {"$unset": {"commit_metadata.metadata.validation_result": ""}} if failure == "missing" else {
                    "$set": {"lifecycle_status": "archived"},
                }
                await case.versions.update_one({"_id": case.draft.id}, change)
            return True

        monkeypatch.setattr(BuildRecordStore, "record_draft_revalidation", interrupted)
    response = await case.request("revalidate")
    if failure == "failed":
        assert response.status_code == 200 and response.json()["validation_status"] == "failed"
    else:
        assert response.status_code == (503 if failure == "inconsistent" else 409)
    assert await case.registry() == before
    assert (await case.request("accept")).status_code == 409
    assert await case.registry() == before


@pytest.mark.parametrize("damage", [None, "user_id", "app_id", "workflow_name", "run_build_binding.build_id",
                                    "artifact_version_id", "trigger_meta.source_artifact_version_id", "status"])
async def test_inline_retry_preserves_only_the_owned_review_successor(inline_retry, monkeypatch, damage):
    from mozaiksai.core.data.models import WorkflowStatus
    from mozaiksai.core.session.launcher import _PERSISTENCE_MANAGER

    case = inline_retry
    before = await case.registry()
    sessions = case.host.collection.database["ChatSessions"]
    monkeypatch.setattr(_PERSISTENCE_MANAGER, "_coll", AsyncMock(return_value=sessions))
    chat = "review-successor"
    await sessions.insert_one({
        "_id": chat, "user_id": "alice", "app_id": before["chat_app_id"], "workflow_name": "AppReview",
        "run_build_binding": case.binding.model_dump(), "status": WorkflowStatus.IN_PROGRESS,
        "trigger_meta": {"source_artifact_version_id": case.draft.parent_build_record_id},
        "artifact_version_id": case.draft.id, "lifecycle_state": "needs_revision",
    })
    # A failed inline turn can open AppReview before the owner chooses Revalidate.
    selected = await case.host.service.update_build_status(
        owner_user_id="alice", build_registry_id=case.binding.build_registry_id, status="needs_revision",
        expected_build_id=case.binding.build_id, expected_artifact_version_id=case.draft.id,
        expected_lifecycle_state="needs_revision", expected_active_chat_id=None,
        active_chat_id=chat, active_workflow_id="AppReview",
    )
    assert selected["success"]
    if damage:
        await sessions.update_one({"_id": chat}, {"$set": {damage: "unrelated"}})
    session = await sessions.find_one({"_id": chat})
    assigned = await case.registry()
    response = await case.request("revalidate")
    if damage:
        assert response.status_code == 409
        assert (await case.request("accept")).status_code == 409
        assert await case.registry() == assigned
    else:
        assert response.status_code == 200
        reviewed = await case.registry()
        assert reviewed["lifecycle_state"] == "review"
        for row in (reviewed, reviewed["current_build_run"]):
            assert row["active_chat_id"] == chat and row["active_workflow_id"] == "AppReview"
        assert (await case.request("accept")).status_code == 200
        assert (await case.request("promote")).status_code == 200
    assert await sessions.find_one({"_id": chat}) == session
    case.validator.assert_awaited_once()


async def test_inline_retry_leaves_ordinary_acceptance_of_an_earlier_review_alone(inline_retry):
    from mozaiksai.hosts import studio

    case = inline_retry
    assert (await case.request("revalidate")).status_code == 200
    reviewed = await case.registry()
    # A subsequent edit can fail without ever producing another draft.
    later = await case.host.service.begin_refinement_run(
        owner_user_id="alice", app_id=reviewed["chat_app_id"],
        build_registry_id=case.binding.build_registry_id, workflow_name="AppGenerator",
    )
    await studio._complete_inline_refinement(
        binding=later, user_id="alice", result=SimpleNamespace(status="failed", metadata={}),
    )
    failed = await case.registry()
    assert failed["lifecycle_state"] == "needs_revision"
    assert not failed["current_build_run"].get("artifact_version_id")
    assert (await case.request("accept")).status_code == 200
    assert await case.registry() == failed
    assert (await case.request("promote")).status_code == 409
    case.validator.assert_awaited_once()


async def test_inline_retry_refuses_rejection_during_lineage_verification(inline_retry, monkeypatch):
    from mozaiksai.hosts import studio

    case = inline_retry
    before = await case.registry()
    check = studio._require_current_build_in_lineage

    async def reject_after_pass(*args, **kwargs):
        await check(*args, **kwargs)
        await case.versions.update_one(
            {"_id": case.draft.id, "validation_status": "passed"}, {"$set": {"lifecycle_status": "archived"}},
        )

    monkeypatch.setattr(studio, "_require_current_build_in_lineage", reject_after_pass)
    assert (await case.request("revalidate")).status_code == 409
    assert (await case.versions.find_one({"_id": case.draft.id}))["lifecycle_status"] == "archived"
    assert await case.registry() == before
