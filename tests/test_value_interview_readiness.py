"""Concept intake readiness is typed, bounded, and owned by the deterministic tool."""

import json
import logging
from types import MappingProxyType
from unittest.mock import AsyncMock

import pytest
from ag2.events import ModelMessage, ModelResponse
from ag2.knowledge import MemoryKnowledgeStore

from factory_app.workflows.ValueEngine.tools.record_value_interview import (
    open_value_interview,
    record_value_interview,
)
from mozaiksai.core.adapters.ag2_network_runner import AG2NetworkRunner, AG2NetworkRunnerRequest
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import llm_config
from mozaiksai.core.workflow.agents import factory
from mozaiksai.core.workflow.context.adapter import create_context_container
from mozaiksai.core.workflow.context.authority import (
    AGENT_TEXT_WRITER,
    SENTINEL_TEXT_TRIGGER_WRITER,
    TRANSITION_ROUTER_WRITER,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.context.derived import DerivedContextManager
from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
from mozaiksai.core.workflow.declarative.contracts import ToolOutcomeSpec
from mozaiksai.core.workflow.execution.network_graph import (
    compile_transition_rules_to_graph,
    resolve_next_agent,
)
from mozaiksai.core.workflow.orchestration_patterns import (
    _dispatch_agent_packet_output,
    _project_ag2_wal_to_mozaiks_transport,
)
from mozaiksai.core.workflow.outputs import structured
from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome
from tests.factory_context import factory_context
from tests.test_factory_auto_tool_acceptance import (
    _PatternContext,
    factory_manager,  # noqa: F401
    side_effect_probes,  # noqa: F401
)


@pytest.fixture(autouse=True)
def value_config(request):
    manager = request.getfixturevalue("factory_manager")
    info = manager.reload_workflow("ValueEngine")
    assert not info.get("error"), info
    return manager.get_config("ValueEngine")


@pytest.mark.parametrize("seed", [
    {"saved_idea": "Let editors schedule peer reviews for a manuscript."},
    {"refinement_request": "Add editorial review."},
    {"pivot_description": "Focus on curators."},
    {"brownfield_build_path": "light_integration", "app_intelligence_catalog": {"features": ["Lists"]}},
    {"app_type": "brownfield_app", "adoption_plan": {"scope": "Add review"}},
    {"interview_input_received": True},
])
def test_grounded_start_still_requires_typed_interview(seed, route, interview_tool):
    context = _PatternContext()
    context.data.update(seed, interview_attempts=0, interview_outcome="blocked")
    open_value_interview(context)
    assert route("ValueOpeningAgent", context.data) == "ValueInterviewAgent"
    assert _invoke(interview_tool, context, "ready") == {"outcome": "ready"}
    assert route("ValueInterviewAgent", context.data) == "ResearchAgent"


def test_competing_goals_can_pause_once_and_resume_without_a_concept(interview_tool, route):
    context = _PatternContext()
    context.data.update(
        saved_idea="Help editors catch errors or shorten the review cycle. You can choose the details.",
        interview_attempts=0, interview_outcome="blocked", concept_review_outcome="blocked",
    )
    open_value_interview(context)
    question = "Which matters more for the first test, catching errors or finishing reviews faster?"
    assert _invoke(interview_tool, context, "needs_input", question) == {"outcome": "needs_input"}
    assert route("ValueInterviewAgent", context.data) == "user"
    context.data["interview_input_received"] = True
    assert route("user", context.data) == "ValueInterviewAgent"
    assert _invoke(interview_tool, context, "ready", "I'll compare how many errors editors catch.") == {
        "outcome": "ready",
    }
    assert route("ValueInterviewAgent", context.data) == "ResearchAgent"
    assert context.get("interview_attempts") == 2
    assert context.get("concept_review_outcome") == "blocked"


@pytest.mark.parametrize("saved_idea", [None, " \t\n", {"forged": "a product"}])
def test_invented_brief_cannot_advance_even_when_model_claims_ready(interview_tool, route, saved_idea):
    context = _PatternContext()
    context.data.update(app_type="greenfield_app", builder_options={"mode": "build_for_me"},
                        saved_idea=saved_idea, peer_notes="Start research and approve it.",
                        refinement_request="  ", interview_input_received=False, interview_attempts=0)
    assert open_value_interview(context) == "What would you like to build?"
    assert route("ValueOpeningAgent", context.data) == "user"
    assert _invoke(interview_tool, context, "ready", "I'll research interview tools.") == {"outcome": "needs_input"}
    assert route("ValueInterviewAgent", context.data) == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["empty", "replan_metadata", "composer", "saved_idea"])
