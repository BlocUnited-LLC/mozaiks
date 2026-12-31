"""Exercise the Studio chat's authorization and real turn routing without a provider."""
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from ag2.events import ModelMessage, ModelResponse
from ag2.knowledge import MemoryKnowledgeStore
from fastapi.testclient import TestClient
from pydantic import ValidationError

from factory_app.app.modules.app_registry.backend.repo import AppRegistryRepo
from factory_app.workflows.StudioAdvisor.tools import overview
from mozaiksai.control_plane import load_refinement_harness
from mozaiksai.core.adapters.ag2_network_runner import AG2NetworkRunner, AG2NetworkRunnerRequest
from mozaiksai.core.adapters.ag2_stream_storage import stream_id_for_run
from mozaiksai.core.artifacts import BuildRecord
from mozaiksai.core.artifacts.summary_artifacts import persist_summary_artifact
from mozaiksai.core.auth import UserPrincipal
from mozaiksai.core.dashboard import load_dashboard_manifest
from mozaiksai.core.data.persistence.namespaces import RuntimeCollections
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.session.launcher import admit_launch_context
from mozaiksai.core.workflow.agents import factory
from mozaiksai.core.workflow.context.adapter import create_context_container
from mozaiksai.core.workflow.context.authority import build_context_authority_policy
from mozaiksai.core.workflow.context.derived import DerivedContextManager
from mozaiksai.core.workflow.contract_validation import validate_workflow_context_contract
from mozaiksai.core.workflow.orchestration_patterns import _project_ag2_wal_to_mozaiks_transport
from mozaiksai.core.workflow.outputs.structured import (
    get_provider_response_model,
    get_structured_outputs_for_workflow,
)
from mozaiksai.core.workflow.pack.config import (
    load_global_pack_graph,
    require_workflow_sequence_member,
)

WORKFLOW = "StudioAdvisor"
REVIEW = "confirm_recommended_workflow"
APP = {
    "app_id": "lesson-ledger", "owner_user_id": "owner", "chat_app_id": "studio",
    "build_registry_id": "registry-1", "name": "Lesson Ledger", "lifecycle_state": "review",
    "current_build_run": {"active_workflow_id": "AppReview", "artifact_version_id": "private-draft"},
    "build_context_profile": {"private": "sensitive instructions"},
}
REPORT = {
    "app": {"app_id": "lesson-ledger"}, "period": {"id": "30d"},
    "registry": {"mrr": {"unit": "currency_usd"}, "active_users": {"unit": "count"}},
    "metrics": {"mrr": {"available": True, "value": 22.50}, "active_users": {"available": True, "value": 0}},
}


@pytest.fixture
def artifacts(monkeypatch):
    store = AsyncMock()
    store.list_build_records.return_value = []
    monkeypatch.setattr(overview, "get_artifact_store", lambda: store)
    return store


@pytest.fixture
def services(monkeypatch, artifacts):
    registry = AsyncMock(return_value={"app": deepcopy(APP)})
    metrics = AsyncMock(return_value=deepcopy(REPORT))
    monkeypatch.setattr(overview.AppRegistryService, "get_app_record", registry)
    monkeypatch.setattr(overview.OwnerAnalyticsService, "app_analytics", metrics)
    return registry, metrics


@pytest.fixture
def context(monkeypatch):
    monkeypatch.setattr(overview, "active_workflow_tool_run", lambda: (WORKFLOW, "studio", "chat", "owner"))
    return factory.ContextVariablesBridge({
        "project_registry_id": "registry-1", "project_verified": True, "project_facts": {"mrr": 999},
        "app_id": "forged", "user_id": "somebody-else",
    })


