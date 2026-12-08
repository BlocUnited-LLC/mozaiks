"""Real-Mongo continuation for the scratch Reading List assembly rehearsal."""
import logging
import os
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import ServerSelectionTimeoutError

from factory_app.workflows._shared.workflow_integration import canonical_workflow_file_map
from mozaiksai.core.data.persistence.persistence_manager import (
    AG2PersistenceManager, _context_authority_policy_for_workflow,
)
from mozaiksai.core.events.unified_event_dispatcher import UnifiedEventDispatcher
from mozaiksai.core.runtime.app.loader import AppLoader
from mozaiksai.core.runtime.composition.module_event_router import ModuleEventRouter
from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor
from mozaiksai.core.runtime.composition.reaction_idempotency_store import ReactionIdempotencyStore
from mozaiksai.core.runtime.composition.workflow_trigger_guard import WorkflowTriggerGuard
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.outputs.runtime_events import emit_validated_agent_output
from mozaiksai.core.workflow.outputs.structured import invalidate_workflow_structured_outputs, load_workflow_structured_outputs
from mozaiksai.core.workflow.workflow_manager import workflow_manager
from tests.test_workflow_result_roundtrip import APP, _TenantRateLimiter


async def verify_reading_list_persistence(root, record, data_contract, auth, monkeypatch, *, preflight=False):
    from mozaiksai.hosts import platform

    uri = os.environ["MONGO_URI"]
    address = urlsplit(uri)
    assert address.scheme == "mongodb" and address.hostname == "127.0.0.1"
    assert not address.username and not address.password and not address.query
    workflow, agent, event = "ReadingPlan", "ResultAgent", "domain.books.book_created"
    for path, text in canonical_workflow_file_map(record).items():
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")
    (root / "app.json").write_text('{"appName":"Reading List"}', encoding="utf-8")
    folder = root / "workflows"
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(folder))
    monkeypatch.setenv("MOZAIKS_APP_PATH", str(root))
    for key in ("_workflows", "_workflow_paths", "_config_cache"):
        monkeypatch.setattr(workflow_manager, key, {})
    monkeypatch.setattr(workflow_manager, "workflows_base_path", folder)
    assert not workflow_manager.reload_workflow(workflow).get("error")
    invalidate_workflow_structured_outputs(workflow)
    app = await AppLoader.load(str(root))
    assert not app.failed_module_names and any(module.name == "books" for module in app.modules)
    routes = platform._load_workflow_capability_routes(root)
    assert "books.reading_plan" in routes
    print("production_loader_and_routes_verified=true")
    client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=750 if preflight else 3000)
    if preflight:
        try:
            await client.admin.command("ping")
        except ServerSelectionTimeoutError:
            print("expected_local_mongo_connection_absent=true")
            return
        finally:
            client.close()
        raise AssertionError("The no-service preflight unexpectedly reached MongoDB")
    database = "mz_reading_fixture_" + uuid4().hex
    sessions = client[database]["ChatSessions"]

    async def scoped_sessions(_):
        return sessions

    try:
        await client.admin.command("ping")
        monkeypatch.setattr(AG2PersistenceManager, "_coll", scoped_sessions)
        dispatcher = UnifiedEventDispatcher()
        monkeypatch.setattr("mozaiksai.core.events.unified_event_dispatcher.get_event_dispatcher", lambda: dispatcher)
        executor = ModuleExecutor(data_contract=data_contract, persistence_client=client,
                                  persistence_database=database, event_emitter=dispatcher.emit)
        for module in app.modules:
            executor.register_loaded_module(module)
        guard = WorkflowTriggerGuard(claim_store=ReactionIdempotencyStore(database_name=database, client=client),
                                     rate_limiter=_TenantRateLimiter())

        async def invoke(capability, envelope, subscription):
            assert envelope.get("type") == event and envelope.get("id")
            return await platform._invoke_workflow_capability(
                capability_id=capability, source_event=envelope, subscription=subscription,
                routes=routes, trigger_guard=guard, auto_start=False)

        router = ModuleEventRouter(app.modules, capability_invoker=invoke, data_contract=data_contract)
        router.register(dispatcher)
        registry = SimpleNamespace(module_executor=executor)
        monkeypatch.setattr(platform.app.state, "executor_registry", registry, raising=False)
        http = auth.client().app
        http.state.executor_registry = registry
        http.state.module_action_surfaces = {"books": {"create_book": "public", "list_books": "public",
                                                       "apply_reading_plan_result": "internal"}}
        def reader_permissions(**kwargs):
            if kwargs["app_id"] != APP or kwargs["module_name"] != "books" or kwargs["user_id"] not in {"owner", "other"}:
                return []
            return ["books.create_book", "books.list_books"]
        auth.hooks.register_bundle({"module_permission_resolver": reader_permissions}, source="reading-list-fixture")
        owner = auth.token("owner", "workspace")
        other = auth.token("other", "workspace")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=http), base_url="http://test") as api:
            for account in (owner, other):
                created = await api.post("/api/modules/books/create_book", headers=account,
                                         json={"book_id": "same-book-key", "title": "Fixture book"})
                assert created.status_code == 200
            rows = await sessions.find({"workflow_name": workflow}).to_list(None)
            assert {row["user_id"] for row in rows} == {"owner", "other"}
            selected, = [row for row in rows if row["user_id"] == "owner"]
            assert selected["trigger_meta"]["event_type"] == event and selected["trigger_meta"]["source_event_id"]
            grant = selected["workflow_result_grant"]
            assert grant["subject"]["user_id"] == "owner" and grant["subject"]["record_id"] == "same-book-key"
            policy = _context_authority_policy_for_workflow(workflow)
            definitions = workflow_manager.get_config(workflow)["context_variables"]["definitions"]
            bound = ContextVariablesBridge({
                **{key: spec["source"]["default"] for key, spec in definitions.items()},
                "user_id": "owner", "app_id": APP, "chat_id": selected["_id"],
            }, authority_policy=policy)
            bound._bind_run((workflow, APP, selected["_id"]), policy)
            _, schemas = load_workflow_structured_outputs(workflow)
            plan = "Read one chapter on Saturday."
            await emit_validated_agent_output(
                current_agent_name=agent, last_reply={"reading_plan": plan}, workflow_name=workflow,
                chat_id=selected["_id"], app_id=APP, user_id="owner", turn_sequence=1,
                context_vars_dict=bound.snapshot(), context_bridge=bound, structured_registry=schemas,
                auto_tool_agents={agent}, wf_logger=logging.getLogger(__name__))
            collection = client[database][grant["subject"]["physical_collection"]]
            row = await collection.find_one({"reading_plan": plan})
            assert row["user_id"] == "owner"
            assert row["_mz_workflow_result"]["receipt"]["invocation_id"] == grant["invocation_id"]
            for account, expected in ((owner, plan), (other, None)):
                read = await api.get("/api/modules/books/list_books", headers=account)
                assert read.status_code == 200
                item, = read.json()["items"]
                assert item.get("reading_plan") == expected
                assert "_mz_workflow_result" not in item
            denied = await api.post("/api/modules/books/apply_reading_plan_result", headers=other,
                                    json={"reading_plan": "Reject"})
            assert denied.status_code in {403, 404}
            print('reading_plan_typed_result_persisted=true')
    finally:
        invalidate_workflow_structured_outputs(workflow)
        try:
            await client.drop_database(database)
            assert database not in await client.list_database_names()
            print("owned_reading_list_database_absent=true")
        finally:
            client.close()
