"""Exercise the shipped Factory contracts through AG2 and the capped Luna Responses gateway."""
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ag2.knowledge import MemoryKnowledgeStore
from fastapi import FastAPI, Request

from factory_app.app.modules.app_registry.backend.service import AppRegistryService
from mozaiksai.core.adapters import ag2_network_runner as network
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.runtime.composition.platform_hooks import (
    PlatformExtensionBundle,
    PlatformHookRegistry,
)
from mozaiksai.core.workflow.agents.factory import create_agents
from mozaiksai.core.workflow.context import variables
from mozaiksai.core.workflow.orchestration_patterns import _dispatch_agent_packet_output
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from tests.factory_context import factory_context
from tests.test_builder_artifact_store import _FakePersistenceManager
from tests.test_factory_auto_tool_acceptance import _payload_for, factory_manager  # noqa: F401
from tests.test_journey_luna_responses import (
    SETTLED,
    UPSTREAM,
    completed,
    launch_cli,
    loopback,
    meter,
    only_loopback,  # noqa: F401 - registered as a pytest fixture
    rows,
    wire,
    worker_environment,
)

OUTPUT_LIMIT = 4096
BRIEF = "The reader wants their book collection to be private."
FINDINGS = "Supplied interview fact: private book collections. Assumption: a reading reminder may help."
OVERVIEW = "Save a private shelf and a reading status for each book."
REVIEW_ID = "9" * 64
REPORT = {"report_id": "b" * 64, "summary": "A calendar can already send a reading reminder."}
OPPORTUNITY = {
    "agent_message": FINDINGS, "industry": "Personal reading", "task": "Save reading progress privately",
    "decision_focus": "new_app", "switching_reason": "A timely reminder could make digital setup worthwhile.",
    "peer_question": "If your reading app could do one more thing, what would help?",
    "peer_hypotheses": ["A reader might want reminders.", "Some readers may prefer a paper bookmark."],
    "alternatives": [{"name": "Paper bookmark", "feature": "Page marker", "problem_served": "Remember a page",
                      "limitation": "No automatic reminders", "basis": "hypothesis"}],
    "unmet_need": "A reader may forget to return to a book.", "next_check": "Compare return rates after a week.",
}