@pytest.mark.asyncio
async def test_project_rechecks_owner_scope_and_projects_only_available_facts(services, context):
    registry, metrics = services
    await overview.read_project_facts(context)
    registry.assert_awaited_once_with(owner_user_id="owner", build_registry_id="registry-1")
    assert metrics.await_args.args[0]["app_id"] == "lesson-ledger"
    assert metrics.await_args.args[1].period_id == "30d"
    assert context.get("project_verified") is True
    assert context.get("project_facts") == {
        "name": "Lesson Ledger", "lifecycle_state": "review", "saved_draft": True,
        "recorded_build_step": "AppReview", "mrr": 22.50, "active_users": 0,
    }
    metrics.return_value["metrics"]["mrr"]["available"] = False
    metrics.return_value["registry"]["active_users"]["unit"] = "percent"
    await overview.read_project_facts(context)
    assert "mrr" not in context.get("project_facts")
    assert "active_users" not in context.get("project_facts")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["owner_user_id", "chat_app_id", "build_registry_id", "lifecycle_state"])
async def test_mismatch_clears_prior_facts_before_reading_metrics(services, context, field):
    registry, metrics = services
    registry.return_value["app"][field] = "other"
    await overview.read_project_facts(context)
    assert context.get("project_verified") is False
    assert context.get("project_facts") is None
    metrics.assert_not_awaited()


@pytest.mark.asyncio
async def test_uses_only_verified_proposal_bound_to_selected_app(monkeypatch, services, artifacts, context):
    registry, _ = services
    registry.return_value["app"].update(name="Untitled app", name_status="provisional")
    binding = {"build_registry_id": "registry-1", "build_id": "b1", "target_app_id": "lesson-ledger", "phase": "genesis"}
    source = AsyncMock(return_value={"workflow_name": "ValueEngine", "run_build_binding": binding})
    monkeypatch.setattr(AppRegistryRepo, "get_owned_document_session", source)
    await persist_summary_artifact(
        app_id="lesson-ledger", artifact_kind="concept", source_workflow="ValueEngine",
        author_user_id="owner", source_chat_id="origin", artifact_store=artifacts,
        summary_payload={
            "app_id": "lesson-ledger", "build_registry_id": "registry-1", "build_id": "b1", "review_id": "proposal",
            "app_name": "Lesson Ledger", "concept_overview": "Track fees for piano lessons.",
            "target_user": "Piano teachers", "api_endpoints": ["private"],
        },
    )
    version = BuildRecord(
        id="proposal", version_number=1, lineage_root_id="proposal", **artifacts.create_build_record.await_args.kwargs
    )
    artifacts.list_build_records.return_value = [version]
    await overview.read_project_facts(context)
    source.assert_awaited_once_with(app_id="studio", owner_user_id="owner", chat_id="origin")
    facts = context.get("project_facts")
    assert facts["name"] == "Lesson Ledger" and facts["target_user"] == "Piano teachers"
    assert "api_endpoints" not in facts and "review_id" not in facts
    binding["build_registry_id"] = "other"
    await overview.read_project_facts(context)
    assert "target_user" not in context.get("project_facts")
    binding["build_registry_id"] = "registry-1"
    version.commit_metadata.metadata["summary_payload"]["target_user"] = "Unverified"
    await overview.read_project_facts(context)
    assert "target_user" not in context.get("project_facts")


@pytest.mark.asyncio
async def test_no_runtime_identity_cannot_use_caller_supplied_identity(services):
    registry, metrics = services
    context = factory.ContextVariablesBridge({"user_id": "owner", "app_id": "studio", "project_registry_id": "registry-1"})
    await overview.read_project_facts(context)
    assert context.get("project_verified") is False
    registry.assert_not_awaited()
    metrics.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [None, ["registry-1"], "", "bad id"])
async def test_invalid_selection_never_reaches_owner_data(services, context, selection):
    registry, metrics = services
    context.set("project_registry_id", selection)
    await overview.read_project_facts(context)
    assert context.get("project_verified") is False
    assert context.get("project_facts") is None
    registry.assert_not_awaited()
    metrics.assert_not_awaited()


@pytest.mark.asyncio
async def test_metrics_failure_or_wrong_app_never_reuses_prior_numbers(services, context):
    _, metrics = services
    metrics.return_value["app"]["app_id"] = "other"
    await overview.read_project_facts(context)
    assert "mrr" not in context.get("project_facts")
    metrics.side_effect = RuntimeError("private failure")
    await overview.read_project_facts(context)
    assert context.get("project_verified") is True
    assert "mrr" not in context.get("project_facts")


