"""Real-Mongo proofs for the server-owned session field boundary.

The immutable run identity, the run/build binding, and the terminal build
receipt are lifecycle authority: only the privileged, lease-fenced server
write path may install or replace them. Every generic session write path —
creation with extra_fields, model/tool-authored context persistence, and the
replay merge — must reject or drop them with detection, so an injected value
can never reach the persisted session document through a generic API.
"""
from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

import mozaiksai.core.runtime.persistence.distributed_lock as dl
from mozaiksai.core.data.persistence.persistence_manager import (
    SERVER_OWNED_SESSION_FIELDS,
    AG2PersistenceManager,
    PersistenceManager,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("MOZAIKS_RUN_REAL_MONGO_TESTS") != "1",
    reason="set MOZAIKS_RUN_REAL_MONGO_TESTS=1 for real Mongo session-field tests",
)

_MONGO_URI = os.environ.get("MONGO_URI", "mongodb://127.0.0.1:27017")
_APP_ID = "app-server-owned"
_WORKFLOW = "AppGenerator"

_INJECTED = {
    "platform_user_email": "forged@example.test",
    "workflow_run_id": "wfrun_attacker",
    "run_build_binding": {"build_id": "stolen", "forged": True},
    "build_terminal_receipt": {"kind": "success", "forged": True},
    "workflow_result_grant": {"untrusted": True},
    "workflow_result_grant.subject": {"untrusted": True},
    "journey_parent_chat_id": "untrusted_chat",
    "journey_parent_chat_id.suffix": "untrusted_chat",
    "retry_plan_source": {"chat_id": "untrusted"},
    "retry_plan_source.chat_id": "untrusted",
}


class _TestDatabaseClient:
    def __init__(self, client: AsyncIOMotorClient, database_name: str) -> None:
        self._client = client
        self._database_name = database_name

    def __getitem__(self, _name: str):
        return self._client[self._database_name]


def _pm(client: AsyncIOMotorClient, database_name: str) -> AG2PersistenceManager:
    pm = AG2PersistenceManager()
    pm.persistence = PersistenceManager()
    pm.persistence.client = _TestDatabaseClient(client, database_name)
    return pm


@pytest.mark.asyncio
async def test_owned_artifact_read_matches_durable_session_identity_real_mongo() -> None:
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        scope = {"app_id": _APP_ID, "user_id": "designer", "workflow_name": _WORKFLOW, "chat_id": "draft"}
        await pm.create_chat_session(**scope)
        assert await pm.fetch_owned_workflow_artifact(**scope) is None

        artifact = {"tool_call_id": "design-1", "display": "artifact", "tool_name": "present_design",
                    "component_type": "Design", "workflow_name": _WORKFLOW, "payload": {"document_id": "page-1"}}
        assert await pm.update_last_artifact(chat_id="draft", app_id=_APP_ID, artifact=artifact)
        result = await pm.fetch_owned_workflow_artifact(**scope)
        assert result is not None
        assert {key: result[key] for key in artifact} == artifact
        assert set(result) == set(artifact) | {"updated_at"}
        for key in scope:
            assert await pm.fetch_owned_workflow_artifact(**{**scope, key: "other"}) is None
            assert await pm.fetch_owned_workflow_artifact(**{**scope, key: ""}) is None

        artifact["tool_call_id"] = "design-2"
        assert await pm.update_last_artifact(chat_id="draft", app_id=_APP_ID, artifact=artifact)
        assert (await pm.fetch_owned_workflow_artifact(**scope))["tool_call_id"] == "design-2"
    finally:
        await client.drop_database(database_name)
        client.close()


async def _seed_session(pm: AG2PersistenceManager, chat_id: str) -> None:
    coll = await pm._coll()
    await coll.insert_one(
        {
            "_id": chat_id,
            "chat_id": chat_id,
            "app_id": _APP_ID,
            "workflow_name": _WORKFLOW,
            "user_id": "user-1",
            "status": "active",
            "messages": [],
            "session_version": 1,
        }
    )


def _assert_clean(doc: dict) -> None:
    for key in SERVER_OWNED_SESSION_FIELDS:
        assert key not in doc, f"server-owned field {key!r} leaked into storage"


