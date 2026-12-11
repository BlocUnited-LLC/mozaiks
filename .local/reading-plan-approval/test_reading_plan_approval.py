"""In-process Studio handoff with inert AG2 replies and in-memory persistence."""
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from ag2 import Agent
from fastapi import FastAPI

from luna_chat_capture import CAP, ENDPOINT, assert_envelope
from mozaiksai.core.artifacts import store as artifact_store, summary_artifacts
from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
from mozaiksai.core.runtime.app.module_loader import ModuleLoader
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from test_luna_reading_design_save import EVIDENCE, blueprint, get_typed_candidate, persistence
from factory_app.workflows.AppGenerator.tools.hydrate_workflow_integration_context import hydrate_app_build_inputs
from tests import test_agentgenerator_plan_review as plan_review
from tests import test_factory_workflow_result_generation as result_fixture
from tests import test_paired_experience_demo_960 as paired
from tests import test_agentgenerator_generate_and_download_collection as bundles
from tests.test_runtime_owner_scoping_http import http_runtime  # noqa: F401
from tests import test_subscription_contract_designer as subscription_tests
from tests import test_designdocs_monetization_inventory as design
from tests import test_factory_selector_handoff as studio
from tests import test_value_engine_concept_review as value
from tests.test_design_access_policy import _read_bundle
from tests.test_offline_factory_build_sequence_smoke import _MemoryArtifactStore

THEME = importlib.import_module("factory_app.workflows.ThemeCapture.tools.save_captured_theme")
PLAN_EVENT = "domain.books.book_created"
PLAN_WRITE = {"source_action": "create_book", "action": "apply_reading_plan_result",
              "collection": "books", "record_key": "book_id", "fields": ["reading_plan"]}
BINDING = {"build_registry_id": "reading-fixture", "target_app_id": studio.TARGET,
           "build_id": "reading-build", "phase": "genesis"}


class ArtifactRecords(_MemoryArtifactStore):
    async def create_build_record(self, **kwargs):
        record = await super().create_build_record(**kwargs)
        versions = self._versions[(record.build_family, record.build_key)]
        versions[0] = record.model_copy(update={
            "version_number": len(versions), "source_chat_id": kwargs.get("source_chat_id"),
            "source_workflow": kwargs.get("source_workflow"),
        })
        return versions[0]

    async def get_build_record(self, *, app_id, build_record_id):
        return next((record for versions in self._versions.values() for record in versions
                     if record.app_id == app_id and record.id == build_record_id), None)

    async def get_current_build_record_refs(self, **kwargs):
        return {family: records[0].id for (family, _), records in self._versions.items()}


class DisposableStudioRecords(ArtifactRecords):
    """Track fixture assertions while the canonical backend assigns and stores IDs."""

    def __init__(self, backend):
        super().__init__()
        self.backend = backend

    async def create_build_record(self, **kwargs):
        record = await self.backend.create_build_record(**kwargs)
        self._versions.setdefault((record.build_family, record.build_key), []).insert(0, record)
        return record

    async def get_build_record(self, *, app_id, build_record_id):
        return await self.backend.get_build_record(app_id=app_id, build_record_id=build_record_id)


async def prepare_disposable_studio(monkeypatch, handoff):
    import stat
    import subprocess
    from urllib.parse import urlsplit
    from uuid import uuid4

    from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager

    # The file comes from the established synthetic Studio owner login.
    root = handoff.parent.resolve(strict=True)
    assert handoff.name == "owner-session.json" and not handoff.is_symlink()
    assert stat.S_IMODE(handoff.stat().st_mode) == 0o600
    login = json.loads(handoff.read_text())
    assert login["origin"] == "http://127.0.0.1:8187"
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == (
        "08d05134fb7b7bbb29d080d4e39df5531b1d8dd8")
    mongo_uri = os.environ["MONGO_URI"]
    mongo = urlsplit(mongo_uri)
    assert (mongo.scheme, mongo.hostname, mongo.port, mongo.path) == ("mongodb", "127.0.0.1", 27028, "/mozaiksai")
    assert not mongo.username and not mongo.password and not mongo.query
    pm = AG2PersistenceManager()
    coll = await pm._coll()
    assert (await coll.database.command("ping")).get("ok") == 1
    owner = login["subject"]
    identities = root / "private-identities.json"
    assert not identities.is_symlink() and stat.S_IMODE(identities.stat().st_mode) == 0o600
    owner_email = json.loads(identities.read_text())[0]["email"]
    assert isinstance(owner_email, str) and owner_email == owner_email.lower() and "@" in owner_email
    target = "reading-fixture-" + uuid4().hex[:12]
    host = "mozaiks-factory"
    chat_id = str(uuid4())
    created = await value.AppRegistryService().create_app_record(
        owner_user_id=owner, name="Reading List fixture", app_id=target, chat_app_id=host,
        status="draft", active_chat_id=chat_id, active_workflow_id="AppGenerator")
    binding = {"build_registry_id": created["app"]["build_registry_id"], "target_app_id": target,
               "build_id": "build_" + uuid4().hex, "phase": "genesis"}
    for key, val in {"HOST": host, "USER": owner, "TARGET": target}.items():
        monkeypatch.setattr(studio, key, val)
    monkeypatch.setattr(importlib.import_module(__name__), "BINDING", binding)
    return root, pm, mongo_uri, chat_id, owner_email


def saved_theme():
    config = json.loads(Path("factory_app/app/brand/theme_config.json").read_text())
    config.pop("_comment", None)
    config["identity"]["app_name"] = "Reading List"
    # The runtime seed includes local font metadata and a CSS-facing width key.
    # The assembler's declared response schema uses these narrower fields.
    heading = config["fonts"]["heading"]
    for key in ("localFont", "src"):
        heading.pop(key, None)
    widths = config["ui"]["page"]["maxWidth"]
    widths["full_width"] = widths.pop("full-width")
    return dict(config, agent_message="Synthetic reading theme.")