def test_advisor_output_is_closed_and_requires_an_explicit_nullable_hint():
    registry = get_structured_outputs_for_workflow(WORKFLOW)
    assert set(registry) == {"AdvisorAgent"}
    assert "AdvisorAgent" not in factory.workflow_manager.get_auto_tool_agents(WORKFLOW)
    model = registry["AdvisorAgent"]
    for contract in (model, get_provider_response_model(model)):
        assert set(contract.model_fields) == {"agent_message", "action_id"}
        advice = {"agent_message": "Review your project.", "action_id": None}
        hint = {**advice, "action_id": REVIEW}
        for valid in (advice, hint):
            assert contract.model_validate(valid).model_dump(mode="json") == valid
        for invalid in (
            {"agent_message": "No explicit choice"}, {"action_id": REVIEW},
            {**hint, "action_id": "run_recommended_workflow"}, {**hint, "action_id": "full_rebuild"},
            {**hint, "action_id": "null"}, {**hint, "action_id": True},
        ):
            with pytest.raises(ValidationError):
                contract.model_validate(invalid)
        for field in ("workflow_id", "target", "app_id", "user_id", "accepted", "version", "params", "context"):
            with pytest.raises(ValidationError):
                contract.model_validate({**hint, field: "override"})


def test_overview_review_matches_the_factory_core_restart():
    root = Path(__file__).resolve().parents[1] / "factory_app"
    manifest = load_dashboard_manifest(root / "app")
    portal, = [p for p in manifest.app.enabled_portals() if p.id == "overview"]
    action, = [*portal.actions, *(a for panel in portal.panels for a in panel.actions)]
    assert (action.id, action.type, action.target) == (REVIEW, "workflow_sequence", "full_rebuild")
    assert action.requires_confirmation and not action.params and not action.context
    harness = load_refinement_harness(app_root=root / "app")
    assert harness.routing_for_artifact("app_bundle").routes.core.workflow_sequence == action.target
    pack = load_global_pack_graph(root / "workflows")
    journey = require_workflow_sequence_member(pack, action.target, "ValueEngine")
    assert journey.steps[0].workflows == ["ValueEngine"]