@pytest.mark.asyncio
async def test_create_chat_session_rejects_server_owned_extra_fields_real_mongo() -> None:
    """Generic creation is a direct caller write: injection is rejected
    outright and no session document is created at all (fail closed)."""
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    chat_id = f"chat_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        for key, value in _INJECTED.items():
            with pytest.raises(ValueError, match="server-owned"):
                await pm.create_chat_session(
                    chat_id,
                    app_id=_APP_ID,
                    workflow_name=_WORKFLOW,
                    user_id="user-1",
                    extra_fields={"parent_chat_id": "ok", key: value},
                )
            assert await (await pm._coll()).find_one({"_id": chat_id}) is None
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_create_chat_session_rejects_reserved_fields_for_existing_session_real_mongo() -> None:
    """A request carrying a reserved key is invalid independent of session
    existence: against an existing session it must reject deterministically,
    never return the idempotent success, and must leave the existing document
    byte-equivalent."""
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    chat_id = f"chat_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        await pm.create_chat_session(
            chat_id,
            app_id=_APP_ID,
            workflow_name=_WORKFLOW,
            user_id="user-1",
            extra_fields={"parent_chat_id": "chat_parent"},
        )
        before = await (await pm._coll()).find_one({"_id": chat_id})
        assert before is not None

        # Reserved only, and benign + reserved: both reject against the
        # existing session with zero mutation.
        for fields in (
            {"workflow_run_id": "wfrun_attacker"},
            {"journey_key": "genesis", "run_build_binding": {"forged": True}},
        ):
            with pytest.raises(ValueError, match="server-owned"):
                await pm.create_chat_session(
                    chat_id,
                    app_id=_APP_ID,
                    workflow_name=_WORKFLOW,
                    user_id="user-1",
                    extra_fields=fields,
                )
            after = await (await pm._coll()).find_one({"_id": chat_id})
            assert after == before

        # Benign-only against the existing session keeps the idempotent
        # early-return behavior: success, zero mutation.
        await pm.create_chat_session(
            chat_id,
            app_id=_APP_ID,
            workflow_name=_WORKFLOW,
            user_id="user-1",
            extra_fields={"journey_key": "genesis"},
        )
        after = await (await pm._coll()).find_one({"_id": chat_id})
        assert after == before
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_create_chat_session_benign_extra_fields_unaffected_real_mongo() -> None:
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    chat_id = f"chat_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        await pm.create_chat_session(
            chat_id,
            app_id=_APP_ID,
            workflow_name=_WORKFLOW,
            user_id="user-1",
            extra_fields={"parent_chat_id": "chat_parent", "journey_key": "genesis"},
        )
        doc = await (await pm._coll()).find_one({"_id": chat_id})
        assert doc is not None
        assert doc["parent_chat_id"] == "chat_parent"
        assert doc["journey_key"] == "genesis"
        _assert_clean(doc)
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_generic_context_persistence_drops_server_owned_fields_real_mongo() -> None:
    """Model/tool-authored context updates flow through persist_context_variables:
    reserved keys are dropped with detection and never reach the document."""
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    chat_id = f"chat_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        await _seed_session(pm, chat_id)

        await pm.persist_context_variables(
            chat_id=chat_id,
            app_id=_APP_ID,
            workflow_name=_WORKFLOW,
            variables={**_INJECTED, "app_download_ready": True},
        )
        # Dotted variants of reserved keys are undeclared context variables:
        # the workflow-declared persistence policy drops them, so they can
        # never materialize or mutate a reserved field through nesting.
        await pm.persist_context_variables(
            chat_id=chat_id,
            app_id=_APP_ID,
            workflow_name=_WORKFLOW,
            variables={"workflow_run_id.nested": "x", "run_build_binding.build_id": "y"},
        )

        doc = await (await pm._coll()).find_one({"_id": chat_id})
        assert doc is not None
        _assert_clean(doc)
        assert "workflow_run_id.nested" not in doc
        assert "run_build_binding.build_id" not in doc

        fetched = await pm.fetch_chat_session_extra_context(
            chat_id=chat_id, app_id=_APP_ID, workflow_name=_WORKFLOW
        )
        _assert_clean(fetched)
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_privileged_setter_writes_and_replay_returns_real_mongo() -> None:
    """The privileged writer is the single durable path; the replay merge
    preserves server-owned fields past workflow-declared context policy."""
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    chat_id = f"chat_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        await _seed_session(pm, chat_id)

        receipt = {"kind": "failure", "workflow_run_id": "wfrun_legit"}
        binding = {
            "build_registry_id": "appreg_legit", "target_app_id": "target_legit",
            "build_id": "build_wfrun_legit", "phase": "genesis",
        }
        await pm.persist_server_owned_session_fields(
            chat_id=chat_id,
            app_id=_APP_ID,
            workflow_name=_WORKFLOW,
            user_id="user-1",
            fields={
                "workflow_run_id": "wfrun_legit",
                "build_terminal_receipt": receipt,
                "run_build_binding": binding,
            },
        )

        fetched = await pm.fetch_chat_session_extra_context(
            chat_id=chat_id, app_id=_APP_ID, workflow_name=_WORKFLOW
        )
        assert fetched.get("workflow_run_id") == "wfrun_legit"
        assert fetched.get("build_terminal_receipt") == receipt
        assert fetched.get("run_build_binding") == binding
        assert not await pm.fetch_chat_session_extra_context(
            chat_id=chat_id, app_id=_APP_ID, workflow_name=_WORKFLOW, user_id="other-user",
        )
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_build_binding_is_owned_and_write_once_real_mongo() -> None:
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    chat_id = f"chat_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        await _seed_session(pm, chat_id)
        binding = {
            "build_registry_id": "appreg_legit", "target_app_id": "target_legit",
            "build_id": "build_legit", "phase": "genesis",
        }

        async def write(value, user_id="user-1"):
            await pm.persist_server_owned_session_fields(
                chat_id=chat_id, app_id=_APP_ID, workflow_name=_WORKFLOW,
                user_id=user_id, fields={"run_build_binding": value},
            )

        with pytest.raises(RuntimeError, match="scoped session"):
            await write(binding, user_id="other-user")
        results = await asyncio.gather(
            write(binding), write({**binding, "target_app_id": "other_target"}),
            return_exceptions=True,
        )
        assert sum(isinstance(result, RuntimeError) for result in results) == 1
        persisted = (await (await pm._coll()).find_one({"_id": chat_id}))["run_build_binding"]
        await write(persisted)
        with pytest.raises(RuntimeError, match="build binding conflicts"):
            await write({**persisted, "build_id": "replacement_build"})
        assert (await (await pm._coll()).find_one({"_id": chat_id}))["run_build_binding"] == persisted
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_owner_targets_resume_independently_real_mongo() -> None:
    from mozaiksai.core.session.router import SessionRouter

    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        for target in ("tracker", "shop"):
            await _seed_session(pm, f"chat_{target}")
            await pm.persist_server_owned_session_fields(
                chat_id=f"chat_{target}", app_id=_APP_ID, user_id="user-1", workflow_name=_WORKFLOW,
                fields={"run_build_binding": {
                    "build_registry_id": f"appreg_{target}", "target_app_id": target,
                    "build_id": f"build_{target}", "phase": "genesis",
                }},
            )
        router = SessionRouter(persistence=pm)
        snapshots = []
        for target in ("tracker", "shop"):
            scoped = router.for_target(target)
            resolved = await scoped.resolve_resume(
                app_id=_APP_ID, user_id="user-1", requested_chat_id=f"chat_{target}",
                requested_workflow_id=_WORKFLOW,
            )
            assert resolved["chat_id"] == f"chat_{target}"
            assert resolved["session_state"]["target_app_id"] == target
            snapshots.append(resolved["session_state"])
        assert snapshots[0]["session_id"] != snapshots[1]["session_id"]
        assert (await router.get_session_snapshot(app_id=_APP_ID, user_id="user-1"))["current_chat_id"] is None
        for target in ("tracker", "shop"):
            assert (await router.for_target(target).get_session_snapshot(
                app_id=_APP_ID, user_id="other-owner",
            ))["current_chat_id"] is None
        tracker = router.for_target("tracker")
        with pytest.raises(ValueError, match="not available in this target"):
            await tracker.resolve_resume(
                app_id=_APP_ID, user_id="user-1", requested_chat_id="chat_shop", requested_workflow_id=_WORKFLOW,
            )
        # Resume is a read: neither the resumes above nor the refused one persisted target state,
        # and the tracker scope still resumes its own chat.
        assert (await tracker.get_session_snapshot(app_id=_APP_ID, user_id="user-1"))["current_chat_id"] is None
        resumed = await tracker.resolve_resume(
            app_id=_APP_ID, user_id="user-1", requested_chat_id="chat_tracker", requested_workflow_id=_WORKFLOW,
        )
        assert resumed["chat_id"] == "chat_tracker"
        assert resumed["session_state"]["target_app_id"] == "tracker"
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_privileged_setter_rejects_non_reserved_keys_real_mongo() -> None:
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    chat_id = f"chat_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        await _seed_session(pm, chat_id)
        with pytest.raises(ValueError, match="not a server-owned session field"):
            await pm.persist_server_owned_session_fields(
                chat_id=chat_id,
                app_id=_APP_ID,
                workflow_name=_WORKFLOW,
                fields={"app_download_ready": True},
            )
        doc = await (await pm._coll()).find_one({"_id": chat_id})
        assert doc is not None
        assert "app_download_ready" not in doc
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_privileged_setter_fails_closed_on_missing_session_real_mongo() -> None:
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        with pytest.raises(RuntimeError, match="scoped session was not found"):
            await pm.persist_server_owned_session_fields(
                chat_id=f"chat_missing_{uuid4().hex}",
                app_id=_APP_ID,
                workflow_name=_WORKFLOW,
                fields={"workflow_run_id": "wfrun_x"},
            )
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_privileged_setter_is_lease_fenced_real_mongo() -> None:
    """A worker whose chat execution lease was lost to a successor cannot
    replace the successor run's lifecycle authority through the privileged
    writer — the write is refused before touching Mongo."""
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    chat_id = f"chat_{uuid4().hex}"
    resource = dl.chat_lock_resource(_APP_ID, chat_id)
    try:
        pm = _pm(client, database_name)
        await _seed_session(pm, chat_id)

        lease = dl.ChatLease(
            resource=resource,
            holder_id="stale-worker",
            mode=dl.ChatLockMode.REQUIRED,
            collection=None,
            ttl_seconds=60,
        )
        lease._mark_lost("superseded by successor")
        dl._process_leases[resource] = lease

        with pytest.raises(dl.ChatLeaseLostError):
            await pm.persist_server_owned_session_fields(
                chat_id=chat_id,
                app_id=_APP_ID,
                workflow_name=_WORKFLOW,
                fields={"workflow_run_id": "wfrun_stale_takeover"},
            )
        doc = await (await pm._coll()).find_one({"_id": chat_id})
        assert doc is not None
        _assert_clean(doc)
    finally:
        dl._process_leases.pop(resource, None)
        await client.drop_database(database_name)
        client.close()