async def reply(workflow, agent_name, input_text, data, schema_name=None):
    agent_file = Path("factory_app/workflows") / workflow / "agents.yaml"
    policy = next(item for item in design.yaml.safe_load(agent_file.read_text())["agents"]
                  if item["name"] == agent_name)
    guidance = value.factory._compose_prompt_sections(policy.get("prompt_sections") or [])
    schema = None
    if schema_name:
        models, _ = load_workflow_structured_outputs(workflow)
        schema = models[schema_name]
        data = schema.model_validate(data).model_dump_json()
    received = []

    def receive(request):
        body = assert_envelope(request)
        assert not body.get("tools")
        assert bool(body.get("response_format")) == bool(schema)
        assert input_text in [message.get("content") for message in body["messages"]]
        received.append(1)
        return httpx.Response(200, json={
            "id": f"fixture-{agent_name}", "object": "chat.completion", "created": 1,
            "model": "gpt-6-luna", "service_tier": "default",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": data}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    settings = {"api_type": "openai", "model": "gpt-6-luna", "use_responses_api": False,
                "reasoning_effort": "none", "api_key": "synthetic-only",
                "base_url": ENDPOINT, "max_completion_tokens": CAP, "max_retries": 0, "streaming": False}
    async with httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False) as client:
        config = llm_config_to_ag2_config({"config_list": [settings], "streaming": False}).copy(http_client=client)
        options = {"response_schema": schema} if schema else {}
        response = await Agent(agent_name, guidance or "Fixture contract.", config=config).ask(input_text, **options)
        result = await response.content(retries=0)
    assert received == [1]
    return result.model_dump(mode="json") if schema else result


def book_bundle():
    bundle = _read_bundle(["get_reports", "list_reports"])
    bundle["surface_map"]["surfaces"][0]["custom_reads"] = []
    bundle = json.loads(json.dumps(bundle).replace("Reports", "Books").replace("reports", "books")
                        .replace("Report", "Book").replace("report", "book"))
    bundle.update(agent_message="Reading List design fixture.", frontend_markdown="# Private books",
                  backend_markdown="# Owner-scoped books", database_markdown="# Private book records")
    return bundle