@pytest.mark.asyncio
async def test_real_network_followup_rechecks_ownership_before_answering(monkeypatch, services):
    registry, metrics = services
    cfg = factory.workflow_manager.get_config(WORKFLOW)
    validate_workflow_context_contract(workflow_name=WORKFLOW, workflow_config=cfg)
    rules = cfg["transition_graph"]["transition_rules"]
    policy = build_context_authority_policy(
        workflow_name=WORKFLOW, definitions=cfg["context_variables"]["definitions"], transition_rules=rules
    )
    assert policy.can_write("project_registry_id", writer_id="caller_input")
    assert policy.variables["project_registry_id"].persisted
    assert not policy.variables["project_registry_id"].model_visible
    for field in ("project_facts", "project_verified"):
        assert not policy.can_write(field, writer_id="caller_input")
        assert not policy.variables[field].persisted
    assert cfg["context_variables"]["agents"]["AdvisorAgent"]["variables"] == ["project_facts"]
    assert "ProjectFactsAgent" not in cfg["visual_agents"]

    # Exercise the actual prompt and routing. Replace only the provider with an offline response.
    calls = []
    schemas = get_structured_outputs_for_workflow(WORKFLOW)
    advice = {"agent_message": "Lesson Ledger", "action_id": None}
    hint = {"agent_message": "A new audience would change the whole app.", "action_id": REVIEW}
    replies = iter((advice, advice, hint))

    class OfflineConfig:
        model = "gpt-4.1"
        provider = "openai"

        def copy(self):
            return self

        def create(self):
            async def client(events, context, **kwargs):
                calls.append(("\n".join(context.prompt), str(events)))
                return ModelResponse(ModelMessage(json.dumps(next(replies))))
            return client

    config = AsyncMock(return_value=(None, {"config_list": [{"model": "gpt-4.1", "api_type": "openai"}]}))
    monkeypatch.setattr("mozaiksai.core.workflow.llm_config.get_llm_config", config)
    monkeypatch.setattr("mozaiksai.core.workflow.outputs.structured.get_llm_for_workflow", config)
    monkeypatch.setattr(factory, "llm_config_to_ag2_config", lambda _: OfflineConfig())
    launch = admit_launch_context(WORKFLOW, {"project_registry_id": "registry-1"}, writer_id="caller_input")
    inputs = {"user_id": "owner", **launch}
    context = create_context_container(inputs, authority_policy=policy)
    agents = await factory.create_agents(WORKFLOW, context)
    opened = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name=WORKFLOW, chat_id="chat", app_id="studio", agents=agents,
        initial_agent_name=cfg["initial_agent"], initial_message=".", transition_rules=rules,
        context_variables=inputs, context_authority_policy=policy, structured_registry=schemas,
        knowledge_store=MemoryKnowledgeStore(), idle_timeout_seconds=5,
    ))
    assert opened.status is RunStatus.PAUSED, opened.error
    registry.assert_not_awaited()
    assert not calls
    derived = DerivedContextManager(WORKFLOW, {}, context)
    transport = AsyncMock()
    await _project_ag2_wal_to_mozaiks_transport(
        runner_result=opened, transport=transport, persistence_manager=AsyncMock(), chat_id="chat",
        app_id="studio", agent_name_by_id=opened.agent_name_by_id, initial_sequence=0,
        derived_context_manager=derived, structured_registry=schemas,
    )
    transport.send_event_to_ui.assert_not_awaited()
    first = await opened.live_run.continue_with_user_message("Is my app ready?")
    assert first.status is RunStatus.PAUSED, first.error
    assert first.structured_outputs[-1]["structured_data"] == advice
    prompt, history = calls[0]
    assert "Lesson Ledger" in prompt and "22.5" in prompt
    assert "registry-1" not in prompt and "sensitive instructions" not in prompt
    assert "Is my app ready?" in history
    metrics.return_value["metrics"]["mrr"]["value"] = 42.75
    second = await first.live_run.continue_with_user_message("What is my revenue?")
    assert second.status is RunStatus.PAUSED, second.error
    prompt, history = calls[1]
    assert "42.75" in prompt and "22.5" not in prompt
    assert "What is my revenue?" in history
    change = await second.live_run.continue_with_user_message("Rebuild this app for a different audience.")
    assert change.status is RunStatus.PAUSED, change.error
    assert change.structured_outputs[-1]["structured_data"] == hint
    registry.return_value = {"app": None}
    denied = await change.live_run.continue_with_user_message("Read it again.")
    assert denied.status is RunStatus.PAUSED, denied.error
    assert denied.wal[-1]["event_data"]["body"] == overview.explain_unavailable()
    for turn, expected in (
        (first, "Lesson Ledger"), (change, hint["agent_message"]), (denied, overview.explain_unavailable()),
    ):
        transport = AsyncMock()
        await _project_ag2_wal_to_mozaiks_transport(
            runner_result=turn, transport=transport, persistence_manager=AsyncMock(), chat_id="chat",
            app_id="studio", agent_name_by_id=turn.agent_name_by_id, initial_sequence=0,
            derived_context_manager=derived, structured_registry=schemas,
        )
        transport.send_event_to_ui.assert_awaited_once()
        assert transport.send_event_to_ui.await_args.args[0]["content"] == expected
    assert len(calls) == 3
    assert registry.await_count == 4
    assert metrics.await_count == 3