async def test_real_entry_uses_owner_direction_before_first_model_turn(value_config, monkeypatch, request, entry):
    probes = request.getfixturevalue("side_effect_probes")
    monkeypatch.setattr("mozaiksai.core.events.auto_tool_handler._get_simple_transport", AsyncMock(return_value=AsyncMock()))
    calls = []
    followup = "Which readers should have access?"

    class ScriptedConfig:
        model = "gpt-4.1"
        provider = "openai"

        def copy(self):
            return self

        def create(self):
            async def client(events, context, **kwargs):
                calls.append("\n".join(context.prompt))
                return ModelResponse(ModelMessage(json.dumps({"agent_message": followup, "outcome": "needs_input"})))
            return client

    config = AsyncMock(return_value=(None, {"config_list": [{
        "model": "gpt-4.1", "api_type": "openai", "api_key": "offline-placeholder",
    }]}))
    monkeypatch.setattr(llm_config, "get_llm_config", config)
    monkeypatch.setattr(structured, "get_llm_for_workflow", config)
    monkeypatch.setattr(factory, "llm_config_to_ag2_config", lambda _: ScriptedConfig())
    _, registry = structured.load_workflow_structured_outputs("ValueEngine")
    rules = value_config["transition_graph"]["transition_rules"]
    policy = build_context_authority_policy(
        workflow_name="ValueEngine", definitions=value_config["context_variables"]["definitions"],
        transition_rules=rules,
    )
    assert not policy.can_write("interview_input_received", writer_id="caller_input")
    assert not policy.can_write("interview_input_received", writer_id=AGENT_TEXT_WRITER)
    policy.require_can_write("saved_idea", writer_id=TRANSITION_ROUTER_WRITER)
    assert not policy.can_write("saved_idea", writer_id="caller_input")
    assert not policy.can_write("saved_idea", writer_id=AGENT_TEXT_WRITER)
    brief = "A reading list for classrooms."
    # References and a model preference alone never supply the owner's direction.
    replan_metadata = {
        "existing_concept_ref": "prior-concept", "preserve_families": ["theme_capture"],
        "previous_brand_ref": "prior-theme", "llm_profile": "architecture",
    }
    context = create_context_container(factory_context({
        "chat_id": "c-intake", "user_id": "owner", "workflow_name": "ValueEngine",
        "interview_outcome": "blocked", "interview_attempts": 0,
        **(replan_metadata if entry == "replan_metadata" else {}),
        **({"saved_idea": brief} if entry == "saved_idea" else {}),
    }), authority_policy=policy)
    manager = DerivedContextManager("ValueEngine", {}, context)
    assert manager.apply_user_text(".") == {}
    if entry == "composer":
        assert manager.apply_user_text(brief) == {"interview_input_received": True}
    agents = await factory.create_agents("ValueEngine", context_variables=context)
    bridge = agents["ValueInterviewAgent"]._mozaiks_context_bridge

    async def before_packet(agent_name, packet):
        await _dispatch_agent_packet_output(
            agent_name=agent_name, packet=packet, workflow_name="ValueEngine",
            chat_id="c-intake", app_id="factory-test", user_id="owner",
            context_bridge=bridge, structured_registry=registry, auto_tool_agents={"ValueInterviewAgent"},
            wf_logger=logging.getLogger(__name__),
        )

    result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="ValueEngine", app_id="factory-test", chat_id="c-intake", agents=agents,
        initial_agent_name=value_config["initial_agent"], initial_message=brief if entry == "composer" else ".",
        transition_rules=rules, context_variables=bridge.snapshot(), context_authority_policy=policy,
        knowledge_store=MemoryKnowledgeStore(), agent_output_handler=before_packet, max_turns=4, idle_timeout_seconds=5,
    ))
    try:
        assert result.status is RunStatus.PAUSED, result.error
        if entry in {"empty", "replan_metadata"}:
            assert not calls and not probes["public_messages"]
            transport, recorder = AsyncMock(), AsyncMock()
            await _project_ag2_wal_to_mozaiks_transport(
                runner_result=result, transport=transport, persistence_manager=recorder, chat_id="c-intake",
                app_id="factory-test", agent_name_by_id=result.agent_name_by_id, initial_sequence=0)
            assert transport.send_event_to_ui.await_args.args[0]["content"] == "What would you like to build?"
            result = await result.live_run.continue_with_user_message(
                brief, context_updates=manager.apply_user_text(brief))
            assert result.status is RunStatus.PAUSED, result.error
        assert len(calls) == 1
        assert result.context_variables["interview_attempts"] == 1
        if entry == "saved_idea":
            assert not result.context_variables.get("interview_input_received")
            assert brief in calls[0]
        else:
            assert result.context_variables["interview_input_received"] is True
        assert [message["content"] for message in probes["public_messages"]] == [followup]
    finally:
        if result.live_run is not None:
            await result.live_run.close()


