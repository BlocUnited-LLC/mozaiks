"""Isolated Commerce recipe qualification with deterministic planning/result fixtures.

The real DesignDocs save/review, AgentGenerator contracts/materialization, app
loader, module permissions/persistence, session router, workflow-input admission,
and journey advancement run unchanged. Model replies and socket transport are
explicit fixtures: this is not live-model or full production-host acceptance.
With --refine the browser runs two additional authenticated checkouts in the
same store. Only the fulfillment threshold changes in the workflow draft.
This scripts a revision without a Studio edit, promotion, or payment.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import importlib.util
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

# Commerce checkout fixture calls. They follow the commerce pack's
# start_checkout and record_checkout_result input schemas: a buyer never names
# a payment provider, and only a MozaiksPay result is recorded.
# tests/test_commerce_workflow_design_recipe.py validates both against the pack.
CHECKOUT_START_PARAMS: dict = {}


def checkout_result_params(order_id: str, run_id: str) -> dict:
    return {"order_id": order_id, "status": "paid", "provider": "mozaikspay",
            "provider_reference": f"fixture-{run_id}"}


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--mongo-uri", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--variant", choices=("standard", "careful"), default="standard")
    parser.add_argument("--refine", action="store_true",
                        help="Script a $100 to $10 fulfillment-only workflow draft in the same Store.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--web-root", type=Path)
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args()
    if args.refine and not __debug__:
        parser.error("--refine requires assertions enabled")
    if args.refine and args.variant != "standard":
        parser.error("--refine starts from the standard listing and fulfillment policy")
    mongo = urlsplit(args.mongo_uri)
    if mongo.scheme != "mongodb" or mongo.hostname not in {"127.0.0.1", "localhost", "::1"} or mongo.username or mongo.password:
        parser.error("--mongo-uri must name an isolated loopback Mongo without credentials")
    return args


def json_value(value):
    return json.loads(json.dumps(value, default=lambda item: item.isoformat() if hasattr(item, "isoformat") else str(item)))


def create_harness(args):
    source_root = Path(__file__).resolve().parents[1]
    runtime_root = args.runtime_root.resolve()
    sys.path.insert(0, str(runtime_root))
    args.output_dir.mkdir(parents=True, exist_ok=False)
    run_id = uuid4().hex[:12]
    database = f"commerce_recipe_{run_id}"
    os.environ.update(MONGO_URI=args.mongo_uri, MOZAIKS_FACTORY_APP_PATH=str(source_root / "factory_app"),
                      MOZAIKS_WORKFLOWS_PATH=str(runtime_root / "factory_app/workflows"),
                      MOZAIKS_APP_DATABASE_NAME=database, LOGS_BASE_DIR=str(args.output_dir / "logs"),
                      USAGE_EVENTS_ENABLED="false", AG2_OTEL_ENABLED="false", OTEL_SDK_DISABLED="true",
                      RUNTIME_PLATFORM_EXTENSIONS="", MOZAIKS_LAUNCH_CONTEXT_PROVIDER="")
    from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.staticfiles import StaticFiles
    globals().update(Request=Request, WebSocket=WebSocket)
    import logging

    import httpx2
    import jwt
    import yaml
    from motor.motor_asyncio import AsyncIOMotorClient

    from factory_app.workflows._shared.artifact_bundle import read_artifact_bundle
    from factory_app.workflows._shared.context_graph.export_context import (
        app_bundle_context_sources,
    )
    from factory_app.workflows._shared.pack_selection import selected_pack_rows
    from factory_app.workflows._shared.workflow_integration import (
        extract_workflow_integration_metadata_from_bundle_entries,
        workflow_integration_metadata_from_artifact,
    )
    from factory_app.workflows.AgentGenerator.tools import (
        mermaid_sequence_diagram as plan_review_tool,
    )
    from factory_app.workflows.AgentGenerator.tools.generate_and_download import (
        _build_pack_zip,
        _register_workflow_bundle_artifact_version,
    )
    from factory_app.workflows.AgentGenerator.tools.pack_metadata import (
        compile_pack_metadata,
        registry_content,
    )
    from factory_app.workflows.AgentGenerator.tools.pattern_selection import pattern_selection
    from factory_app.workflows.AgentGenerator.tools.workflow_quality_gate import (
        materialize_bundle_entries,
        run_workflow_bundle_quality_gate,
    )
    from factory_app.workflows.AppGenerator.tools.app_validation import (
        validate_workflow_integration_contract,
    )
    from factory_app.workflows.AppGenerator.tools.default_runtime_configs import build_app_ai_config
    from factory_app.workflows.AppGenerator.tools.generate_and_download import (
        _register_app_bundle_artifact_version,
    )
    from factory_app.workflows.AppGenerator.tools.module_api_template import get_module_api_template
    from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import (
        materialize_auth_scaffold,
    )
    from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
        resolve_managed_capability_templates,
        verified_pack_data_contracts,
        verified_pack_template_inventory,
    )
    from factory_app.workflows.AppGenerator.tools.save_app_schema import (
        _validate_shell_header_actions,
        _validate_shell_navigation,
        _validate_shell_shortcuts,
    )
    from factory_app.workflows.DesignDocs.tools import save_design_doc
    from factory_app.workflows.DesignDocs.tools.select_capability_packs import (
        select_capability_packs,
    )
    from mozaiks_cli.commands.init import create_scaffold
    from mozaiksai.core.adapters.ag2_knowledge_store import MongoAG2KnowledgeStore
    from mozaiksai.core.adapters.ag2_network_runner import AG2NetworkRunner, AG2NetworkRunnerRequest
    from mozaiksai.core.artifacts.store import BuildRecordStore
    from mozaiksai.core.auth import (
        UserPrincipal,
        optional_user,
        require_any_auth,
        require_user_scope,
    )
    from mozaiksai.core.auth.websocket_auth import WebSocketUser
    from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
    from mozaiksai.core.data.persistence.persistence_manager import (
        SERVER_OWNED_SESSION_FIELDS,
        AG2PersistenceManager,
    )
    from mozaiksai.core.events.unified_event_dispatcher import UnifiedEventDispatcher
    from mozaiksai.core.ports.orchestration import RunStatus
    from mozaiksai.core.runtime.app.loader import AppLoader
    from mozaiksai.core.runtime.app.page_schema import (
        build_page_action_index,
        load_app_page_schemas,
    )
    from mozaiksai.core.runtime.composition.module_authority import ModuleDispatchAuthority
    from mozaiksai.core.runtime.composition.module_event_router import ModuleEventRouter
    from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor, ModuleRequest
    from mozaiksai.core.runtime.composition.platform_hooks import (
        PlatformHookRegistry,
        get_platform_hooks,
    )
    from mozaiksai.core.runtime.composition.reaction_idempotency_store import (
        ReactionIdempotencyStore,
    )
    from mozaiksai.core.runtime.composition.workflow_trigger_guard import (
        MongoWorkflowTriggerRateLimiter,
        WorkflowTriggerGuard,
    )
    from mozaiksai.core.runtime.persistence import PersistencePrincipal
    from mozaiksai.core.semantics.archive import ArchiveEntry, build_deterministic_archive
    from mozaiksai.core.session import launcher
    from mozaiksai.core.session import router as router_module
    from mozaiksai.core.session.persistence import SessionStateStore
    from mozaiksai.core.session.router import SessionRouter
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
    from mozaiksai.core.workflow.context.frozen import detach
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
    from mozaiksai.core.workflow.context.variables import _load_context_async
    from mozaiksai.core.workflow.execution.run_bootstrap import merge_persisted_extra_context
    from mozaiksai.core.workflow.generator_support.code_files import (
        compile_data_contract,
        materialize_data_contract,
    )
    from mozaiksai.core.workflow.generator_support.page_plan_utils import (
        compile_authored_page_files,
    )
    from mozaiksai.core.workflow.generator_support.ui_registry_composition import (
        compose_ui_registry,
    )
    from mozaiksai.core.workflow.orchestration_patterns import _dispatch_agent_packet_output
    from mozaiksai.core.workflow.outputs.structured import get_structured_outputs_for_workflow
    from mozaiksai.core.workflow.pack import journey_orchestrator as journey_module
    from mozaiksai.core.workflow.pack.config import load_global_pack_graph
    from mozaiksai.core.workflow.workflow_manager import workflow_manager
    from mozaiksai.hosts import platform
    from mozaiksai.hosts.routers import modules, shell, workflows
    from mozaiksai.hosts.shell_config import _load_page_schema_routes, _load_ui_route_manifest_pages
    from tests.test_designdocs_monetization_inventory import _context

    fixture_path = source_root / "tests/fixtures/commerce_workflows.py"
    spec = importlib.util.spec_from_file_location("commerce_fixture", fixture_path)
    fixture_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture_module)
    fixture = fixture_module.commerce_workflow_fixture(args.variant)
    client = AsyncIOMotorClient(args.mongo_uri, tz_aware=True, serverSelectionTimeoutMS=5000)
    db = client[database]
    app_id, user_id = f"commerce-fixture-{run_id}", "synthetic-operator"
    permissions = ["commerce.catalog.read", "commerce.catalog.manage", "commerce.inventory.manage",
                   "commerce.orders.read", "commerce.orders.manage", "commerce.checkout.start", "commerce.cart.manage"]
    signing_key = uuid4().hex + uuid4().hex
    claims = {"sub": user_id, "app_id": app_id, "scopes": permissions, "exp": int(time.time()) + 3600}
    token = jwt.encode(claims, signing_key, algorithm="HS256")
    readonly_token = jwt.encode({**claims, "scopes": ["commerce.catalog.read", "commerce.orders.read"]},
                                signing_key, algorithm="HS256")
    customer_scopes = ["commerce.catalog.read", "commerce.cart.manage", "commerce.checkout.start", "commerce.orders.read"]
    customers = {
        actor: jwt.encode({**claims, "sub": actor, "scopes": customer_scopes}, signing_key, algorithm="HS256")
        for actor in ("synthetic-buyer-a", "synthetic-buyer-b") if args.refine
    }
    notices = []  # Observe attempted receipt dispatches only, including the explicit event replay.
    state = {"app_id": app_id, "user_id": user_id, "variant": args.variant, "database": database,
             "selection_status": "not_started", "review": None, "generated": False,
             "results": [], "events": [], "triggers": [], "graph": {"nodes": [], "edges": []},
             "pages": {}, "limitations": [
                 "Planning outputs and model decisions are authored deterministic fixtures; no live provider calls.",
                 "Native AG2 uses an isolated loopback OpenAI-compatible response fixture; no live model reasoning is claimed.",
                 "Event launches are verified independently; unattended BackendOnly journey advancement is not supported by this qualification.",
                 "The FastAPI harness mounts real workflow routes and backend owners; this is not the complete production host/shell.",
                 "Notification delivery is outside this fixture host; no receipt, shipment, payment or refund is sent."]}
    if args.refine:
        state["limitations"].append(
            "Two signed fixture customers use generated pages. A scripted draft and synthetic paid callbacks "
            "do not exercise hosted login, live checkout, a Studio edit, or app activation.")
    review_ready = asyncio.Event()
    review_reply = None
    provider_contexts = {}
    current_workflow = ContextVar("commerce_fixture_workflow", default="")
    review_task = None
    context = _context(monetized=False)
    context.set("run_build_binding", {"build_registry_id": f"registry-{run_id}", "target_app_id": app_id,
                                     "build_id": f"build-{run_id}", "phase": "genesis"})
    context.set("user_id", user_id)
    context.set("chat_id", f"design-{run_id}")
    context.set("concept_overview", "A single-merchant store with independent listing review and paid-order fulfillment review.")
    context.set("concept_blueprint", {"agentic_capabilities": [
        "Review draft listings and paid orders independently; fulfillment consumes the exact completed paid-order review."]})
    workspace = args.output_dir / "workspace"
    owned_tasks = set()
    last_completed = None

    class ScopedPM(AG2PersistenceManager):
        async def _coll(self, name=None):
            return db[name or "ChatSessions"]

    class ScopedBuildStore(BuildRecordStore):
        async def _coll(self, name):
            return db[name]

    class ScopedDesignStore(BuilderArtifactStore):
        async def _collection(self, name):
            return db[name]

    pm = ScopedPM()
    build_store = ScopedBuildStore()
    store = SessionStateStore(pm)
    router = SessionRouter(persistence=pm, store=store)
    orchestrator = journey_module.JourneyOrchestrator()
    dispatcher = UnifiedEventDispatcher()
    transport = SimpleNamespace(connections={}, _background_tasks={})

    async def principal(request: Request):
        raw = request.headers.get("authorization", "")
        if not raw.startswith("Bearer "):
            raise HTTPException(401, "Missing fixture bearer token")
        try:
            data = jwt.decode(raw[7:], signing_key, algorithms=["HS256"])
        except jwt.InvalidTokenError as error:
            raise HTTPException(401, "Invalid fixture bearer token") from error
        subject = data.get("sub")
        customer = subject in customers and request.url.path.startswith("/api/modules/commerce/")
        if data.get("app_id") != app_id or (subject != user_id and not customer):
            raise HTTPException(403, "Fixture scope mismatch")
        return UserPrincipal(user_id=subject, app_id=app_id, email=None, name=None, roles=[],
                             scopes=data["scopes"], raw_claims=data, auth_provenance="token_validated")

    async def use_review(_tool=None, payload=None, **kwargs):
        nonlocal review_reply
        payload = payload if payload is not None else kwargs["payload"]
        review_reply = asyncio.get_running_loop().create_future()
        state["review"] = {**payload, "actions": payload.get("actions") or [
            {"id": "approve", "label": "Approve workflow plan", "variant": "primary", "approved": True,
             "payload": {"review_id": payload["review_id"]}}]}
        review_ready.set()
        return await review_reply

    async def transport_instance():
        return transport

    async def get_conn(chat_id):
        return transport.connections.get(chat_id), transport

    async def send_event(event, chat_id):
        connection = transport.connections.get(chat_id) or {}
        socket = connection.get("websocket")
        if socket is not None:
            await socket.send_json(json_value(event))

    transport._get_or_create_persistence_manager = lambda: pm
    transport.send_event_to_ui = send_event
    orchestrator._get_transport_conn = get_conn

    async def execute_workflow(*, chat_id, workflow_name, **_kwargs):
        nonlocal last_completed
        current_workflow.set(workflow_name)
        row = {"workflow": workflow_name, "chat_id": chat_id, "execution": "native_ag2_loopback_model_fixture"}
        state["results"].append(row)
        try:
            persisted = await pm.fetch_chat_session_extra_context(chat_id=chat_id, app_id=app_id,
                                                                 workflow_name=workflow_name, user_id=user_id)
            server_fields = {key: value for key, value in persisted.items() if key in SERVER_OWNED_SESSION_FIELDS}
            await get_platform_hooks().call_chat_session_fields(app_id=app_id, user_id=user_id,
                workflow_name=workflow_name, chat_id=chat_id, phase="resume", session_fields=server_fields)
            loaded_context = await _load_context_async(workflow_name, app_id,
                runtime_context={**server_fields, "app_id": app_id, "chat_id": chat_id,
                                 "user_id": user_id, "workflow_name": workflow_name}, persisted_context=persisted)
            merge_persisted_extra_context(loaded_context,
                {key: value for key, value in persisted.items() if key not in SERVER_OWNED_SESSION_FIELDS})
            for key, value in {"workflow_name": workflow_name, "app_id": app_id,
                               "chat_id": chat_id, "user_id": user_id}.items():
                loaded_context.set(key, value)
            config = workflow_manager.get_config(workflow_name)
            agents = await factory.create_agents(workflow_name, context_variables=loaded_context)
            bridge = next(iter(agents.values()))._mozaiks_context_bridge
            provider_contexts[workflow_name] = bridge
            structured_registry = get_structured_outputs_for_workflow(workflow_name)
            async def before_packet(agent_name, packet):
                await _dispatch_agent_packet_output(agent_name=agent_name, packet=packet,
                    workflow_name=workflow_name, chat_id=chat_id, app_id=app_id, user_id=user_id,
                    context_bridge=bridge, structured_registry=structured_registry,
                    auto_tool_agents=workflow_manager.get_auto_tool_agents(workflow_name),
                    wf_logger=logging.getLogger("commerce_fixture"))
            result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
                workflow_name=workflow_name, chat_id=chat_id, app_id=app_id, agents=agents,
                transition_rules=config["transition_graph"]["transition_rules"],
                initial_agent_name=config["initial_agent"], initial_message=config["initial_message"],
                context_variables=loaded_context.to_dict(), structured_registry=structured_registry,
                context_authority_policy=loaded_context._mozaiks_context_authority_policy,
                max_turns=8, idle_timeout_seconds=30, agent_output_handler=before_packet,
                knowledge_store=MongoAG2KnowledgeStore(app_id=app_id, chat_id=chat_id,
                    collection=db.AG2Heads, chunks_collection=db.AG2Chunks)))
            if result.status is not RunStatus.COMPLETED:
                raise ValueError(f"Native AG2 failed: {result.error}; reason={result.close_reason}")
            output = result.structured_outputs[-1]["structured_data"]
            values = {key: value for key, value in result.context_variables.items()
                      if config["context_variables"]["definitions"].get(key, {}).get("persisted")}
            await pm.persist_context_variables(chat_id=chat_id, app_id=app_id, workflow_name=workflow_name, variables=values)
            await pm.mark_chat_completed(chat_id, app_id=app_id)
            row.update(status="completed", output=output, workflow_inputs=detach(bridge.get("workflow_inputs")))
            last_completed = {"chat_id": chat_id, "workflow_name": workflow_name, "app_id": app_id,
                              "user_id": user_id, "status": 1, "run_completed": True}
            await send_event({"type": "fixture.workflow_completed", "data": row}, chat_id)
            await orchestrator.handle_run_complete(last_completed)
            row["settled"] = True
        except Exception as error:
            row.update(status="failed", error=repr(error))
            await send_event({"type": "fixture.workflow_failed", "data": row}, chat_id)
            raise
        finally:
            (args.output_dir / "execution.json").write_text(json.dumps(json_value(state), indent=2), encoding="utf-8")

    transport._run_workflow_background = execute_workflow

    async def create_event_session(**kwargs):
        # Event dispatch owns its own admission; no socket identity or journey is invented.
        return await launcher.create_routed_chat_session(**kwargs, persistence_manager=pm)

    async def register_bundle(authored, root: Path, *, parent=None):
        entries = materialize_bundle_entries(authored, fixture["workflows_spec"], context_variables=context)
        registry = compile_pack_metadata(fixture["pack_metadata"], bundle_entries=entries,
                                        workflows_spec=fixture["workflows_spec"], pack_name=fixture["pack_name"])
        for entry in entries:
            for file in entry["files"]:
                path = root / entry["workflow_name"] / file["filename"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(file["content"], encoding="utf-8")
        registry_path = root / "extended_orchestration/extension_registry.json"
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        registry_path.write_text(registry_content(registry), encoding="utf-8")
        workflow_context = context.snapshot()
        chat = f"threshold-{run_id}" if parent else f"agent-{run_id}"
        if parent:
            workflow_context["artifact_version_id"] = parent
        workflow_context.update(app_id=app_id, workflow_name="AgentGenerator", chat_id=chat,
            pack_name=fixture["pack_name"], workflows_spec=fixture["workflows_spec"],
            workflow_registry=registry)
        workflow_context = ContextVariablesBridge(workflow_context)
        workflow_archive = (root.parent if parent else args.output_dir) / "CommerceOperations.zip"
        _build_pack_zip(bundle_dirs=[(entry["workflow_name"], root / entry["workflow_name"])
                                    for entry in entries], output_path=workflow_archive, workflow_registry=registry)
        metadata = extract_workflow_integration_metadata_from_bundle_entries(entries,
            bundle_name="CommerceOperations", context_variables=workflow_context)
        workflow_record = await _register_workflow_bundle_artifact_version(app_id=app_id, user_id=user_id,
            workflow_name="AgentGenerator", chat_id=chat, bundle_name="CommerceOperations",
            zip_path=workflow_archive, context_variables=workflow_context, workflow_integration_metadata=metadata,
            workflow_registry=registry, artifact_store=build_store)
        return workflow_record, registry

    async def materialize():
        quality = run_workflow_bundle_quality_gate(bundle_entries=fixture["bundle_entries"], context_variables=context)
        state["workflow_quality_gate"] = quality
        if not quality["passed"]:
            raise ValueError(quality)
        create_scaffold(target_dir=workspace, preset="chat", app_name="Commerce Operations")
        # These provider-specific starter files are not part of this app's
        # provider-neutral auth contract. Remove only the known files we created.
        for relative_path in ("brand/realm-export.json", "brand/login-theme/theme.properties"):
            (workspace / "app" / relative_path).unlink(missing_ok=True)
        reviewed_packs = selected_pack_rows(context)
        inventory = verified_pack_template_inventory(reviewed_packs, context_variables=context)
        contributions = []
        pack_files = resolve_managed_capability_templates(
            reviewed_packs, context_variables=context, ui_contributions=contributions,
        )
        files = {entry["filename"]: entry["content"] for entry in pack_files}
        approved_data = compile_data_contract(detach(context.get("data_contract")),
            pack_data_contracts=verified_pack_data_contracts(inventory), context_variables=context)
        files = materialize_data_contract(files, data_contract=approved_data, context_variables=context)
        state["data_contract_sha256"] = hashlib.sha256(files["data/contract.json"].encode()).hexdigest()
        files.update(fixture.get("app_files") or {})
        app_json = json.loads((workspace / "app/app.json").read_text())
        app_json.pop("preset", None)
        app_json.update(appId=app_id, appName=f"Commerce {args.variant.title()}", authRequired=True,
            description="A single-merchant Commerce app with listing review and paid-order fulfillment review.",
            startup={"landing_spot": "/operations"})
        files["config/ai.json"] = json.dumps(build_app_ai_config(app_json, workflow_entry_point=None), indent=2)
        app_shell = {"header": {"pages": [], "actions": []},
            "shortcuts": {"profile": ["profile", "signout"], "mobile": ["profile"]},
            "navigation": {"items": [
                {"id": name, "label": label, "href": route, "scope": "global", "order": order}
                for name, label, route, order in [("products", "Products", "/products", 10),
                    ("cart", "Cart", "/cart", 20), ("orders", "Orders", "/orders", 30),
                    ("operations", "Operations", "/operations", 40)]],
                "policy": {"autoFromPages": False, "maxMobileItems": 4}}}
        _validate_shell_navigation(app_shell)
        _validate_shell_header_actions(app_shell)
        _validate_shell_shortcuts(app_shell)
        files["config/shell.json"] = json.dumps(app_shell, indent=2)
        files.update(compose_ui_registry(contributions, files))
        files.setdefault("ui/lib/moduleApi.js", get_module_api_template())
        files["app.json"] = json.dumps(app_json, indent=2)
        files.update(materialize_auth_scaffold(files))
        for name, content in files.items():
            path = workspace / "app" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        workflow_record, registry = await register_bundle(fixture["bundle_entries"], workspace / "workflows")
        state["workflow_build_record_id"] = workflow_record.id
        os.environ["MOZAIKS_WORKFLOWS_PATH"] = str(workspace / "workflows")
        os.environ["MOZAIKS_APP_WORKSPACE_PATH"] = str(workspace)
        os.environ["MOZAIKS_APP_ROOT"] = str(workspace / "app")
        os.environ["PLATFORM_PATH"] = str(workspace / "app")
        workflow_manager.workflows_base_path = workspace / "workflows"
        workflow_manager._workflows = {}
        workflow_manager._workflow_paths = {}
        workflow_manager._config_cache = {}
        for workflow in fixture["workflows_spec"]:
            info = workflow_manager.reload_workflow(workflow["name"])
            if info.get("error"):
                raise ValueError(info)
        loaded = await AppLoader.load(str(workspace / "app"))
        if loaded.failed_module_names:
            raise ValueError(loaded.module_load_errors)
        executor = ModuleExecutor(data_contract=loaded.data_contract, platform_modules=loaded.platform_modules,
            persistence_client=client, persistence_database=database, event_emitter=dispatcher.emit,
            platform_hooks=PlatformHookRegistry())
        surfaces = {}
        for module in loaded.modules:
            executor.register_loaded_module(module)
            surfaces[module.name] = {action.id: action.api_surface for action in module.definition.actions}
        app.state.executor_registry = SimpleNamespace(module_executor=executor)
        app.state.module_action_surfaces = surfaces
        app.state.loaded_app = loaded
        app.state.module_executor = executor
        app.state.loaded_app_id = app_id
        app.state.auth_contract = loaded.auth_contract
        app.state.failed_module_names = loaded.failed_module_names
        routes = platform._load_workflow_capability_routes(workspace / "app")
        guard = WorkflowTriggerGuard(claim_store=ReactionIdempotencyStore(database_name=database, client=client),
                                    rate_limiter=MongoWorkflowTriggerRateLimiter(args.mongo_uri, database_name=database))
        async def invoke(capability, event, subscription):
            result = await platform._invoke_workflow_capability(capability_id=capability, source_event=event,
                subscription=subscription, routes=routes, trigger_guard=guard, create_session=create_event_session,
                auto_start=False)
            state["triggers"].append(result)
            return result
        event_router = ModuleEventRouter(loaded.modules, capability_invoker=invoke, notification_store=notices.append)
        event_router.register(dispatcher)
        # Capture envelopes without changing reaction dispatch.
        original_emit = dispatcher.emit
        async def emitted(event_type, event):
            state["events"].append(json_value(event))
            return await original_emit(event_type, event)
        executor._event_emitter = emitted
        async def seed(action, params, *, internal=False):
            authority = ModuleDispatchAuthority(
                kind="framework_internal" if internal else "authenticated_user",
                permission_mode="trusted_bypass" if internal else "enforce",
                reason="isolated synthetic callback fixture" if internal else "synthetic authenticated fixture setup",
                actor_id=user_id, permissions=tuple(permissions))
            result = await executor.execute(ModuleRequest(module="commerce", action=action, params=params,
                app_id=app_id, user_id=user_id, authority=authority,
                persistence_principal=PersistencePrincipal(user_id=user_id)))
            if not result.success or result.data.get("success") is False:
                raise ValueError(result)
            return result.data
        product = (await seed("create_product", {"title": "Synthetic canvas bag", "price_amount": 25,
            "description": "A durable reusable canvas bag with a stitched pocket.", "status": "draft",
            "currency": "USD", "track_inventory": True, "inventory_quantity": 5}))["product"]
        sellable = (await seed("create_product", {"title": "Synthetic notebook", "price_amount": 10.01 if args.refine else 25,
            "description": "Fixture notebook for an isolated checkout.", "status": "active",
            "currency": "USD", "track_inventory": True, "inventory_quantity": 5}))["product"]
        await seed("add_cart_item", {"product_id": sellable["product_id"], "quantity": 1})
        checkout = await seed("start_checkout", dict(CHECKOUT_START_PARAMS))
        order = (await seed("record_checkout_result", checkout_result_params(checkout["order"]["order_id"], run_id),
            internal=True))["order"]
        state["fixture_records"] = {"product_id": product["product_id"], "order_id": order["order_id"]}
        if args.refine:
            app.state.synthetic_checkout = seed
            state["fixture_records"]["sellable_id"] = sellable["product_id"]
        operations = {"schema_version": "mozaiks.app_page.v1", "name": "operations", "route": "/operations",
            "title": "Commerce operations", "page_type": "analytics_dashboard", "layout": "full-width",
            "sections": [{"id": "operations", "primitive": "PageHeader", "config": {
                "title": "Commerce operations", "subtitle": f"Approved {args.variant} review policy; synthetic records only.",
                "actions": [
                    {"id": "review_listing", "label": "Review listing", "action_type": "workflow",
                     "workflow_id": "ListingReview", "context_variables": {"product_id": product["product_id"],
                     "trigger_event_id": f"page-listing-{run_id}"}},
                    {"id": "review_paid_order", "label": "Review paid order", "action_type": "workflow",
                     "workflow_id": "PaidOrderReview", "journey_id": "paid_order", "context_variables": {
                         "order_id": order["order_id"], "trigger_event_id": f"page-order-{run_id}"}},
                ]}}]}
        operation_path = workspace / "app/ui/pages/operations.yaml"
        operation_files = compile_authored_page_files({"ui/pages/operations.yaml": yaml.safe_dump(operations)}, payload={},
            context={"workflow_registry": registry, "workflow_registry_source_artifact_version_id": workflow_record.id,
                "workflow_integration_metadata": workflow_integration_metadata_from_artifact(workflow_record),
                "generated_files": {**files, "workflows/extended_orchestration/extension_registry.json": registry_content(registry)}})
        operation_path.write_text(operation_files["ui/pages/operations.yaml"], encoding="utf-8")
        operations = yaml.safe_load(operation_path.read_text())
        loaded.page_schemas = load_app_page_schemas(workspace / "app",
            action_index=build_page_action_index(loaded.modules),
            ask_context_index=build_page_action_index(loaded.modules, ask_context_only=True))
        app.state.page_schemas = {name: page.model_dump(mode="json") for name, page in loaded.page_schemas.items()}
        state["page_routes"] = _load_page_schema_routes(workspace / "app")
        state["custom_routes"] = _load_ui_route_manifest_pages(workspace / "app")
        state["app_ai_config"] = json.loads((workspace / "app/config/ai.json").read_text())
        state["app_shell_config"] = json.loads((workspace / "app/config/shell.json").read_text())
        app_context = context.snapshot()
        app_context.update(app_id=app_id, workflow_name="AppGenerator", chat_id=f"app-{run_id}",
            capability_packs=[{"id": "commerce", "capability_source": "operator_pack", **detach(context.get("pack_selection"))[0]}],
            workflow_integration_metadata=workflow_integration_metadata_from_artifact(workflow_record))
        actual_integration = validate_workflow_integration_contract(
            {path.relative_to(workspace / "app").as_posix(): path.read_text(encoding="utf-8")
             for path in (workspace / "app").rglob("*") if path.is_file() and path.suffix in {".json", ".yaml", ".py"}},
            app_context)
        if not actual_integration["passed"]:
            raise ValueError(actual_integration)
        app_context["app_bundle_acceptance_result"] = {"workflow_integration": actual_integration}
        state["workflow_integration_validation"] = actual_integration
        # Generation remains a draft: the browser qualification is not the contained-runtime acceptance gate.
        app_archive = args.output_dir / "CommerceApp.zip"
        app_files = {}
        for path in sorted((workspace / "app").rglob("*")):
            if path.is_symlink():
                raise ValueError("Generated app contains an unsupported symbolic link")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix not in {".pyc", ".pyo"}:
                app_files[path.relative_to(workspace / "app").as_posix()] = path.read_bytes()
        app_archive.write_bytes(build_deterministic_archive(
            ArchiveEntry(path=f"CommerceApp/{path}", content=content)
            for path, content in app_files.items()))
        app_bridge = ContextVariablesBridge(app_context)
        app_record = await _register_app_bundle_artifact_version(app_id=app_id, user_id=user_id,
            workflow_name="AppGenerator", chat_id=f"app-{run_id}", bundle_name="CommerceApp", zip_path=app_archive,
            app_dir=workspace / "app", written_paths=list(app_files), context_variables=app_bridge,
            artifact_store=build_store)
        state["app_build_record_id"] = app_record.id
        archived_files, archive_diagnostics = await read_artifact_bundle(app_record, include_binary=True)
        archived_bytes = {path: value.encode("utf-8") if isinstance(value, str) else value
                          for path, value in archived_files.items()}
        if archive_diagnostics or archived_bytes != app_files:
            raise ValueError("The verified app artifact differs from its complete generated workspace")
        state["app_archive_closure"] = {
            "verified": True, "file_count": len(app_files),
            "total_bytes": sum(len(content) for content in app_files.values()),
            "archive_sha256": hashlib.sha256(app_archive.read_bytes()).hexdigest(),
            "file_sha256": {path: hashlib.sha256(content).hexdigest() for path, content in app_files.items()},
        }
        source_index, _ = await app_bundle_context_sources(app_record, build_store)
        if source_index is None:
            raise ValueError("Pinned workflow composition did not yield its canonical source index")
        graph = source_index.app_context_graph
        state["app_context_build_record_id"] = app_bridge.get("app_context_artifact_version_id")
        state.update(generated=True, workflow_registry=registry, graph=graph.model_dump(mode="json"),
                     template_hashes={name: hashlib.sha256(content.encode()).hexdigest() for name, content in files.items()
                                      if name.startswith("modules/commerce/")},
                     pages={**{name: page.model_dump(mode="json") for name, page in loaded.page_schemas.items()}, "operations": operations})

    async def save_reviewed_design():
        try:
            selected = select_capability_packs(["commerce"], context_variables=context)
            state["selection"] = selected
            if selected["status"] != "selected":
                raise ValueError(selected)
            bundle = fixture_module.commerce_design_bundle()
            result = await save_design_doc.save_design_docs_bundle(context_variables=StructuredOutputOverlay(context, bundle))
            state["selection_status"] = result["outcome"]
            state["design_result"] = result
            if result["outcome"] == "saved":
                design = await build_store.get_build_record(app_id=app_id,
                    build_record_id=context.get("design_docs_artifact_version_id"))
                if design is None:
                    raise ValueError("The exact saved design source is unavailable")
                context.set("design_docs_artifact", design.model_dump(mode="json", by_alias=True))
                context.set("workflow_name", "AgentGenerator")
                context.set("chat_id", f"agent-{run_id}")
                selected_plan = pattern_selection(PatternSelection=fixture["pattern_selection"]["PatternSelection"],
                                                  context_variables=context)
                if selected_plan["outcome"] != "selected":
                    raise ValueError(selected_plan)
                fixture["workflows_spec"] = detach(context.get("workflows_spec"))
                reviewed_plan = await plan_review_tool.mermaid_sequence_diagram(MermaidSequenceDiagram={
                    "workflow_name": fixture["pack_name"], "diagram": "sequenceDiagram\nparticipant ListingReview\nparticipant PaidOrderReview\nparticipant Fulfillment\n\nPaidOrderReview->>Fulfillment: commerce.fulfillment_request.v1 (exact pinned snapshot)",
                    "legend": [], "notes": "Listing review has an independent business trigger and no fulfillment dependency.",
                    "agent_message": "Approve the exact Commerce workflow partition and paid-order input."},
                    context_variables=context)
                if reviewed_plan["outcome"] != "approved":
                    raise ValueError(reviewed_plan)
                state["workflow_plan_review"] = detach(context.get("workflow_plan_review"))
                await materialize()
        except Exception as error:
            state["selection_status"] = "failed"
            state["error"] = repr(error)
            review_ready.set()
            raise

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal review_reply
        review_reply = asyncio.get_running_loop().create_future()
        await client.admin.command("ping")
        await build_store._ensure_indexes(db)
        async def loopback_only(request):
            if (request.url.host != "127.0.0.1" or request.url.port != args.port
                    or request.url.path != "/v1/chat/completions"):
                raise RuntimeError("The deterministic provider client may contact only this loopback fixture")
        provider_http = httpx2.AsyncClient(trust_env=False, timeout=20, event_hooks={"request": [loopback_only]})
        original_config_conversion = factory.llm_config_to_ag2_config
        def fixture_http_config(value):
            config = original_config_conversion(value)
            if str(config.base_url).rstrip("/") != f"http://127.0.0.1:{args.port}/v1":
                raise ValueError("Non-fixture provider URL rejected")
            return config.copy(http_client=provider_http)
        async def fixture_model_config(workflow_name=None, *_args, **_kwargs):
            workflow_name = workflow_name or current_workflow.get()
            return None, {"config_list": [{"model": f"fixture-{workflow_name}", "api_type": "openai",
                "api_key": "synthetic-fixture", "base_url": f"http://127.0.0.1:{args.port}/v1"}],
                "streaming": False, "temperature": 0, "max_tokens": 2048, "max_retries": 0, "timeout": 20}
        def no_usage(**_kwargs):
            raise RuntimeError("No paid provider usage exists in deterministic qualification")
        with patch.object(save_design_doc, "use_ui_tool", use_review), \
             patch.object(factory, "llm_config_to_ag2_config", fixture_http_config), \
             patch("mozaiksai.core.workflow.llm_config.get_llm_config", fixture_model_config), \
             patch("mozaiksai.core.workflow.outputs.structured.get_llm_for_workflow", fixture_model_config), \
             patch("mozaiksai.core.observability.build_ag2_usage_middleware", no_usage), \
             patch("mozaiksai.core.observability.build_ag2_token_watchdog_observers", lambda **_: []), \
             patch("mozaiksai.core.events.auto_tool_handler.AG2PersistenceManager", lambda: pm), \
             patch("mozaiksai.core.events.unified_event_dispatcher._global_dispatcher", dispatcher), \
             patch.object(plan_review_tool, "use_ui_tool", use_review), \
             patch.object(save_design_doc, "AG2PersistenceManager", lambda: pm), \
             patch.object(save_design_doc, "BuilderArtifactStore", ScopedDesignStore), \
             patch("mozaiksai.core.artifacts.summary_artifacts.get_artifact_store", lambda: build_store), \
             patch.object(launcher, "_PERSISTENCE_MANAGER", pm), \
             patch.object(router_module, "_router", router), \
             patch.object(SimpleTransport, "get_instance", staticmethod(transport_instance)), \
             patch("mozaiksai.core.auth.adapters.registry.is_auth_enabled", lambda: True), \
             patch("mozaiksai.core.workflow.module_tools.is_auth_enabled", lambda: True):
            try:
                yield
            finally:
                if review_task is not None and not review_task.done():
                    review_task.cancel()
                selected_tasks = [review_task] if review_task is not None else []
                for task in [*selected_tasks, *owned_tasks, *transport._background_tasks.values()]:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*selected_tasks, *owned_tasks, *transport._background_tasks.values(), return_exceptions=True)
                await provider_http.aclose()
                await client.drop_database(database)
                state["cleanup"] = {"database_dropped": database not in await client.list_database_names(),
                                    "owned_tasks_stopped": True, "provider_http_closed": provider_http.is_closed}
                (args.output_dir / "execution.json").write_text(json.dumps(json_value(state), indent=2), encoding="utf-8")
                client.close()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=[f"http://127.0.0.1:{args.port}"],
                       allow_methods=["*"], allow_headers=["*"])
    app.dependency_overrides[require_any_auth] = principal
    app.dependency_overrides[require_user_scope] = principal
    app.dependency_overrides[optional_user] = principal
    app.dependency_overrides[modules.module_dispatch_environment] = lambda: modules.ModuleDispatchEnvironment(
        authentication_enabled=True, platform_hooks=get_platform_hooks(),
        record_invocation=modules.record_action_invocation,
        persistence_principal=PersistencePrincipal.from_authenticated_user)
    app.include_router(workflows.router)
    app.include_router(modules.router)
    app.include_router(shell.router)

    @app.post("/v1/chat/completions")
    async def deterministic_provider(body: dict):
        workflow = str(body.get("model", "")).removeprefix("fixture-")
        bridge = provider_contexts.get(workflow)
        if bridge is None:
            raise HTTPException(400, "Unknown fixture workflow")
        schema = ((body.get("response_format") or {}).get("json_schema") or {}).get("schema") or {}
        loader = "operation" in (schema.get("properties") or {})
        calls = state.setdefault("model_calls", [])
        if len(calls) >= 12:
            raise HTTPException(429, "Bounded fixture request allowance exhausted")
        call = {"workflow": workflow, "stage": "loader" if loader else "result", "fixture": True}
        if args.refine and not loader and workflow in ("PaidOrderReview", "Fulfillment"):
            call["limit"] = bridge.get("fulfillment_limit_amount")
        calls.append(call)
        contents = [message.get("content", "") for message in body.get("messages") or []]
        prompt = "\n".join(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                           for value in contents)
        if loader:
            identifier = "product_id" if workflow == "ListingReview" else "order_id"
            expected = {identifier: bridge.get(identifier)}
        elif workflow == "ListingReview":
            snapshot = detach(bridge.get("product_snapshot"))
            expected = {key: snapshot[key] for key in ("product_id", "title", "description", "status")}
        elif workflow == "PaidOrderReview":
            snapshot = detach(bridge.get("order_snapshot"))
            expected = {key: snapshot[key] for key in ("order_id", "updated_at", "total_amount", "currency", "status")}
        else:
            expected = detach(bridge.get("paid_order"))
        try:
            if any(credential in prompt for credential in (token, readonly_token, signing_key, *customers.values())):
                raise ValueError("Fixture authentication material reached a model request")
            for key, value in expected.items():
                if key.lower() not in prompt.lower() or str(value) not in prompt:
                    raise ValueError(f"Actual model request omitted its declared input field {key}")
            call.update(observed_input_keys=sorted(expected), actual_prompt_projection_confirmed=True,
                        input_sha256=hashlib.sha256(json.dumps(expected, sort_keys=True, separators=(",", ":"),
                                                               ensure_ascii=False).encode()).hexdigest())
            output = ({"agent_message": "Load the authenticated canonical record.", "operation": "load"}
                      if loader else fixture_module.commerce_model_reply(workflow, bridge))
        except Exception as error:
            call["error"] = type(error).__name__
            raise
        return {"id": f"fixture-{len(calls)}", "object": "chat.completion", "created": int(time.time()),
                "model": body["model"], "choices": [{"index": 0, "message": {"role": "assistant",
                    "content": json.dumps(output)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}

    @app.get("/fixture/config")
    async def config():
        return json_value({**state, "token": token, "readonly_token": readonly_token, "refine": args.refine})

    if args.refine:
        from zipfile import ZipFile

        from mozaiksai.core.runtime.persistence.naming import collection_name_for

        async def snapshot():
            rows = {}
            for name in ("products", "orders", "checkout_requests"):
                collection = collection_name_for(app_id=app_id, module_id="commerce", entity_name=name)
                rows[name] = await db[collection].find({}).sort("_id", 1).to_list(length=10)
            return rows

        async def revise_threshold():
            # Save the new workflow draft separately. Never regenerate the app or seed it again.
            root = args.output_dir / "revision/workflows"
            authored = fixture_module.threshold_revision(fixture["bundle_entries"])
            gate = run_workflow_bundle_quality_gate(bundle_entries=authored, context_variables=context)
            if not gate["passed"]:
                raise ValueError("Revised workflows failed validation")
            parent = state["workflow_build_record_id"]
            child, registry = await register_bundle(authored, root, parent=parent)
            assert child.parent_build_record_id == parent and child.id != parent
            assert child.lifecycle_status == "draft" and child.validation_status == "pending"
            assert child.canonical_inputs_version["design_docs"] == context.get("design_docs_artifact_version_id")
            assert registry == state["workflow_registry"]
            archive = root.parent / "CommerceOperations.zip"
            assert hashlib.sha256(archive.read_bytes()).hexdigest() == child.files_manifest[0].sha256
            with ZipFile(args.output_dir / "CommerceOperations.zip") as old, ZipFile(archive) as new:
                assert sorted(old.namelist()) == sorted(new.namelist())
                changed = sorted(name for name in new.namelist() if new.read(name) != old.read(name))
                assert changed == ["Fulfillment/context_variables.yaml", "PaidOrderReview/context_variables.yaml"]
                for path in changed:
                    target = workspace / "workflows" / path
                    assert target.read_bytes() == old.read(path)
                    target.write_bytes(new.read(path))
                    if workflow_manager.reload_workflow(Path(path).parts[0]).get("error"):
                        raise ValueError("Failed to load the revised threshold")
            return {"parent": parent, "child": child.id, "changed": changed}

        @app.post("/fixture/refine/{step}")
        async def refine(request: Request, step: str):
            owner = await principal(request)
            if owner.user_id != user_id or not {"commerce.orders.read", "commerce.orders.manage"} <= set(owner.scopes):
                raise HTTPException(403, "Merchant required")
            if step == "customers":
                return customers
            if step not in {"apply", "replay"} or not state["generated"]:
                raise HTTPException(400, "Invalid fixture step")
            rows = await snapshot()
            orders = {doc["actor_id"]: doc for doc in rows["orders"]}
            assert len(rows["orders"]) == len(rows["checkout_requests"]) == 3
            assert len(rows["products"]) == 3
            assert set(orders) == {user_id, *customers}
            assert orders[user_id]["order_id"] == state["fixture_records"]["order_id"]
            assert orders[user_id]["status"] == "fulfilled" and orders[user_id]["total_amount"] == 1001
            if step == "apply":
                assert "revision" not in state
                for actor, amount in zip(customers, (1000, 1001), strict=True):
                    pending = orders[actor]
                    assert pending["total_amount"] == amount and pending["status"] == "checkout_pending"
                    await app.state.synthetic_checkout("record_checkout_result",
                        checkout_result_params(pending["order_id"], f"{run_id}-{actor}"), internal=True)
                paid = await snapshot()
                assert all(d["status"] == "paid" for d in paid["checkout_requests"])
                assert all(d["status"] == "paid" for d in paid["orders"] if d["actor_id"] in customers)
                state["revision"] = await revise_threshold()
                assert await snapshot() == paid
                return state["revision"]

            assert "revision" in state
            for actor, status in zip(customers, ("fulfilled", "paid"), strict=True):
                assert orders[actor]["status"] == status
                fulfillment = orders[actor]["fulfillment"]
                if status == "fulfilled":
                    assert fulfillment["status"] == status and fulfillment["updated_by"] == user_id
                else:
                    assert fulfillment["status"] == "not_started"
            counts = (len(state["events"]), len(state["triggers"]), len(notices))
            for actor, record in orders.items():
                ref = run_id if actor == user_id else f"{run_id}-{actor}"
                assert record["payment"]["provider_reference"] == f"fixture-{ref}"
                replayed = await app.state.synthetic_checkout("record_checkout_result",
                    checkout_result_params(record["order_id"], ref), internal=True)
                assert replayed["idempotent"] is True and replayed["order"]["status"] == record["status"]
            assert counts == (len(state["events"]), len(state["triggers"]), len(notices))
            assert await snapshot() == rows
            paid_events = [e for e in state["events"] if e["type"] == "domain.commerce.order.paid"]
            receipt_ids = {n["notification_id"] for n in notices}
            assert len(paid_events) == len(receipt_ids) == 3
            assert {e["payload"]["buyer_id"] for e in paid_events} == set(orders)
            for event in paid_events:
                recipients = [n["audience"]["user_ids"] for n in notices if n["source_event_id"] == event["id"]]
                buyer = event["payload"]["buyer_id"]
                assert orders[buyer]["order_id"] == event["payload"]["order_id"]
                assert recipients and all(ids == [buyer] for ids in recipients)
            return {"orders": len(orders), "receipt_ids": len(receipt_ids), "replays": len(orders)}

    @app.post("/fixture/select")
    async def select():
        nonlocal review_task
        if review_task is None:
            review_task = asyncio.create_task(save_reviewed_design())
        await asyncio.wait_for(review_ready.wait(), timeout=30)
        if state.get("error"):
            raise HTTPException(500, state["error"])
        return state["review"]

    @app.post("/fixture/approve")
    async def approve(body: dict):
        if state["review"] is None or body.get("review_id") != state["review"]["review_id"]:
            raise HTTPException(400, "Review identity mismatch")
        review_ready.clear()
        if not review_reply.done():
            review_reply.set_result({**body, "rationale": "Approved the synthetic fixture contracts."})
        ready_task = asyncio.create_task(review_ready.wait())
        try:
            done, _ = await asyncio.wait([review_task, ready_task], return_when=asyncio.FIRST_COMPLETED)
            if review_task in done:
                await review_task
        finally:
            ready_task.cancel()
            await asyncio.gather(ready_task, return_exceptions=True)
        return json_value(state)

    @app.websocket("/ws/{workflow}/{requested_app}/{chat_id}/{requested_user}")
    async def socket(websocket: WebSocket, workflow: str, requested_app: str, chat_id: str, requested_user: str):
        offered = websocket.scope.get("subprotocols", [])
        try:
            encoded = offered[1] if len(offered) == 2 and offered[0] == "mozaiks.bearer.v1" else ""
            raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
            data = jwt.decode(raw, signing_key, algorithms=["HS256"])
            if requested_app != app_id or requested_user != user_id or data.get("sub") != user_id:
                raise ValueError("scope")
            doc = await db.ChatSessions.find_one({"_id": chat_id, "app_id": app_id, "user_id": user_id})
            if doc is None or doc["workflow_name"] != workflow:
                raise ValueError("session")
        except Exception:
            await websocket.close(code=1008)
            return
        await websocket.accept(subprotocol="mozaiks.bearer.v1")
        websocket.state.user = WebSocketUser(user_id=user_id, app_id=app_id, email=None, name=None, roles=[],
            scopes=data["scopes"], raw_claims=data, provider="isolated_fixture_jwt", auth_provenance="token_validated")
        transport.connections[chat_id] = {"websocket": websocket, "ws_id": id(websocket), "active": True,
                                         "workflow_name": workflow, "app_id": app_id, "user_id": user_id}
        task = asyncio.create_task(execute_workflow(chat_id=chat_id, workflow_name=workflow))
        owned_tasks.add(task)
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            for conn in transport.connections.values():
                if conn.get("websocket") is websocket:
                    conn["active"] = False

    @app.get("/fixture/evidence")
    async def evidence():
        sessions = await db.ChatSessions.find({"app_id": app_id}).to_list(length=100)
        records = await db.ArtifactVersions.find({"app_id": app_id}).to_list(length=20)
        session_state = await router.get_session_snapshot(app_id=app_id, user_id=user_id)
        router_collection = await store._coll()
        raw_router_state = await router_collection.find_one({"_id": store.session_id_for_scope(app_id, user_id)})
        pack = load_global_pack_graph(workflows_root=workspace / "workflows") if state["generated"] else None
        return json_value({**state, "sessions": sessions, "build_records": records,
                           "session_state": session_state, "raw_router_state": raw_router_state,
                           "registry_digest": pack.registry_digest() if pack is not None else None})

    @app.post("/fixture/replay")
    async def replay(body: dict):
        if body.get("event_id"):
            event = next((item for item in state["events"] if item.get("id") == body["event_id"]), None)
            if event is None:
                raise HTTPException(404, "Unknown synthetic event")
            await dispatcher.emit(event["type"], event)
        elif last_completed:
            await orchestrator.handle_run_complete(last_completed)
        return {"triggers": state["triggers"], "workflow_sessions": await db.ChatSessions.count_documents({"app_id": app_id})}

    if args.web_root:
        app.mount("/", StaticFiles(directory=args.web_root, html=True), name="fixture_ui")
    return app


def main():
    args = arguments()
    if not args.serve:
        raise SystemExit("This qualification exposes a loopback browser fixture; pass --serve and exercise it with Playwright.")
    import uvicorn
    uvicorn.run(create_harness(args), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
