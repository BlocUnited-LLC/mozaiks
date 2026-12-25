"""Exercise approval finalization at the ASGI boundary with an actual MongoDB."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from motor.motor_asyncio import AsyncIOMotorClient

from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE, RuntimeCollections
from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
from mozaiksai.core.transport.simple_transport import SimpleTransport
from mozaiksai.core.transport.ui_tools import project_ui_tool_response_state
from mozaiksai.core.workflow.context.adapter import create_context_container
from mozaiksai.core.workflow.context.derived import DerivedContextManager
from mozaiksai.core.workflow.context.schema import load_context_variables_config
from mozaiksai.core.workflow.ui_tools import use_ui_tool
from tests import test_persistence_manager_lifecycle_real_mongo as lifecycle
from tests import test_ui_response_ownership as ownership

harness = ownership.harness
mongo_uri = lifecycle.mongo_uri
pytestmark = pytest.mark.skipif(
    os.getenv("MOZAIKS_RUN_REAL_MONGO_TESTS") != "1" and os.getenv("MOZAIKS_REQUIRE_REAL_MONGO") != "1",
    reason="real Mongo approval test requires an isolated test database",
)


class _LoseConfirmation(httpx.ASGITransport):
    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        try:
            await response.aread()
            assert response.status_code == 200
            assert response.json() == {"status": "success"}
        finally:
            await response.aclose()
        raise httpx.ReadError("lost after server success", request=request)


@pytest.mark.asyncio
@pytest.mark.flaky(reruns=0)  # Never mask a lost or duplicated approval with a second attempt.
@pytest.mark.parametrize("display", ["inline", "artifact"])
async def test_approval_survives_lost_client_confirmation(harness, mongo_uri, monkeypatch, display):
    uid = uuid4().hex
    app, chat, workflow = f"approval-{uid}", f"chat-{uid}", "DesignDocs"
    scope = {"_id": chat, "app_id": app, "user_id": "owner", "workflow_name": workflow}
    harness.principal = ownership._principal(app_id=app, chat_id=chat)
    t = harness.transport
    del t._finalize_tool_call_response  # Unmask the actual UIToolsMixin method.
    pm = AG2PersistenceManager()
    t._get_or_create_persistence_manager.return_value = pm
    t.connections[chat] = {"app_id": app, "user_id": "owner", "workflow_name": workflow}
    t._resolve_chat_context = AsyncMock(return_value=(app, workflow))
    monkeypatch.setattr(SimpleTransport, "get_instance", AsyncMock(return_value=t))
    monkeypatch.setattr(type(t), "get_instance", AsyncMock(return_value=t), raising=False)
    registered = asyncio.Event()

    def on_registered(chat_id):
        assert chat_id == chat
        registered.set()
        return False

    t.release_spawn_permit = on_registered
    emitted = []

    async def observe(event, chat_id):
        emitted.append((chat_id, event))

    t.send_event_to_ui = observe
    context = create_context_container(initial={})
    context._mozaiks_context_definitions = load_context_variables_config({
        "definitions": {"approved": {"type": "boolean", "source": {
            "type": "state", "default": False,
            "triggers": [{"type": "ui_response", "tool": "ApprovalCard", "response_key": "approved"}],
        }}},
        "agents": {},
    }).definitions
    manager = DerivedContextManager(workflow, {}, context)
    dispatches = []
    manager.add_listener(dispatches.append)
    t._derived_context_managers[chat] = manager
    updates = []
    update = pm.update_tool_call_state

    async def observe_write(**kwargs):
        saved = await update(**kwargs)
        if kwargs.get("require_pending"):
            key = (kwargs["chat_id"], kwargs["event_id"])
            updates.append((
                key, kwargs["app_id"], saved, kwargs["status"], kwargs["completed"],
                t.pending_tool_call_responses[key].done(), len(dispatches),
            ))
        return saved

    monkeypatch.setattr(pm, "update_tool_call_state", observe_write)
    reader = AsyncIOMotorClient(mongo_uri, serverSelectionTimeoutMS=3000)
    sessions = reader[SYSTEM_DATABASE][RuntimeCollections.CHAT_SESSIONS]
    task = None
    try:
        await pm.create_chat_session(chat, app, workflow_name=workflow, user_id="owner")
        task = asyncio.create_task(use_ui_tool(
            "ApprovalCard", {"review_id": uid}, chat_id=chat, workflow_name=workflow, display=display,
        ))
        task.add_done_callback(lambda _: registered.set())
        await asyncio.wait_for(registered.wait(), timeout=5)
        if task.done():
            task.result()  # Surface an emission error instead of a timeout.
            pytest.fail("Approval returned before a response")
        [(owner_chat, event)] = emitted
        assert owner_chat == chat and event["display"] == display
        event_id = event["tool_call_id"]
        key = (chat, event_id)
        path = pm._workflow_tool_call_storage_key(event_id)

        async def read():
            doc = await sessions.find_one(scope, {"workflow_ui_state.tool_calls": 1})
            assert doc is not None
            record = doc["workflow_ui_state"]["tool_calls"][path]
            assert record["tool_call_id"] == event_id
            assert record["payload"]["review_id"] == uid
            assert record["display"] == display and record["tool_name"] == "ApprovalCard"
            return record

        pending = await read()
        assert project_ui_tool_response_state(pending, chat_id=chat, transport=t)["response_available"] is True
        assert pending["awaiting_response"] is True and pending["tool_call_completed"] is False
        assert pending["tool_call_status"] == "pending" and not dispatches
        decision = {"approved": True, "action": "approve", "review_id": uid}
        lost = _LoseConfirmation(app=harness.app)
        async with httpx.AsyncClient(transport=lost, base_url="http://test") as client:
            with pytest.raises(httpx.ReadError, match="lost after server success"):
                await client.post("/api/tool-call/respond", json={"event_id": event_id, "response_data": decision})

        assert await asyncio.wait_for(task, timeout=5) == {**decision, "ui_event_id": event_id}
        assert len(dispatches) == 1
        saved = await read()
        artifact = display == "artifact"
        assert saved["tool_call_status"] == ("dismissed" if artifact else "completed")
        assert saved["tool_call_completed"] is True
        assert project_ui_tool_response_state(saved, chat_id=chat, transport=t)["response_available"] is False
        assert saved["completed_at"]
        if not artifact:
            assert saved["responded_at"]

        assert (await ownership._http(harness, event_id=event_id, response_data=decision)).status_code == 200
        assert (await ownership._http(harness, event_id="unbound")).status_code == 404
        harness.principal = ownership._principal("other", app_id=app, chat_id=chat)
        assert (await ownership._http(harness, event_id=event_id, response_data=decision)).status_code == 404

        # Bypass the transport cache. The Mongo predicate must also reject this same event.
        fresh = AG2PersistenceManager()
        collection = await fresh._coll()
        receipts = []

        async def record_update(query, changes):
            result = await collection.update_one(query, changes)
            receipts.append((query, result.acknowledged, result.matched_count))
            return result

        # False alone could also mean the driver raised. Forward to the real collection.
        observed = SimpleNamespace(update_one=record_update)
        monkeypatch.setattr(fresh, "_coll", AsyncMock(return_value=observed))
        assert await fresh.update_tool_call_state(
            chat_id=chat, app_id=app, event_id=event_id, status="cancelled", completed=True, require_pending=True,
        ) is False
        [(query, acknowledged, matches)] = receipts
        assert acknowledged is True and matches == 0
        assert query["_id"] == chat and query["app_id"] == app
        assert query[f"workflow_ui_state.tool_calls.{path}.tool_call_id"] == event_id
        assert await read() == saved
        assert updates == [(key, app, True, "dismissed" if artifact else "responded", artifact, False, 0)]
        assert dispatches == [{"variable": "approved", "value": True, "tool": "ApprovalCard"}]
        assert context.get("approved") is True
        assert not t._buffered_tool_call_responses and not t.pending_tool_call_responses
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            deleted = await sessions.delete_one(scope)
        finally:
            reader.close()
    assert deleted.deleted_count == 1