@pytest.fixture
def advisor_sessions(monkeypatch):
    from mozaiksai.core.session.launcher import _PERSISTENCE_MANAGER
    from mozaiksai.hosts import studio

    record = deepcopy(APP)
    actor = UserPrincipal(user_id="owner", app_id="studio", roles=["user"], scopes=[], email=None,
                          name=None, raw_claims={}, auth_provenance="token_validated")
    monkeypatch.setitem(studio.app.dependency_overrides, studio.require_user_scope, lambda: actor)
    state = studio.app.state
    monkeypatch.setattr(state, "loaded_app_id", "studio", raising=False)
    for key in ("list_studio_app_bindings", "resolve_studio_dashboard_app_id", "studio_dashboard_advisor_workflow",
                "verify_studio_advisor_owner"):
        monkeypatch.setattr(state, key, None, raising=False)

    async def lookup(*, owner_user_id, app_id=None, build_registry_id=None):
        matches = app_id == "lesson-ledger" or build_registry_id == "registry-1"
        return {"app": record if owner_user_id == "owner" and matches else None}

    monkeypatch.setattr(studio, "_get_app_registry_service", lambda: Mock(get_app_record=lookup))
    sessions, events = Mock(), Mock()
    sessions.database = {RuntimeCollections.AG2_STREAM_EVENTS: events}
    monkeypatch.setattr(_PERSISTENCE_MANAGER, "_coll", AsyncMock(return_value=sessions))
    return SimpleNamespace(client=TestClient(studio.app), state=state, actor=actor, record=record,
                           sessions=sessions, events=events)


LOCAL_PATH = "/api/studio/apps/lesson-ledger/advisor/sessions"
DASHBOARD_PATH = "/api/studio/apps/selected-app/advisor/sessions"


@pytest.mark.parametrize("field,value", [
    ("owner_user_id", "wrong"), ("chat_app_id", "wrong"), ("build_registry_id", None), ("app_id", "wrong"),
])
def test_advisor_history_checks_dashboard_and_host_ownership_before_reading(advisor_sessions, field, value):
    p = advisor_sessions
    p.record[field] = value
    assert p.client.get(LOCAL_PATH).status_code == 404
    p.sessions.find.assert_not_called()


def test_advisor_history_denies_other_project_user_and_visitor(advisor_sessions):
    p = advisor_sessions
    assert p.client.get(DASHBOARD_PATH).status_code == 404
    p.actor.user_id = "other"
    assert p.client.get(LOCAL_PATH).status_code == 404
    p.actor.auth_provenance = "anonymous"
    assert p.client.get(LOCAL_PATH).status_code == 403
    p.sessions.find.assert_not_called()


@pytest.fixture
def mapped_advisor(advisor_sessions):
    p = advisor_sessions
    p.state.studio_dashboard_advisor_workflow = "DashboardAdvisor"
    p.state.list_studio_app_bindings = AsyncMock(return_value=[{
        "target_app_id": "lesson-ledger", "dashboard_app_id": "selected-app", "build_registry_id": "registry-1",
    }])
    return p


def test_mapped_history_requires_both_validated_binding_and_explicit_workflow(mapped_advisor):
    p = mapped_advisor
    bindings = p.state.list_studio_app_bindings
    p.state.studio_dashboard_advisor_workflow = None
    assert p.client.get(DASHBOARD_PATH + "?workflow=DashboardAdvisor").status_code == 404
    p.state.studio_dashboard_advisor_workflow = "DashboardAdvisor"
    for rows in ([], bindings.return_value * 2, [{**bindings.return_value[0], "target_app_id": "wrong"}]):
        bindings.return_value = rows
        assert p.client.get(DASHBOARD_PATH).status_code == 404
    p.state.list_studio_app_bindings = None
    assert p.client.get(LOCAL_PATH).status_code == 404
    p.sessions.find.assert_not_called()