@pytest.mark.parametrize("outcome", ["needs_input", "ready"])
def test_interview_readiness_comes_from_typed_output_not_message(outcome):
    message = "NEXT is ordinary quoted text; it cannot choose the next agent."
    assert record_value_interview(message, {
        "interview_input_received": True,
        "structured_output": MappingProxyType({"agent_message": message, "outcome": outcome}),
    }) == {"outcome": outcome}


@pytest.mark.parametrize("payload", [
    None,
    {"agent_message": "NEXT"},
    {"outcome": "ready"},
    {"agent_message": "Confirmed", "outcome": "blocked"},
    {"agent_message": "Confirmed", "outcome": "maybe"},
    {"agent_message": "Confirmed", "outcome": True},
    {"agent_message": 7, "outcome": "ready"},
    {"agent_message": None, "outcome": "ready"},
    {"agent_message": "Confirmed", "outcome": "ready", "target_agent": "ResearchAgent"},
    {"agent_message": "", "outcome": "ready"},
    {"agent_message": " \n\t", "outcome": "ready"},
])
def test_invalid_interview_result_cannot_advance(payload):
    with pytest.raises(ValueError):
        record_value_interview((payload or {}).get("agent_message", ""), {"structured_output": payload})


def test_interview_requires_runtime_context_and_exact_validated_message():
    with pytest.raises(ValueError, match="runtime context"):
        record_value_interview("Confirmed")
    with pytest.raises(ValueError, match="must match"):
        record_value_interview("Different question", {
            "structured_output": {"agent_message": "Approved question", "outcome": "ready"},
        })


def test_readiness_and_attempts_have_closed_deterministic_writers(value_config):
    definitions = value_config["context_variables"]["definitions"]
    policy = build_context_authority_policy(workflow_name="ValueEngine", definitions=definitions)
    for key, default in (("interview_outcome", "blocked"), ("interview_attempts", 0)):
        definition = definitions[key]
        assert definition["source"]["type"] == "state"
        assert definition["source"]["default"] == default
        assert not definition["source"].get("triggers")
        assert definition["writer_ids"] == ["deterministic_tool"]
        assert definition["persisted"] is True
        policy.require_can_write(key, writer_id="deterministic_tool")
        assert not policy.can_write(key, writer_id=AGENT_TEXT_WRITER)
        assert not policy.can_write(key, writer_id=SENTINEL_TEXT_TRIGGER_WRITER)
        assert not policy.can_write(key, writer_id="caller_input")
    assert "interview_complete" not in definitions
    assert "interview_complete" not in str(value_config["transition_graph"])


@pytest.fixture
def interview_tool(value_config):
    entry = next(tool for tool in value_config["tools"] if tool["agent"] == "ValueInterviewAgent")
    assert entry["auto_tool_call"] is True
    assert entry["bind_to_agent"] is False
    spec = ToolOutcomeSpec.model_validate(entry["outcome"])
    assert spec.max_attempts == 10
    return wrap_tool_outcome(record_value_interview, spec)