def test_reserved_key_set_is_exactly_the_server_authority_fields() -> None:
    assert SERVER_OWNED_SESSION_FIELDS == {
        "platform_user_email",
        "build_terminal_receipt",
        "run_build_binding",
        "workflow_run_id",
        "workflow_run_model",
        "workflow_result_grant",
        "journey_parent_chat_id",
        "retry_plan_source",
    }


@pytest.mark.asyncio
async def test_journey_parent_is_bound_at_creation_and_excluded_from_workflow_context() -> None:
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        scope = {"app_id": _APP_ID, "user_id": "owner", "workflow_name": _WORKFLOW, "chat_id": "child"}
        await pm.create_chat_session(**scope, journey_parent_chat_id="parent")
        await pm.create_chat_session(**scope, journey_parent_chat_id="parent")
        with pytest.raises(ValueError, match="Cannot replace"):
            await pm.create_chat_session(**scope, journey_parent_chat_id="other")
        with pytest.raises(ValueError, match="only be bound"):
            await pm.persist_server_owned_session_fields(**scope, fields={"journey_parent_chat_id": "other"})
        coll = await pm._coll()
        assert (await coll.find_one({"_id": "child"}))["journey_parent_chat_id"] == "parent"
        assert "journey_parent_chat_id" not in await pm.fetch_chat_session_extra_context(**scope)
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_retry_plan_is_bound_at_creation_and_only_projected_as_runtime_input() -> None:
    from mozaiksai.core.session.build_binding import RetryPlanSource

    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        scope = {"app_id": _APP_ID, "user_id": "owner", "workflow_name": _WORKFLOW, "chat_id": "retry"}
        source = RetryPlanSource(chat_id="failed", plan_sha256="a" * 64, dispatch_sha256="b" * 64)
        await pm.create_chat_session(**scope, journey_parent_chat_id="workflow", retry_plan_source=source)
        await pm.create_chat_session(**scope, journey_parent_chat_id="workflow", retry_plan_source=source)
        other = source.model_copy(update={"plan_sha256": "c" * 64})
        with pytest.raises(ValueError, match="Cannot replace"):
            await pm.create_chat_session(**scope, journey_parent_chat_id="workflow", retry_plan_source=other)
        with pytest.raises(ValueError, match="only be bound"):
            await pm.persist_server_owned_session_fields(**scope, fields={"retry_plan_source": other.model_dump()})
        assert (await pm.fetch_chat_session_extra_context(**scope))["retry_plan_source"] == source.model_dump()
    finally:
        await client.drop_database(database_name)
        client.close()


@pytest.mark.asyncio
async def test_manual_review_and_handoff_metadata_do_not_authorize_a_result() -> None:
    client = AsyncIOMotorClient(_MONGO_URI)
    database_name = f"mozaiks_boundary_test_{uuid4().hex}"
    try:
        pm = _pm(client, database_name)
        for source in ("manual", "transition", "module_event"):
            chat_id = f"{source}_{uuid4().hex}"
            await pm.create_chat_session(
                chat_id, app_id=_APP_ID, user_id="user-1", workflow_name=_WORKFLOW,
                extra_fields={"trigger_meta": {"trigger_source": source, "workflow_result_grant": {"untrusted": True}},
                              "source_event": {"id": "evt-1", "type": "domain.tasks.created"}},
            )
            with pytest.raises(PermissionError, match="No workflow result"):
                await pm.read_workflow_result_grant(app_id=_APP_ID, chat_id=chat_id, user_id="user-1", workflow=_WORKFLOW)
    finally:
        await client.drop_database(database_name)
        client.close()