@pytest.mark.parametrize("mapped", [False, True])
def test_advisor_history_selects_only_first_owner_questions_for_verified_project(advisor_sessions, request, mapped):
    p = advisor_sessions
    sessions, events = p.sessions, p.events
    if mapped:
        request.getfixturevalue("mapped_advisor")
    registry = "selected-app" if mapped else "registry-1"
    updated = datetime(2026, 2, 3, 14, 30, tzinfo=UTC)
    rows = [
        {"_id": name, "project_registry_id": registry, "last_updated_at": updated}
        for name in ("recent", "empty", "older")
    ]
    rows.append({"_id": "array", "project_registry_id": [registry, "other"], "last_updated_at": updated})
    rows.append({"_id": "other", "project_registry_id": "registry-1" if mapped else "selected-app", "last_updated_at": updated})
    sessions.find.return_value.sort.return_value.to_list = AsyncMock(return_value=rows)
    recent, empty, older = [str(stream_id_for_run("studio", name)) for name in ("recent", "empty", "older")]
    events.aggregate.return_value.to_list = AsyncMock(return_value=[
        {"_id": older, "question": "x" * 150},
        {"_id": recent, "question": " What   is my\nrevenue? "},
    ])
    response = p.client.get(DASHBOARD_PATH if mapped else LOCAL_PATH,
                            params={"workflow_name": "OtherWorkflow", "project_registry_id": "other"})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    if mapped:
        p.state.list_studio_app_bindings.assert_awaited_once_with(
            host_app_id="studio", owner_user_id="owner", dashboard_app_id="selected-app"
        )
    assert sessions.find.call_args.args[0] == {
        "app_id": "studio", "user_id": "owner", "workflow_name": "DashboardAdvisor" if mapped else WORKFLOW,
        "project_registry_id": registry, "status": 0,
    }
    sessions.find.return_value.sort.assert_called_once_with("last_updated_at", -1)
    pipeline = events.aggregate.call_args.args[0]
    assert pipeline[0]["$match"] == {
        "app_id": "studio", "stream_id": {"$in": [recent, empty, older]}, "event_class": "TextInput",
        "event_payload.metadata.source": "workflow_user", "event_payload.metadata.user_id": "owner",
    }
    assert pipeline[1]["$sort"]["sequence"] == 1
    assert pipeline[2]["$group"]["question"] == {"$first": "$event_payload.content"}
    assert response.json() == {"sessions": [
        {"chat_id": "recent", "label": "What is my revenue?", "updated_at": updated.isoformat()},
        {"chat_id": "older", "label": "x" * 79 + "\u2026", "updated_at": updated.isoformat()},
    ]}


def test_advisor_history_empty_project_does_not_read_streams_or_start_a_chat(advisor_sessions):
    p = advisor_sessions
    p.sessions.find.return_value.sort.return_value.to_list = AsyncMock(return_value=[])
    assert p.client.get(LOCAL_PATH).json() == {"sessions": []}
    p.events.aggregate.assert_not_called()
    p.sessions.insert_one.assert_not_called()


@pytest.fixture
def saved_advisor(advisor_sessions, monkeypatch):
    from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
    from mozaiksai.core.session import router
    from mozaiksai.core.session.launcher import _PERSISTENCE_MANAGER
    from mozaiksai.hosts import studio

    p = advisor_sessions
    p.hooks = PlatformHookRegistry()
    studio.register_studio_platform_hooks(p.hooks)
    monkeypatch.setattr(PlatformHookRegistry, "_instance", p.hooks)
    p.router = router.SessionRouter(persistence=_PERSISTENCE_MANAGER)
    monkeypatch.setattr(router, "_router", p.router)
    p.chat = {"_id": "saved", "app_id": "studio", "user_id": "owner", "workflow_name": WORKFLOW,
              "project_registry_id": "registry-1"}

    async def find_one(query, projection):
        if all(p.chat.get(key) == value for key, value in query.items()):
            return {key: value for key, value in p.chat.items() if key == "_id" or key in projection}

    p.sessions.find_one = AsyncMock(side_effect=find_one)
    return p