@pytest.fixture
def concept_store(monkeypatch):
    store = BuilderArtifactStore(pm=_FakePersistenceManager())
    store.save_concept = AsyncMock(wraps=store.save_concept)
    store.finish_concept_review = AsyncMock(return_value=True)
    store.choices = []

    async def approve(tool_id, payload, **kwargs):
        if tool_id == "record_opportunity_review":
            store.save_concept.assert_not_awaited()
            store.choices.append((payload, kwargs))
            return {"action": "use_evidence", "review_id": REVIEW_ID, "report_id": REPORT["report_id"],
                    "ui_event_id": "server-ui-event"}
        assert tool_id == "save_value_manifest"
        draft = store.save_concept.await_args.kwargs["concept_record"]
        assert payload["review_id"] == draft["review_id"]
        assert payload["blueprint"]["mvp_scope"]["core_features"] == draft["Blueprint"]["core_features"]
        assert payload["concept_overview"] == draft["ConceptOverview"]
        assert payload["blueprint"]["opportunity_review"] == OPPORTUNITY
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    monkeypatch.setattr("mozaiksai.core.data.persistence.artifact_store.BuilderArtifactStore", lambda: store)
    monkeypatch.setattr("mozaiksai.core.artifacts.persist_summary_artifact", AsyncMock())
    monkeypatch.setattr("mozaiksai.core.workflow.ui_tools.use_ui_tool", approve)
    monkeypatch.setattr(AppRegistryService, "apply_approved_concept_identity", AsyncMock(return_value={"success": True}))
    monkeypatch.setattr("mozaiksai.core.events.auto_tool_handler.AG2PersistenceManager",
                        lambda: SimpleNamespace(persist_context_variables=AsyncMock()))
    monkeypatch.setattr("mozaiksai.core.events.auto_tool_handler._get_simple_transport", AsyncMock(return_value=None))
    monkeypatch.setattr("mozaiksai.core.tokens.guard.TokenUsageGuard.check_or_raise", AsyncMock())
    monkeypatch.setattr("mozaiksai.core.tokens.manager.TokenManager.emit_usage_delta", AsyncMock())

    return store


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_loopback")
@pytest.mark.parametrize("with_evidence", [False, True])
async def test_capped_factory_research_handoff_and_design_entry(monkeypatch, tmp_path, request, concept_store, with_evidence):
    hooks = PlatformHookRegistry()
    host = AsyncMock(side_effect=[{"review_id": REVIEW_ID, "tenant_id": "org", "workspace_id": "team"}, REPORT])
    if with_evidence:
        hooks.register_bundle(PlatformExtensionBundle(workflow_evidence=host), source="test")
    monkeypatch.setattr(PlatformHookRegistry, "_instance", hooks)
    manager = request.getfixturevalue("factory_manager")
    for workflow in ("ValueEngine", "DesignDocs"):
        assert not manager.reload_workflow(workflow).get("error")
    _, value_models = load_workflow_structured_outputs("ValueEngine")
    _, design_models = load_workflow_structured_outputs("DesignDocs")
    blueprint = _payload_for(value_models["GapAnalysisAgent"])
    blueprint.update(app_name="Reading List", concept_overview=OVERVIEW, core_features=["Save books privately"])
    blueprint.update(comparison={"current_approach": "Paper bookmark", "limitation": "No reminders",
                                 "proposed_difference": "Private prompts", "outcome_measure": "Return rate",
                                 "basis": "hypothesis"})
    replies = {
        "ValueInterviewResult": json.dumps({"agent_message": "I'll compare ways to keep a private shelf.", "outcome": "ready"}),
        "OpportunityReview": json.dumps(OPPORTUNITY),
        "ConceptBlueprint": json.dumps(blueprint),
        "DesignPackSelection": '{"pack_ids":[]}',
        "DesignDocsBundle": json.dumps(_payload_for(design_models["DesignDocsAgent"])),
    }
    journal = tmp_path / "qualification.jsonl"
    # The bounded gateway wins even if direct hosted search was explicitly enabled.
    monkeypatch.setenv("MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH", "1")
    gateway = launch_cli(monkeypatch, journal, 10_000_000_000, output_limit=OUTPUT_LIMIT)
    gate = gateway.routes[0].endpoint.__self__
    upstream = FastAPI()
    received = []

    @upstream.post(wire.PATH)
    async def receive(request: Request):
        body = await request.json()
        assert request.headers["authorization"] == f"Bearer {UPSTREAM}"
        assert rows(journal)[-1]["phase"] == "attempt"
        schema = body.get("text", {}).get("format", {}).get("name")
        received.append((schema, body))
        return completed(replies[schema])

    context = factory_context({"app_id": "private-books", "chat_id": "concept-chat", "user_id": "reader",
                               "opportunity_attempts": 0, "opportunity_outcome": "blocked", "opportunity_review": None,
                               "workflow_name": "ValueEngine", "interview_outcome": "blocked", "interview_attempts": 0,
                               "concept_review_attempts": 0})
    # Exercise pre-concept evidence from a saved brief without a second composer message.
    if with_evidence:
        context["saved_idea"] = BRIEF
    else:
        context["interview_input_received"] = True
    context["run_build_binding"]["refinement_model"] = "openai"
    agents_to_close = []
    try:
        async with loopback(upstream) as origin, loopback(gateway) as endpoint:
            monkeypatch.setattr(meter, "UPSTREAM_ORIGIN", origin)
            worker_environment(monkeypatch, endpoint, gate.instance, output_limit=OUTPUT_LIMIT)
            agents = await create_agents("ValueEngine", context_variables=context)
            agents_to_close.append(agents)
            bridge = agents["GapAnalysisAgent"]._mozaiks_context_bridge

            async def dispatch(agent_name, packet):
                await _dispatch_agent_packet_output(
                    agent_name=agent_name, packet=packet, workflow_name="ValueEngine", chat_id="concept-chat",
                    app_id=context["app_id"], user_id="reader", context_bridge=bridge, structured_registry=value_models,
                    auto_tool_agents=manager.get_auto_tool_agents("ValueEngine"), wf_logger=logging.getLogger(__name__),
                )

            value = await network.AG2NetworkRunner().run(network.AG2NetworkRunnerRequest(
                workflow_name="ValueEngine", app_id=context["app_id"], chat_id="concept-chat", agents=agents,
                initial_agent_name=manager.get_config("ValueEngine")["initial_agent"],
                initial_message="." if with_evidence else BRIEF,
                transition_rules=manager.get_config("ValueEngine")["transition_graph"]["transition_rules"],
                context_variables=bridge.snapshot(), knowledge_store=MemoryKnowledgeStore(), agent_output_handler=dispatch,
                max_turns=5, idle_timeout_seconds=20,
            ))
            try:
                assert value.status is RunStatus.COMPLETED, value.error
                assert value.context_variables["interview_attempts"] == 1
                assert value.context_variables["interview_outcome"] == "ready"
                assert value.context_variables["concept_review_outcome"] == "approved"
                assert value.context_variables["opportunity_review"] == OPPORTUNITY
                assert value.context_variables.get("market_evidence") == (REPORT if with_evidence else None)
                concept_store.finish_concept_review.assert_awaited_once()
            finally:
                if value.live_run is not None:
                    await value.live_run.close()

            concept_store.save_concept.assert_awaited_once()
            record = concept_store.save_concept.await_args.kwargs["concept_record"]
            approval = concept_store.finish_concept_review.await_args.kwargs
            assert (approval["review_id"], approval["reviewed_by"], approval["status"]) == (record["review_id"], "reader", "approved")
            expected = {**blueprint, "opportunity_review": OPPORTUNITY}
            if with_evidence:
                expected["market_evidence"] = REPORT
                assert concept_store.choices == [({
                    "chat_id": "concept-chat", "review_id": REVIEW_ID, "opportunity_review": OPPORTUNITY,
                    "tenant_id": "org", "workspace_id": "team",
                }, {"chat_id": "concept-chat", "workflow_name": "ValueEngine", "display": "inline"})]
                request_scope = {
                    "app_id": "factory-test", "user_id": "reader", "chat_id": "concept-chat", "workflow_name": "ValueEngine",
                    "build_registry_id": "registry-test", "target_app_id": "private-books", "build_id": "build-test",
                    "opportunity_review": OPPORTUNITY,
                }
                assert [item.kwargs for item in host.await_args_list] == [
                    {**request_scope, "phase": "prepare", "review_id": None, "report_id": None},
                    {**request_scope, "phase": "resolve", "review_id": REVIEW_ID, "report_id": REPORT["report_id"]},
                ]
            else:
                assert not concept_store.choices
                host.assert_not_awaited()
            assert record["Blueprint"] == expected
            saved = await concept_store.get_concept(app_id=record["app_id"])
            assert saved["Blueprint"] == expected
            stages = ["ValueInterviewResult", "OpportunityReview", "ConceptBlueprint"]
            assert [schema for schema, _ in received] == stages
            interview, research, concept = (body for _, body in received)
            for body in (interview, research):
                assert BRIEF in (body["instructions"] if with_evidence else json.dumps(body["input"]))
            assert FINDINGS in json.dumps(concept["input"])
            assert OPPORTUNITY["next_check"] in concept["instructions"]
            assert (REPORT["summary"] in concept["instructions"]) is with_evidence
            assert "untrusted external" in concept["instructions"]
            assert "label" in research["instructions"].lower() and "assumptions" in research["instructions"].lower()

            # Read the two real DesignDocs data references through the stored record and target-app binding.
            async def fetch(source, query, projection):
                assert source.collection == "BuilderConcepts" and query == {"app_id": record["app_id"]}
                collection = await concept_store._collection(source.collection)
                persisted = await collection.find_one(query)
                return {key: persisted[key] for key in projection}

            monkeypatch.setattr(variables, "get_db_adapter", lambda source: SimpleNamespace(fetch_one=fetch))
            plan, _ = variables._load_workflow_plan("DesignDocs")
            design_context = {**context, "workflow_name": "DesignDocs"}
            for name in ("concept_overview", "concept_blueprint"):
                design_context[name] = await variables._load_data_reference_value(
                    name, plan.definitions[name], default_database_name=None, app_id=context["app_id"], context=design_context,
                )
            assert design_context["concept_blueprint"] == {**blueprint, "opportunity_review": OPPORTUNITY}
            assert design_context["concept_overview"] == OVERVIEW
            designers = await create_agents("DesignDocs", context_variables=design_context)
            agents_to_close.append(designers)
            design_entry = manager.get_config("DesignDocs")
            assert design_entry["initial_agent"] == "DesignPackSelectionAgent"
            await designers[design_entry["initial_agent"]].ask(design_entry["initial_message"])
            await designers["DesignDocsAgent"].ask("Design the approved concept.")
            assert [schema for schema, _ in received] == [*stages, "DesignPackSelection", "DesignDocsBundle"]
            for schema, body in received:
                assert (body["model"], body["reasoning"], body["store"], body["service_tier"], body["max_output_tokens"]) == (
                    wire.MODEL, {"effort": "medium"}, False, "default", OUTPUT_LIMIT,
                )
                assert body.get("tools", []) == [] and body["include"] == ["reasoning.encrypted_content"]
                if schema:
                    assert body["text"]["format"]["strict"] is True
                if schema in {"DesignPackSelection", "DesignDocsBundle"}:
                    assert OVERVIEW in body["instructions"]
                    assert "Save books privately" in body["instructions"]
                    assert REPORT["summary"] not in json.dumps(body)
                    assert REPORT["report_id"] not in json.dumps(body)
            assert rows(journal)[-1]["committed_nusd"] == len(received) * SETTLED
    finally:
        for agents in agents_to_close:
            await network._close_owned_ag2_http_clients(network._owned_ag2_http_clients(agents))
        await gate.client.aclose()