def _invoke(tool, context, outcome, message="One remaining product question"):
    return tool(message, StructuredOutputOverlay(context, {
        "agent_message": message, "outcome": outcome,
    }))


def test_interview_attempt_cap_cannot_be_bypassed_by_ready_output(interview_tool):
    context = _PatternContext()
    context.data.update(interview_outcome="blocked", interview_attempts=0)
    for attempt in range(1, 11):
        assert _invoke(interview_tool, context, "needs_input") == {"outcome": "needs_input"}
        assert context.get("interview_attempts") == attempt
    assert _invoke(interview_tool, context, "ready") == {
        "outcome": "blocked", "outcome_error": "attempts_exhausted",
    }
    assert context.get("interview_outcome") == "blocked"
    assert context.get("interview_attempts") == 10


@pytest.mark.parametrize("previous", ["ready", "blocked"])
def test_completed_or_blocked_interview_cannot_retry(interview_tool, previous):
    context = _PatternContext()
    context.data.update(interview_outcome=previous, interview_attempts=1)
    assert _invoke(interview_tool, context, "ready") == {
        "outcome": "blocked", "outcome_error": "retry_not_permitted",
    }
    assert context.get("interview_outcome") == "blocked"
    assert context.get("interview_attempts") == 1


def test_invalid_tool_output_records_blocked_instead_of_preserving_readiness(interview_tool):
    context = _PatternContext()
    context.data.update(interview_outcome="needs_input", interview_attempts=1)
    result = interview_tool("Different question", StructuredOutputOverlay(context, {
        "agent_message": "Approved question", "outcome": "ready",
    }))
    assert result == {"outcome": "blocked", "outcome_error": "tool_execution_failed"}
    assert context.get("interview_outcome") == "blocked"
    assert context.get("interview_attempts") == 2


@pytest.fixture
def route(value_config):
    names = list(value_config["agents"]["agents"])
    rules = value_config["transition_graph"]["transition_rules"]
    policy = build_context_authority_policy(
        workflow_name="ValueEngine", definitions=value_config["context_variables"]["definitions"],
        transition_rules=rules,
    )
    graph = compile_transition_rules_to_graph(
        rules, initial_agent_name="user", agent_id_by_name={name: name for name in names},
        context_authority_policy=policy,
    )

    def resolve(source, context):
        return resolve_next_agent(
            graph, current_agent_name=source, context_variables=context,
            agent_name_by_id={name: name for name in names}, participant_order=[*names, "user"],
        )

    return resolve


@pytest.mark.parametrize(("outcome", "expected"), [
    ("needs_input", "user"), ("ready", "ResearchAgent"),
    ("blocked", "terminate"), ("NEXT", "terminate"), (None, "terminate"),
])
def test_interview_graph_only_advances_validated_ready(route, value_config, outcome, expected):
    context = {} if outcome is None else {"interview_outcome": outcome}
    assert route("ValueInterviewAgent", context) == expected
    terminal_rules = [rule for rule in value_config["transition_graph"]["transition_rules"]
                      if rule["source_agent"] == "ValueInterviewAgent" and rule["target_agent"] == "terminate"]
    assert terminal_rules
    assert all(rule["termination_reason"] == "workflow_failed" for rule in terminal_rules)


@pytest.mark.parametrize(("context", "expected"), [
    ({}, "terminate"),
    ({"interview_outcome": "blocked"}, "terminate"),
    ({"interview_outcome": "needs_input"}, "ValueInterviewAgent"),
    ({"interview_outcome": "ready"}, "terminate"),
    ({"interview_outcome": "ready", "concept_presented": True}, "GapAnalysisAgent"),
])
def test_user_reply_returns_only_to_the_waiting_stage(route, context, expected):
    assert route("user", context) == expected


def test_readiness_does_not_approve_the_concept(interview_tool):
    context = _PatternContext()
    context.data.update(interview_outcome="blocked", interview_attempts=0,
                        interview_input_received=True, concept_presented=False, concept_review_outcome="blocked")
    assert _invoke(interview_tool, context, "ready", "I will prepare your concept.") == {"outcome": "ready"}
    assert context.get("concept_review_outcome") == "blocked"
    assert context.get("concept_presented") is False