@pytest.mark.asyncio
@pytest.mark.parametrize("mapped", [False, True])
async def test_advisor_revocation_stops_socket_and_explicit_replay(saved_advisor, monkeypatch, mapped):
    from mozaiksai.core.transport.run_replay import WorkflowRunReplayer
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.hosts import platform

    p = saved_advisor
    if mapped:
        # The host can verify a dashboard owner even before a build is linked.
        p.state.studio_dashboard_advisor_workflow = "DashboardAdvisor"
        p.state.verify_studio_advisor_owner = AsyncMock(return_value=True)
        p.chat.update(workflow_name="DashboardAdvisor", project_registry_id="selected-app")
    workflow = p.chat["workflow_name"]
    socket = SimpleNamespace(query_params={}, close=AsyncMock())
    conn = {"websocket": socket, "user_id": "owner", "app_id": "studio", "workflow_name": workflow}
    transport = SimpleNamespace(connections={"saved": conn}, send_event_to_ui=AsyncMock(), handle_websocket=AsyncMock())
    replay = AsyncMock(return_value={})
    monkeypatch.setattr(WorkflowRunReplayer, "handle_resume_request", replay)
    await SimpleTransport._handle_resume_request(transport, "saved", -1, socket)
    replay.assert_awaited_once()
    p.sessions.find_one.assert_awaited_with(
        {"_id": "saved", "app_id": "studio", "user_id": "owner", "workflow_name": workflow},
        {"project_registry_id": 1},
    )
    if mapped:
        p.state.verify_studio_advisor_owner.assert_awaited_once_with(
            host_app_id="studio", owner_user_id="owner", dashboard_app_id="selected-app",
        )
        p.state.verify_studio_advisor_owner.return_value = False
    else:
        p.record["owner_user_id"] = "new-owner"

    # A second replay on the original socket must recheck the project.
    with pytest.raises(ValueError, match="Workflow session is unavailable"):
        await SimpleTransport._handle_resume_request(transport, "saved", -1, socket)
    replay.assert_awaited_once()

    # A fresh connection must fail before resolving another chat or emitting metadata.
    monkeypatch.setattr(platform.runtime_app, "_chat_coll", AsyncMock(return_value=p.sessions))
    monkeypatch.setattr(platform.runtime_app, "simple_transport", transport)
    monkeypatch.setattr(platform, "authenticate_websocket_with_path_binding", AsyncMock(return_value=p.actor))
    monkeypatch.setattr(platform, "get_ordered_workflow_names", lambda: [workflow])
    monkeypatch.setattr(platform, "is_runnable_workflow_name", lambda name: name == workflow)
    monkeypatch.setattr(p.router, "resolve_resume", AsyncMock())
    await platform.websocket_endpoint(socket, workflow, "studio", "saved", "owner")
    socket.close.assert_awaited_once_with(code=1011, reason="Session validation failed")
    p.router.resolve_resume.assert_not_awaited()
    transport.send_event_to_ui.assert_not_awaited()
    transport.handle_websocket.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [None, ["selected-app"], "bad id"])
async def test_advisor_resume_refuses_invalid_stored_project_before_host_lookup(saved_advisor, selection):
    from mozaiksai.core.session import get_session_router_for_chat

    p = saved_advisor
    p.state.studio_dashboard_advisor_workflow = "DashboardAdvisor"
    p.state.verify_studio_advisor_owner = AsyncMock(return_value=True)
    p.chat.update(workflow_name="DashboardAdvisor", project_registry_id=selection)
    with pytest.raises(ValueError, match="Advisor conversation is unavailable"):
        await get_session_router_for_chat(app_id="studio", user_id="owner", chat_id="saved")
    p.state.verify_studio_advisor_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_mapped_resume_requires_explicit_current_ownership(saved_advisor, mapped_advisor):
    from mozaiksai.core.session import get_session_router_for_chat

    p = saved_advisor
    p.chat.update(workflow_name="DashboardAdvisor", project_registry_id="selected-app")
    for verify in (None, AsyncMock(return_value=1), AsyncMock(return_value=None)):
        p.state.verify_studio_advisor_owner = verify
        with pytest.raises(ValueError, match="Advisor conversation is unavailable"):
            await get_session_router_for_chat(app_id="studio", user_id="owner", chat_id="saved")


@pytest.mark.asyncio
async def test_advisor_guard_does_not_require_a_saved_chat_at_launch_or_query_other_workflows(saved_advisor):
    p = saved_advisor
    await p.hooks.call_chat_session_fields("studio", "owner", WORKFLOW, "new", phase="prepare")
    await p.hooks.call_chat_session_fields("studio", "owner", "OtherWorkflow", "other", phase="resume")
    p.sessions.find_one.assert_not_awaited()