@pytest.mark.asyncio
@pytest.mark.parametrize("with_plan", [False, True, "reader-v2"])
async def test_reading_list_reaches_reviewed_design(
    monkeypatch, persistence, tmp_path, with_plan, request, *, seeded_parent=None,
):
    handoff = os.getenv("MOZAIKS_READING_LIST_DISPOSABLE_OWNER_HANDOFF")
    if handoff:
        assert with_plan and os.getenv("MOZAIKS_CHECK_READING_LIST_PREVIEW_ADMISSION") == "1"
        from seed_runner import registration_phase

        with registration_phase("fixture_prepare"):
            run_root, persistence_manager, owned_mongo, app_chat, owner_email = await prepare_disposable_studio(
                monkeypatch, Path(handoff))
        from mozaiksai.core.artifacts import get_artifact_store
        real_store = get_artifact_store()
        records = DisposableStudioRecords(real_store)
    else:
        app_chat = "reading-app-generator"
        owner_email = "reading-fixture-owner@example.test"
        records = ArtifactRecords()
    monkeypatch.setattr(summary_artifacts, "get_artifact_store", lambda: records)
    monkeypatch.setattr(artifact_store, "get_artifact_store", lambda: records)
    monkeypatch.setattr(design.save_design_doc, "persist_summary_artifact", summary_artifacts.persist_summary_artifact)
    side_store = SimpleNamespace(save_concept=AsyncMock(), finish_concept_review=AsyncMock(return_value=True),
                                 save_theme_capture=AsyncMock())
    monkeypatch.setattr(value.module, "BuilderArtifactStore", lambda: side_store)
    monkeypatch.setattr(THEME, "BuilderArtifactStore", lambda: side_store)
    monkeypatch.setattr(THEME, "emit_ui_surface", AsyncMock())
    monkeypatch.setattr(value.AppRegistryService, "apply_approved_concept_identity",
                        AsyncMock(return_value={"success": True}), raising=False)
    approvals = []

    async def approve(tool, payload, **kwargs):
        approvals.append(tool)
        assert payload["review_id"]
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    monkeypatch.setattr(value.module, "use_ui_tool", approve, raising=False)
    monkeypatch.setattr(design.save_design_doc, "use_ui_tool", approve)
    session_db = studio._FakePersistence()
    router = studio.session_router.SessionRouter(persistence=session_db, store=studio.SessionStateStore(session_db))
    pack = studio.load_global_pack_graph(workflows_root=Path.cwd() / "factory_app/workflows")
    for module in (studio.session_router, studio.launcher):
        monkeypatch.setattr(module, "load_global_pack_graph", lambda: pack)
    monkeypatch.setattr(studio.session_router, "get_session_router", lambda: router)
    bound_router = router.for_target(studio.TARGET)
    collection = await session_db._coll()

    async def complete(workflow, chat_id):
        await collection.update_one({"_id": chat_id}, {"$set": {
            "app_id": studio.HOST, "user_id": studio.USER, "workflow_name": workflow,
            "status": int(studio.WorkflowStatus.COMPLETED), "run_build_binding": BINDING,
        }}, upsert=True)
        await bound_router.bind_workflow_session(app_id=studio.HOST, user_id=studio.USER,
            workflow_id=workflow, chat_id=chat_id, journey_id="build")
        return await bound_router.advance_journey_after_run_complete(app_id=studio.HOST,
            user_id=studio.USER, workflow_id=workflow, chat_id=chat_id)

    research = await reply("ValueEngine", "ResearchAgent", "Private Reading List fixture brief.", EVIDENCE)
    assert research == EVIDENCE
    concept_candidate = blueprint(True)
    if with_plan:
        concept_candidate["agentic_capabilities"] = ["Assemble a reading plan for a private book."]
    concept = await reply("ValueEngine", "GapAnalysisAgent", research, concept_candidate, "ConceptBlueprint")
    ctx = value.Context(workflow_name="ValueEngine", structured_output=concept, interview_outcome="ready")
    ctx.update(app_id=studio.HOST, user_id=studio.USER, chat_id="reading-value", run_build_binding=BINDING)
    result = await value.module.save_value_manifest(ctx)
    assert result["outcome"] == "approved", result
    approved, draft = records._versions[("concept", "concept")]
    assert (draft.version_number, approved.version_number) == (1, 2)
    assert approved.parent_build_record_id == draft.id
    advance = await complete("ValueEngine", "reading-value")
    assert advance and advance.next_workflows == ["ThemeCapture"]

    theme = await reply("ThemeCapture", "ThemeConfigAssemblerAgent", concept["concept_overview"],
                        saved_theme(), "CapturedThemeConfig")
    theme_ctx = {**ctx, "chat_id": studio.SOURCE_CHAT, "workflow_name": "ThemeCapture", "structured_output": theme}
    assert (await THEME.save_captured_theme(theme_ctx))["success"]
    THEME.emit_ui_surface.assert_awaited_once()
    assert THEME.emit_ui_surface.await_args.args[0] == "ThemePreviewCard"
    advance = await complete("ThemeCapture", studio.SOURCE_CHAT)
    assert advance and advance.next_transition_id == "coding_journey_selector"

    async def resume(**kwargs):
        assert (kwargs["app_id"], kwargs["user_id"], kwargs["chat_id"]) == (
            studio.HOST, studio.USER, studio.SOURCE_CHAT)
        assert kwargs["session_fields"]["run_build_binding"] == BINDING
        return kwargs["session_fields"]

    launch = AsyncMock(return_value=SimpleNamespace(
        chat_id="reading-design", workflow_id="DesignDocs", requested_workflow_id="DesignDocs",
        journey_id="build", websocket_url="/unused", routing_explanation="transition",
        rerouted_by_dependency=False))
    monkeypatch.setattr(studio.launcher, "launch_routed_workflow", launch)
    app = FastAPI()
    app.include_router(studio.transitions.router)
    app.dependency_overrides[studio.require_user_scope] = lambda: studio.UserPrincipal(
        user_id=studio.USER, app_id=studio.HOST, provider="test", roles=[], scopes=["access_as_user"],
        raw_claims={}, email=None, name="Fixture Owner")
    production_hooks = studio.platform_hooks.get_platform_hooks
    with monkeypatch.context() as transition_hooks:
        transition_hooks.setattr(studio.platform_hooks, "get_platform_hooks",
                                 lambda: SimpleNamespace(call_chat_session_fields=resume))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            response = await client.post("/api/transitions/resolve", json={
                "transition_id": "coding_journey_selector", "source_chat_id": studio.SOURCE_CHAT,
                "option_id": "guided", "context_variables": {"app_type": "greenfield_app"},
                "app_id": studio.HOST, "user_id": studio.USER})
    assert response.status_code == 200, response.text
    assert response.json()["workflow_id"] == "DesignDocs"
    launch.assert_awaited_once()
    assert launch.await_args.kwargs["routing_contribution"].require_exact_route
    assert launch.await_args.kwargs["session_router"]._target_app_id == studio.TARGET

    context = design._context(monetized=False)
    for key, val in {"run_build_binding": BINDING, "app_id": studio.HOST, "user_id": studio.USER,
                     "chat_id": response.json()["chat_id"], "concept_blueprint": ctx["concept_blueprint"]}.items():
        context.set(key, val)
    typed = await get_typed_candidate(detach(context.get("concept_blueprint")), book_bundle())
    tools = design.yaml.safe_load(Path("factory_app/workflows/DesignDocs/tools.yaml").read_text())["tools"]
    entry = next(tool for tool in tools if tool["function"] == "save_design_docs_bundle")
    wrapped = design.wrap_tool_outcome(design.save_design_doc.save_design_docs_bundle,
                                      design.ToolOutcomeSpec.model_validate(entry["outcome"]))
    result = await wrapped(context_variables=design.StructuredOutputOverlay(context, typed))
    assert result["outcome"] == "saved", result
    theme_record, = records._versions[("theme_capture", "theme_capture")]
    design_record, = records._versions[("design_docs", "design_docs")]
    assert context.get("design_docs_artifact_version_id") == design_record.id
    assert theme_record.canonical_inputs_version == design_record.canonical_inputs_version == {"concept": approved.id}
    assert all(r.app_id == studio.TARGET for r in (approved, draft, theme_record, design_record))
    assert summary_artifacts.verified_summary_payload(design_record)["access_policy_review"]["status"] == "approved"
    assert len(approvals) == 2
    print(f"concept={approved.id}@2 theme={theme_record.id}@1 design={design_record.id}@1")


    if with_plan:
        original = design_record
        candidate = book_bundle()
        candidate["backend_markdown"] += "\nA book creation event starts ReadingPlan; the internal receiver stores its result on the same private book."
        candidate["database_markdown"] += "\nThe plan is stored on the same owner-scoped book."
        surface = candidate["surface_map"]["surfaces"][0]
        surface.update(owned_mutations=["create_book"], events_emitted=[PLAN_EVENT])
        candidate["surface_map"]["surfaces"].append({
            "surface_id": "reading_plan", "label": "Reading plan", "surface_kind": "workflow", "owner": "app",
            "primary_entities": [], "owned_pages": [], "workflow_triggers": [PLAN_EVENT],
        })
        collection = candidate["data_contract"]["surfaces"][0]["collections"][0]
        fields = collection["fields"]
        for field_name in ("book_id", "title", "reading_plan"):
            if not any(field["name"] == field_name for field in fields):
                fields.append({"name": field_name, "type": "string", "required": field_name != "reading_plan",
                               "nullable": field_name == "reading_plan", "default": None, "enum": None})
        candidate["access_policy"]["roles"][0].update(
            role_id="reader", label="Reader", description="Signed-in readers managing only their own books.")
        candidate["access_policy"]["grants"][0].update(
            role_id="reader")
        context = design._context(monetized=False)
        for key, val in {"run_build_binding": BINDING, "app_id": studio.HOST, "user_id": studio.USER,
                         "chat_id": "reading-design-plan", "concept_blueprint": ctx["concept_blueprint"]}.items():
            context.set(key, val)
        typed = await get_typed_candidate(detach(context.get("concept_blueprint")), candidate)
        saved = await wrapped(context_variables=design.StructuredOutputOverlay(context, typed))
        assert saved["outcome"] == "saved", saved
        design_record, baseline = records._versions[("design_docs", "design_docs")]
        assert baseline == original
        assert design_record.version_number == 2 and design_record.parent_build_record_id == baseline.id
        summary = summary_artifacts.verified_summary_payload(design_record)
        assert summary["access_policy_review"]["status"] == "approved"
        assert summary["access_policy"]["grants"] == candidate["access_policy"]["grants"]
        assert summary["data_contract"]["surfaces"][0]["collections"][0]["tenancy"] == "per_user"
        assert any(PLAN_EVENT in (surface.get("events_emitted") or []) for surface in summary["surface_map"]["surfaces"])

    artifacts = importlib.import_module("mozaiksai.core.artifacts")
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: records)
    subscription_context = importlib.import_module("factory_app.workflows._shared.subscription_contract_context")
    monkeypatch.setattr(subscription_context, "get_artifact_store", lambda: records)
    subscription = importlib.import_module(
        "factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract")
    context.set("workflow_name", "SubscriptionContractDesigner")
    context.set("chat_id", "reading-subscription")
    context.set("structured_output", subscription_tests._no_contract_output())
    monkeypatch.setattr(subscription, "use_ui_tool", AsyncMock(return_value={"approved": True}))
    subscription_result = await subscription.save_subscription_contract(context)
    assert subscription_result["success"], subscription_result
    subscription_record, = records._versions[("subscription_contract", "subscription_contract")]
    assert subscription_record.canonical_inputs_version["design_docs"] == design_record.id

    # Use the actual generated-workflow archive pattern from the collection test.
    # This fixture declares a workflow. Its events and private-plan writes are not executed here.
    name = "ReadingPlan"
    files = bundles._minimal_workflow_files(name)
    if with_plan:
        template = result_fixture.entry(fields={"reading_plan": {"type": "str"}}, triggers=[PLAN_EVENT])
        by_path = {file["filename"]: file for file in files}
        by_path.update({file["filename"]: file for file in template["files"]})
        for path, file in by_path.items():
            file["content"] = (file["content"].replace("ReviewWorkflow", name)
                               .replace("tasks.review", "books.reading_plan"))
            if path == "orchestrator.yaml":
                doc = design.yaml.safe_load(file["content"])
                doc.update(schema_version="mozaiks.orchestrator.v1", max_turns=2, human_in_the_loop=False,
                           orchestration_pattern="ag2_network", initial_message="Arrange the private book into a short plan.")
                file["content"] = design.yaml.safe_dump(doc)
            elif path == "transition_graph.yaml":
                file["content"] = "transition_rules: [{source_agent: ResultAgent, target_agent: terminate, transition_type: after_turn}]"
            elif path == "tools.yaml":
                file["content"] = "tools: []\nlifecycle_tools: []"
        files = list(by_path.values())
    if with_plan:
        from zipfile import ZipFile
        prefix = "workflows/ReadingPlan/"
        with ZipFile(Path(__file__).parent / "approval-overlay.zip") as approval:
            by_path.update({
                path.removeprefix(prefix): {"filename": path.removeprefix(prefix),
                                            "content": approval.read(path).decode("utf-8").replace("ReviewAgent", "ResultAgent")}
                for path in approval.namelist() if path.startswith(prefix)
            })
        if with_plan == "reader-v2":
            v2_root = Path(__file__).parent.with_name("reading-plan-approval-v2")
            read_tools = design.yaml.safe_load(by_path["tools.yaml"]["content"])
            read_tools["tools"].append({
                "agent": "ResultAgent", "auto_tool_call": False, "bind_to_agent": True,
                "description": "Read the selected book using the authenticated reader session.",
                "file": "read_owned_book.py", "function": "read_owned_book", "tool_type": "Agent_Tool",
            })
            by_path["tools.yaml"]["content"] = design.yaml.safe_dump(read_tools)
            by_path["tools/read_owned_book.py"] = {
                "filename": "tools/read_owned_book.py",
                "content": (v2_root / "read_owned_book.py").read_text(encoding="utf-8-sig"),
            }
            definition = design.yaml.safe_load(by_path["agents.yaml"]["content"])
            definition["agents"][0]["system_message"] = (
                "Call read_owned_book for the selected book before proposing a plan. "
                "Use only that tool result, then request approve_plan, then finish."
            )
            by_path["agents.yaml"]["content"] = design.yaml.safe_dump(definition)
        files = list(by_path.values())
    entries = bundles._make_bundle_results([{"workflow_name": name, "files": files}])
    writer = bundles.generate_and_download_module
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    for key in ("record_workflow_export", "record_workflow_artifacts"):
        monkeypatch.setattr(writer, key, AsyncMock())
    monkeypatch.setattr(writer, "resolve_agent_api_url", lambda _: "https://fixture.test")
    monkeypatch.setattr(writer, "resolve_agent_websocket_url", lambda _: "wss://fixture.test")
    monkeypatch.setattr(writer, "use_ui_tool", AsyncMock(return_value={"status": "completed", "data": {}}))
    graph_export = importlib.import_module("factory_app.workflows._shared.context_graph.export_context")
    monkeypatch.setattr(graph_export, "publish_workflow_bundle_context", AsyncMock())
    generator = bundles._Context({
        "run_build_binding": BINDING, "app_id": studio.HOST, "chat_id": "reading-workflow",
        "user_id": studio.USER, "workflow_name": "AgentGenerator", "workflow_sequence": "build",
        "design_docs_artifact_version_id": design_record.id,
        "backend_design_document": context.get("backend_design_document"),
        "experience_spec_document": context.get("experience_spec_document"),
        "design_surface_map": detach(context.get("design_surface_map")),
        "subscription_contract_artifact_version_id": subscription_record.id,
        "subscription_contract": detach(context.get("subscription_contract")),
        "pack_name": "ReadingList", "workflow_bundle_results": entries,
        **bundles._registry_context(entries, "ReadingList"),
    })
    if with_plan:
        binding = {"agent": "ResultAgent", "module_id": "books", "event_type": PLAN_EVENT,
                   "result_write": PLAN_WRITE}
        item = {**plan_review.workflow(), "name": name, "design_surface_id": "reading_plan",
                "description": "Propose a private plan and call books.save_plan only after approval.", "result_write_plans": []}
        selection = {**plan_review.selection([item]), "pack_name": "ReadingList"}
        chosen = plan_review.partition.pattern_selection(PatternSelection=selection, context_variables=generator)
        assert chosen["outcome"] == "selected", chosen
        generator.set("structured_output", {"MermaidSequenceDiagram": {
            "workflow_name": "ReadingList", "diagram": "", "legend": [], "notes": None,
            "agent_message": "Review the Reading List plan.",
        }})
        async def approve_workflow(**kwargs):
            payload = kwargs["payload"]
            assert payload["review_id"]
            return {"action": "approve", "approved": True, "review_id": payload["review_id"]}
        monkeypatch.setattr(plan_review.review, "use_ui_tool", approve_workflow)
        reviewed = await plan_review.review.mermaid_sequence_diagram(context_variables=generator)
        assert reviewed["outcome"] == "approved", reviewed
    if with_plan:
        schemas, _ = load_workflow_structured_outputs("AgentGenerator")
        strategy = schemas["WorkflowStrategy"].model_validate({
            "workflow_name": "ReadingPlan", "workflow_description": "Read, propose, approve, save.",
            "human_in_loop": True, "pattern": ["Pipeline"], "workflow_startup_mode": "UserDriven",
            "workflow_stages": [], "task_batches": {"required": False, "mode": "none", "reason": None, "conveyors": []},
            "event_boundary": {"input_events": [], "emitted_events": [],
                "domain_event_rule": "Modules publish domain events after commits.",
                "module_actions": [{"capability_id": "books.save_plan", "module_id": "books",
                    "action_id": "save_plan", "purpose": "Save only after approval.", "commits_state": True}]},
        })
        assert strategy.event_boundary.module_actions[0].action_id == "save_plan"
        generator.set("design_docs_artifact_version_id", design_record.id)
        variant_result = await writer.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            context_variables=generator,
        )
        errors = generator.get("workflow_bundle_validation_errors")
        assert variant_result["status"] == "success", errors
        assert generator.get("workflow_bundle_validation_status") == "passed"
        variant_record, = records._versions[("workflow_bundle", "ReadingList")]
        variant_intake = bundles._Context({"run_build_binding": BINDING, "user_id": studio.USER,
            "upstream_workflow_bundle_artifact_version_id": variant_record.id})
        await hydrate_app_build_inputs(variant_intake)
        workflows = variant_intake.get("workflow_integration_metadata")["workflows"]
        assert all(not workflow["trigger_events"] for workflow in workflows)
        from mozaiksai.core.validation.generated_app import GeneratedAppValidationRequest, validate_generated_app_bundle
        with ZipFile(Path(__file__).parent / "variant.zip") as archive:
            app_files = {path.removeprefix("ReadingList/"): archive.read(path).decode("utf-8")
                         for path in archive.namelist()
                         if not path.startswith("ReadingList/workflows/")}
        if with_plan == "reader-v2":
            monkeypatch.syspath_prepend(str(v2_root))
            from selected_book_surface import materialize_selected_book_surface

            app_files.update(materialize_selected_book_surface(
                (Path(__file__).parent / "variant.zip").read_bytes()
            ))
        manifest = json.loads(app_files["app.json"])
        manifest["appId"] = studio.TARGET
        manifest["admins"] = [owner_email]
        app_files["app.json"] = json.dumps(manifest, sort_keys=True)
        reaction_path = "modules/books/contracts/reactions.yaml"
        reactions = design.yaml.safe_load(app_files[reaction_path])
        reactions["reactions"] = [item for item in reactions["reactions"] if item["event_type"] != PLAN_EVENT]
        app_files[reaction_path] = design.yaml.safe_dump(reactions)
        module_path = "modules/books/module.yaml"
        module = design.yaml.safe_load(app_files[module_path])
        module["permissions"] = [
            {"id": "books.create_book", "description": "Write your own book"},
            {"id": "books.list_books", "description": "Read your own books"},
        ]
        for action in module["actions"]:
            action["permissions"] = ["books.list_books" if action["id"] in {"get_plan", "read_owned_book", "list_owned_books"} else "books.create_book"]
        workflow, = workflows
        module["capabilities"] = [{"capability_id": workflow["capability_id"], "kind": "workflow",
            "target": workflow["workflow_name"], "title": "Make a reading plan", "permissions": ["books.create_book"]}]
        app_files[module_path] = design.yaml.safe_dump(module)
        validation = validate_generated_app_bundle(GeneratedAppValidationRequest(files=app_files))
        if not validation.passed:
            raise ValueError("\n".join(f"{item.code}@{item.path}: {item.message}" for item in validation.diagnostics
                                       if item.severity == "error"))
        from hashlib import sha256
        from factory_app.workflows.AppGenerator.tools import generate_and_download as app_writer
        from mozaiksai.core.artifacts import content_store
        from mozaiksai.core.semantics.archive import ArchiveEntry, build_deterministic_archive
        from mozaiksai.hosts import studio as studio_host
        from fastapi import HTTPException
        for key in ("backend_design_document", "experience_spec_document", "design_surface_map",
                    "subscription_contract", "subscription_contract_artifact_version_id"):
            variant_intake.set(key, context.get(key))
        variant_intake.set("design_docs_artifact_version_id", design_record.id)
        integration = result_fixture.validate_workflow_integration_contract(app_files, variant_intake)
        assert integration["passed"], integration["failed_tests"]
        variant_intake.set("app_bundle_acceptance_result", {"workflow_integration": integration})
        archive = tmp_path / "ReadingList.zip"
        raw = build_deterministic_archive(ArchiveEntry(path=f"ReadingList/{path}", content=body.encode())
                                          for path, body in app_files.items())
        archive.write_bytes(raw)
        monkeypatch.setattr(content_store, "get_artifact_content_store",
                            lambda: content_store.LocalArtifactContentStore(tmp_path))
        monkeypatch.setattr(app_writer, "_register_greenfield_app_context_for_bundle", AsyncMock())
        record = await app_writer._register_app_bundle_artifact_version(
            app_id=studio.TARGET, user_id=studio.USER, workflow_name="AppGenerator", chat_id=app_chat,
            bundle_name="ReadingList", zip_path=archive, context_variables=variant_intake, artifact_store=records)
        assert record.lifecycle_status == "draft" and record.validation_status == "pending"
        assert record.commit_metadata.author_user_id == studio.USER
        assert record.canonical_inputs_version["workflow_bundle"] == variant_record.id
        assert record.files_manifest[0].sha256 == sha256(raw).hexdigest()
        persisted = await records.get_build_record(app_id=studio.TARGET, build_record_id=record.id)
        assert persisted is not None and persisted.id == record.id
        assert persisted.version_number == record.version_number
        assert persisted.files_manifest[0].sha256 == sha256(raw).hexdigest()
        assert persisted.commit_metadata.author_user_id == studio.USER
        assert persisted.canonical_inputs_version["workflow_bundle"] == variant_record.id

        async def lookup(*, build_registry_id, owner_user_id):
            assert build_registry_id == BINDING["build_registry_id"]
            return {"app": {"app_id": studio.TARGET, "chat_app_id": studio.HOST}
                           if owner_user_id == studio.USER else None}
        if not handoff:
            monkeypatch.setattr(studio_host, "_get_app_registry_service",
                                lambda: SimpleNamespace(get_app_record=lookup))
        monkeypatch.setattr(studio_host, "get_artifact_store", lambda: records)
        principal = studio.UserPrincipal(user_id=studio.USER, app_id=studio.HOST, provider="test",
            roles=[], scopes=["access_as_user"], raw_claims={}, email=None, name="Fixture Owner")
        _, files = await studio_host._resolve_preview_artifact(principal, record.id, BINDING["build_registry_id"])
        assert "workflows/ReadingPlan/tools/approve_plan.py" in files
        if with_plan == "reader-v2":
            assert "workflows/ReadingPlan/tools/read_owned_book.py" in files
            assert "{selected_row.book_id}" in files["ui/pages/books.yaml"]
        assert "domain.books.book_created" not in files[reaction_path]
        foreign = studio.UserPrincipal(user_id="other-reader", app_id=studio.HOST, provider="test",
            roles=[], scopes=["access_as_user"], raw_claims={}, email=None, name="Other Reader")
        with pytest.raises(HTTPException) as denied:
            await studio_host._resolve_preview_artifact(foreign, record.id, BINDING["build_registry_id"])
        assert denied.value.status_code == 404
        if handoff:
            receipt = {
                "artifactId": record.id, "version": record.version_number,
                "archiveSha256": sha256(raw).hexdigest(), "workflowArtifactId": variant_record.id,
                "appId": studio.TARGET, "buildRegistryId": BINDING["build_registry_id"],
                "ownerSubject": studio.USER, "chatId": app_chat,
            }
            if with_plan == "reader-v2":
                from fixture_v2 import PRODUCT_COMMIT, SOURCE_ARCHIVE_SHA256

                receipt.update(fixtureVersion="reader-v2", productCommit=PRODUCT_COMMIT,
                               sourceArchiveSha256=SOURCE_ARCHIVE_SHA256)
            with (run_root / "reading-list-workbench.json").open("x", encoding="utf-8") as output:
                json.dump(receipt, output, sort_keys=True)
            print("reading_plan_variant=registered")
        return
    generator.set("design_docs_artifact_version_id", approved.id)
    with pytest.raises(ValueError, match="pinned design_docs input"):
        await writer.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"}, context_variables=generator)
    assert not any(family == "workflow_bundle" for family, _ in records._versions)
    generator.set("design_docs_artifact_version_id", design_record.id)
    result = await writer.generate_and_download(
        DownloadRequest={"confirmation_only": False, "storage_backend": "none"}, context_variables=generator)
    assert result["status"] == "success", result
    assert generator.get("workflow_bundle_validation_status") == "passed"
    workflow_record, = records._versions[("workflow_bundle", "ReadingList")]
    assert workflow_record.canonical_inputs_version == {
        "design_docs": design_record.id, "subscription_contract": subscription_record.id,
    }
    intake = bundles._Context({"run_build_binding": BINDING, "user_id": studio.USER,
                               "upstream_workflow_bundle_artifact_version_id": workflow_record.id})
    receipt = await hydrate_app_build_inputs(intake)
    assert receipt["source"] == "workflow_bundle_artifact"
    assert receipt["artifact_version_id"] == workflow_record.id
    assert intake.get("workflow_registry_source_artifact_version_id") == workflow_record.id
    if with_plan:
        app_metadata = intake.get("workflow_integration_metadata")
        generated, = app_metadata["workflows"]
        assert app_metadata["source_artifact_version_id"] == workflow_record.id
        assert PLAN_EVENT in [entry["event_type"] for entry in generated["trigger_events"]]

        # Adapt the canonical module/result scaffold, limited to temporary fixture files.
        app_files = {}
        for path, source in result_fixture.app_files(tmp_path / "app-fixture").items():
            path = path.replace("modules/tasks/", "modules/books/")
            for old, new in (
                ("domain.tasks.task_created", PLAN_EVENT), ("tasks.review", "books.reading_plan"),
                ("ReviewWorkflow", name), ('"save_summary"', '"apply_reading_plan_result"'),
                ("id: create\n", "id: create_book\n"), ("target: create\n", "target: create_book\n"),
                ('id: save_summary', 'id: apply_reading_plan_result'),
                ("task_id", "book_id"), ("summary", "reading_plan"), ("tasks", "books"), ("Task", "Book"),
            ):
                source = source.replace(old, new)
            app_files[path] = source
        app_files["modules/books/backend/handler.py"] = """
class BooksModule:
    async def create_book(self, ctx, *, title, book_id):
        await ctx.persistence.collection("books", "Book").insert_one({"book_id": book_id, "title": title, "status": "saved"})
        await ctx.emit("domain.books.book_created", {"book_id": book_id, "title": title})
        return {"book_id": book_id}

    async def list_books(self, ctx):
        return {"items": await ctx.persistence.collection("books", "Book").find_many({}, projection={"_id": 0})}
"""
        # Derive the source action's grants from the actual reviewed policy.
        manifest_path = "modules/books/module.yaml"
        manifest = design.yaml.safe_load(app_files[manifest_path])
        approved_policy = summary["access_policy"]
        assert any("create_book" in grant["actions"] and grant["role_id"] == "reader"
                   for grant in approved_policy["grants"])
        permission = "books.create_book"
        manifest["permissions"] = [{"id": permission, "description": "Create your own book"}]
        manifest["actions"][0]["permissions"] = [permission]
        manifest["actions"][0]["handler_method"] = "create_book"
        manifest["actions"][0]["input_schema"] = {"type": "object", "required": ["title", "book_id"]}
        manifest["actions"][0]["output_schema"] = {
            "type": "object", "required": ["book_id"],
            "properties": {"book_id": {"type": "string"}},
        }
        from factory_app.workflows.AppGenerator.tools.app_runtime_smoke import _record_id
        output_schema = manifest["actions"][0]["output_schema"]
        entity = SimpleNamespace(id_field="book_id")
        assert _record_id(entity, {"book_id": "synthetic-book"}, output_schema) == "synthetic-book"
        assert _record_id(entity, {}, output_schema) is None
        assert _record_id(entity, {"id": "synthetic-book"}, output_schema) is None
        manifest["permissions"].append({"id": "books.list_books", "description": "Read your own books"})
        manifest["actions"].append({
            "id": "list_books", "description": "Read your own books", "handler_method": "list_books",
            "permissions": ["books.list_books"],
            "output_schema": {"type": "object", "required": ["items"], "properties": {"items": {
                "type": "array", "items": {"type": "object", "properties": {
                    "book_id": {"type": "string"}, "title": {"type": "string"},
                    "reading_plan": {"type": ["string", "null"]},
                }},
            }}},
        })
        for capability in manifest["capabilities"]:
            capability["permissions"] = [permission]
        app_files[manifest_path] = design.yaml.safe_dump(manifest)
        approved_data = summary["data_contract"]
        app_files["data/contract.json"] = json.dumps(approved_data)
        compiled = await result_fixture.assemble_features(
            studio.TARGET, [{"code_files": [{"filename": path, "content": content}
                                            for path, content in app_files.items()]}],
            context_variables=intake, data_contract=approved_data)
        assert "code_files" in compiled, compiled
        staged = {file["filename"]: file["content"] for file in compiled["code_files"]}
        reactions = design.yaml.safe_load(staged["modules/books/contracts/reactions.yaml"])["reactions"]
        saved_plan, = [item for item in reactions if item["event_type"] == PLAN_EVENT]
        assert saved_plan["target"]["result_write"] == PLAN_WRITE
        assert result_fixture.validate_workflow_integration_contract(staged, intake)["passed"]
        if os.getenv("MOZAIKS_CHECK_READING_LIST_PREVIEW_ADMISSION") == "1":
            from mozaiksai.core.runtime.app.auth_contract import validate_app_auth_contract
            from mozaiksai.core.runtime.app.loader import AppLoader
            from mozaiksai.core.sandbox.preview_sessions import ArtifactPreviewSessionManager
            from mozaiksai.core.validation.generated_app import (
                GeneratedAppValidationRequest, validate_generated_app_bundle,
            )
            from mozaiksai.core.runtime.app.paths import app_bundle_workspace_path
            page, = summary["experience_spec"]["pages"]
            route = page["route"]
            seed = paired._candidate_files("A")
            manifest = json.loads(seed["app.json"])
            from factory_app.workflows.AppGenerator.tools.default_runtime_configs import app_admin_bootstrap
            intake.set("platform_user_email", owner_email)
            manifest.update(appId=studio.TARGET, appName="Reading List", startup={"landing_spot": route},
                            admins=app_admin_bootstrap(intake))
            surface = {"module_id": "books", "action_id": "list_books"}
            authoring = {
                "app.json": json.dumps(manifest),
                "config/shell.json": seed["config/shell.json"],
                "config/ai.json": seed["config/ai.json"],
                "ui/route_manifest.json": json.dumps({"pages": []}),
                "brand/theme_config.json": json.dumps(detach(theme_ctx["captured_theme_config"])),
                "ui/pages/books.yaml": paired._page("books", route, [
                    paired._section("books-heading", "PageHeader", {"title": "Reading List"}),
                    paired._section("books-list", "DataTable", {"data_source": surface, "data_key": "items",
                        "columns": [{"key": "title", "label": "Book"}, {"key": "reading_plan", "label": "Reading plan"}]}),
                    paired._section("add-book", "Form", {"fields": [
                        {"name": "title", "label": "Book title", "type": "text", "required": True},
                        {"name": "book_id", "label": "Book key", "type": "text", "required": True},
                    ], "submit_label": "Add book", "submit_action": {
                        "label": "Add book", "action_type": "submit",
                        "data_source": {"module_id": "books", "action_id": "create_book"},
                        "payload": [{"key": key, "value": "{form." + key + "}"} for key in ("title", "book_id")],
                    }}),
                ]),
            }
            intake.set("design_docs_build_artifact", design_record.model_dump(mode="json", by_alias=True))
            intake.set("design_docs_artifact_version_id", design_record.id)
            intake.set("design_surface_map", summary["surface_map"])
            intake.set("data_contract", approved_data)
            intake.set("experience_spec", summary["experience_spec"])
            from mozaiksai.core.workflow.generator_support.page_plan_utils import compile_authored_page_files
            intake.set("generated_files", app_files)
            authoring = compile_authored_page_files(authoring, payload={}, context=intake)
            files = {**app_files, **authoring}
            full = await result_fixture.assemble_features(
                studio.TARGET, [{"code_files": [{"filename": path, "content": content}
                                                for path, content in files.items()]}],
                context_variables=intake, data_contract=approved_data, design_surface_map=summary["surface_map"])
            mounted = {file["filename"]: file["content"] for file in full["code_files"]}
            identity = ArtifactPreviewSessionManager._validate_identity(
                SimpleNamespace(target_app_id=studio.TARGET), mounted.get("app.json"))
            assert identity["authRequired"] is True
            contract = validate_app_auth_contract(design.yaml.safe_load(mounted["config/auth.yaml"]))
            assert contract.routes.post_login_default == route and contract.routes.callback == "/auth/callback"
            validation = validate_generated_app_bundle(GeneratedAppValidationRequest(files=mounted))
            assert validation.passed, "\n".join(d.message for d in validation.diagnostics if d.severity == "error")
            integration_check = result_fixture.validate_workflow_integration_contract(mounted, intake)
            assert integration_check["passed"]
            from factory_app.workflows.AppGenerator.tools import generate_and_download as app_writer
            from mozaiksai.core.artifacts import content_store
            from mozaiksai.core.semantics.archive import ArchiveEntry, build_deterministic_archive
            from mozaiksai.hosts import studio as studio_host
            archive = tmp_path / "ReadingList.zip"
            archive.write_bytes(build_deterministic_archive(
                ArchiveEntry(path=f"ReadingList/{path}", content=content.encode("utf-8"))
                for path, content in mounted.items()
            ))
            (Path.cwd() / 'regenerated-base.zip').write_bytes(archive.read_bytes())
            monkeypatch.setattr(content_store, "get_artifact_content_store",
                                lambda: content_store.LocalArtifactContentStore(tmp_path))
            monkeypatch.setattr(app_writer, "_register_greenfield_app_context_for_bundle", AsyncMock())
            for key in ("backend_design_document", "experience_spec_document",
                        "subscription_contract", "subscription_contract_artifact_version_id"):
                intake.set(key, context.get(key))
            intake.set("app_bundle_acceptance_result", {"workflow_integration": integration_check})
            if handoff:
                from seed_runner import validate_parent

                await validate_parent(mounted, intake)
            from seed_runner import registration_phase

            with registration_phase("parent_save"):
                draft = await app_writer._register_app_bundle_artifact_version(
                    app_id=studio.TARGET, user_id=studio.USER, workflow_name="AppGenerator",
                    chat_id=app_chat, bundle_name="ReadingList", zip_path=archive,
                    context_variables=intake, artifact_store=records,
                )
                assert draft.lifecycle_status == "draft" and draft.validation_status == ("passed" if handoff else "pending")
                assert draft.canonical_inputs_version == {
                    "design_docs": design_record.id, "subscription_contract": subscription_record.id,
                    "theme_capture": theme_record.id, "workflow_bundle": workflow_record.id,
                }
            principal = studio.UserPrincipal(
                user_id=studio.USER, app_id=studio.HOST, provider="test", roles=[], scopes=["access_as_user"],
                raw_claims={}, email=None, name="Fixture Owner",
            )
            from fastapi import HTTPException

            async def get_fixture_registry(*, build_registry_id, owner_user_id):
                assert build_registry_id == BINDING["build_registry_id"]
                if owner_user_id != studio.USER:
                    return {"app": None}
                return {"app": {"app_id": studio.TARGET, "chat_app_id": studio.HOST}}
            monkeypatch.setattr(studio_host, "_get_app_registry_service",
                                lambda: SimpleNamespace(get_app_record=get_fixture_registry))
            monkeypatch.setattr(studio_host, "get_artifact_store", lambda: records)
            from seed_runner import registration_phase

            with registration_phase("parent_preview_admission"):
                app_id, resolved_files = await studio_host._resolve_preview_artifact(
                    principal, draft.id, BINDING["build_registry_id"])
            other = studio.UserPrincipal(
                user_id="unrelated-fixture-reader", app_id=studio.HOST, provider="test",
                roles=[], scopes=["access_as_user"], raw_claims={}, email=None, name="Fixture Reader")
            with pytest.raises(HTTPException) as denied:
                await studio_host._resolve_preview_artifact(other, draft.id, BINDING["build_registry_id"])
            assert denied.value.status_code == 404
            assert app_id == studio.TARGET
            assert resolved_files["app.json"] == mounted["app.json"]
            assert "workflows/ReadingPlan/orchestrator.yaml" in resolved_files
            print(f"reading_preview_artifact_resolved={draft.id} runtime_validation=pending")
            full_root = tmp_path / "reading-preview-candidate"
            workspace = {app_bundle_workspace_path(path): content for path, content in resolved_files.items()}
            for path, content in workspace.items():
                target = full_root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
            preview_app = await AppLoader.load(str(full_root / "app"))
            assert not preview_app.failed_module_names and any(module.name == "books" for module in preview_app.modules)
            assert (full_root / "workflows/ReadingPlan/orchestrator.yaml").is_file()
            assert identity["admins"] == [owner_email]
            from mozaiksai.core.sandbox.preview_runtime import PreviewConfigurationError, preview_environment
            if not handoff:
                with pytest.raises(PreviewConfigurationError, match="missing installed web shell dependencies"):
                    preview_environment(full_root / "app", preview_url="http://127.0.0.1:3000")
            if handoff:
                output = run_root / "reading-list-workbench.json"
                if seeded_parent is not None:
                    assert seeded_parent["artifactId"] == draft.id, "parent_handoff_artifact_mismatch"
                    assert seeded_parent["buildRegistryId"] == BINDING["build_registry_id"], "parent_handoff_registry_mismatch"
                    assert seeded_parent["chatId"] == draft.source_chat_id, "parent_handoff_chat_mismatch"
                    assert json.loads(output.read_text()) == seeded_parent, "parent_handoff_receipt_mismatch"
                    saved = await persistence_manager.fetch_owned_workflow_artifact(
                        app_id=studio.HOST, user_id=studio.USER, workflow_name="AppGenerator",
                        chat_id=seeded_parent["chatId"],
                    )
                    assert saved and saved["payload"]["artifact_version_id"] == draft.id, "parent_handoff_owned_readback"
                else:
                    from reading_list_runner import seed_registered_preview
                    from seed_runner import registration_phase

                    with registration_phase("parent_chat_seed"):
                        saved = await seed_registered_preview(
                            mongo_uri=owned_mongo, host_app_id=studio.HOST, owner_user_id=studio.USER,
                            target_app_id=studio.TARGET, build_registry_id=BINDING["build_registry_id"], draft_id=draft.id,
                            persist=persistence_manager, store=real_store)
                        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                        with os.fdopen(fd, "w") as stream:
                            json.dump(saved, stream)
            if handoff:
                from seed_runner import stage_pair

                await stage_pair(draft, store=real_store, host=studio.HOST, owner=studio.USER, root=run_root)
                print("reading_portable_pair=registered")
            print("reading_preview_static_admission=passed")
        runtime_root = tmp_path / "reading-runtime"
        for path, content in staged.items():
            if not path.startswith("modules/books/") and path != "data/contract.json":
                continue
            target = runtime_root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        loaded = ModuleLoader(str(runtime_root)).load("books")
        assert PLAN_EVENT in loaded.manifests.events.event_types
        receiver = next(action for action in loaded.definition.actions if action.id == PLAN_WRITE["action"])
        assert receiver.api_surface == "internal"
        collection = SimpleNamespace(insert_one=AsyncMock())
        runtime = SimpleNamespace(persistence=SimpleNamespace(collection=lambda *_: collection),
                                  emit=AsyncMock(), commit_workflow_result=AsyncMock(return_value={"status": "committed"}))
        await loaded.handler.create_book(runtime, title="Fixture book", book_id="fixture-book")
        collection.insert_one.assert_awaited_once_with({"book_id": "fixture-book", "title": "Fixture book", "status": "saved"})
        runtime.emit.assert_awaited_once_with(PLAN_EVENT, {"book_id": "fixture-book", "title": "Fixture book"})
        await getattr(loaded.handler, loaded.action_method_map[PLAN_WRITE["action"]])(
            runtime, reading_plan="Read one chapter on Saturday.")
        runtime.commit_workflow_result.assert_awaited_once_with({"reading_plan": "Read one chapter on Saturday."})
        # Import the host after the transition-only override has been restored.
        from mozaiksai.hosts import platform
        assert platform.get_platform_hooks is production_hooks
        mode = os.getenv("MOZAIKS_RUN_READING_LIST_REAL_MONGO")
        if mode in {"1", "preflight"}:
            from motor.motor_asyncio import AsyncIOMotorClient
            from mozaiksai.core.runtime.app.loader import AppLoader
            from mozaiksai.core.runtime.persistence import mongo
            from reading_list_mongo import verify_reading_list_persistence
            production_db = mongo.get_mongo_client
            production_load = AppLoader.load
            auth = request.getfixturevalue("http_runtime")
            # The shared HTTP helper supplies synthetic auth and an in-memory DB.
            # Keep the auth adapter, then restore the actual production DB factory.
            monkeypatch.setattr(mongo, "get_mongo_client", production_db)
            assert mongo.get_mongo_client is production_db
            assert AppLoader.load == production_load
            assert AsyncIOMotorClient.__module__ == "motor.motor_asyncio"
            await verify_reading_list_persistence(runtime_root, workflow_record, approved_data, auth,
                                                  monkeypatch, preflight=mode == "preflight")
        print(f"design={design_record.id}@2 event={PLAN_EVENT} receiver={PLAN_WRITE['action']} assembled=true")

    intake.set("upstream_workflow_bundle_artifact_version_id", design_record.id)
    with pytest.raises(ValueError, match="no integration metadata"):
        await hydrate_app_build_inputs(intake)
    print(f"subscription={subscription_record.id} workflow_bundle={workflow_record.id} intake={receipt['status']}")
