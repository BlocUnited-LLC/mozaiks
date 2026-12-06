"""Real factory/tool/Network acceptance with only provider HTTP replaced."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from ag2 import Agent
from ag2.events import BaseEvent, ToolCallEvent, ToolErrorEvent, ToolResultEvent
from ag2.network import EV_PACKET, TransitionGraph
from ag2.observers import observer
from pydantic import BaseModel

from mozaiksai.core.adapters.ag2_network_runner import (
    AG2NetworkRunner,
    AG2NetworkRunnerRequest,
    AG2NetworkRunnerResult,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow.agents import factory
from mozaiksai.core.workflow.context.adapter import create_context_container
from mozaiksai.core.workflow.context.authority import (
    ContextAuthorityError,
    ContextAuthorityPolicy,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.execution.network_graph import compile_transition_rules_to_graph

_WORKFLOW = "IndependentToolRouting"
_KEY = "review_scope_confirmed"


def _after(source: str, target: str = "terminate") -> dict[str, Any]:
    return {"source_agent": source, "target_agent": target, "transition_type": "after_turn"}


def _rules(condition: str = "tool_called", *, pause: bool = False) -> list[dict[str, Any]]:
    rule: dict[str, Any] = {
        "source_agent": "AgentA",
        "target_agent": "AgentB",
        "transition_type": "condition",
        "condition_type": condition,
    }
    if condition == "tool_called":
        rule["tool_name"] = "complete_intake"
    else:
        rule.update(condition_key=_KEY, condition_value=True)
    return [
        rule,
        _after("AgentA"),
        _after("AgentB", "user" if pause else "terminate"),
        _after("AgentC"),
        _after("user"),
    ]


def _policy(rules: list[dict[str, Any]], *, allowed: bool = True) -> ContextAuthorityPolicy:
    return build_context_authority_policy(
        workflow_name=_WORKFLOW,
        definitions={
            _KEY: {
                "type": "boolean",
                "source": {"type": "state", "default": False},
                "authority_class": "closed_writer_routing_state",
                "writer_ids": ["deterministic_tool" if allowed else "transition_router"],
                "routing": True,
            },
        },
        transition_rules=rules,
    )


@dataclass
class _SDKScenario:
    tool_names: tuple[str, ...] = ("complete_intake",)
    source: str = "AgentA"
    final_text: str = "Intake finished."
    # The source agent's reply to its nth model request, when replies differ per request.
    source_replies: tuple[str, ...] = ()
    # Which of the source agent's model requests call ``tool_names``.
    tool_call_requests: tuple[int, ...] = (1,)
    mutate_context: bool = False
    requests: Counter[str] = field(default_factory=Counter)
    calls: list[str] = field(default_factory=list)
    events: dict[str, list[BaseEvent]] = field(default_factory=lambda: defaultdict(list))
    request_bodies: list[dict[str, Any]] = field(default_factory=list)

    def respond(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "provider.invalid"
        payload = json.loads(request.content)
        self.request_bodies.append(payload)
        agent = payload["model"]
        self.requests[agent] += 1
        call_tools = agent == self.source and self.requests[agent] in self.tool_call_requests and self.tool_names
        message: dict[str, Any] = {"role": "assistant", "content": self.final_text}
        if agent == self.source and self.source_replies:
            message["content"] = self.source_replies[min(self.requests[agent], len(self.source_replies)) - 1]
        if call_tools:
            available = {item["function"]["name"] for item in payload["tools"]}
            assert set(self.tool_names) <= available
            message.update(
                content=None,
                tool_calls=[
                    {
                        "id": f"call-{index}",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": "{}",
                        },
                    }
                    for index, name in enumerate(self.tool_names)
                ],
            )
        elif agent != self.source:
            message["content"] = f"{agent} executed."
        return httpx.Response(
            200,
            json={
                "id": f"completion-{agent}-{self.requests[agent]}",
                "object": "chat.completion",
                "created": 1,
                "model": agent,
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if call_tools else "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )


class _WorkflowManager:
    def get_config(self, workflow_name: str) -> dict[str, Any]:
        assert workflow_name == _WORKFLOW
        return {
            "agents": [
                {
                    "name": name,
                    "system_message": f"Act as {name}.",
                    "structured_outputs_required": False,
                }
                for name in ("AgentA", "AgentB", "AgentC")
            ]
        }

    def get_auto_tool_agents(self, workflow_name: str) -> set[str]:
        return set()

    def resolve_workflow_path(self, workflow_name: str) -> None:
        return None


async def _agents(
    monkeypatch: pytest.MonkeyPatch,
    scenario: _SDKScenario,
    client: httpx.AsyncClient,
    policy: ContextAuthorityPolicy,
    structured_outputs: Mapping[str, type[BaseModel]] | None = None,
) -> dict[str, Agent]:
    from mozaiksai.core import observability
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import tools
    from mozaiksai.core.workflow.outputs import structured

    async def complete_intake(context_variables: Any) -> str:
        """Record the completed intake through the injected workflow context."""
        scenario.calls.append("complete_intake")
        if scenario.mutate_context:
            context_variables[_KEY] = True
        return "intake recorded"

    async def other_tool(context_variables: Any) -> str:
        """Perform a different deterministic operation."""
        scenario.calls.append("other_tool")
        return "other operation recorded"

    async def config(
        *args: Any, agent_name: str = "AgentA", **kwargs: Any
    ) -> tuple[None, dict[str, Any]]:
        return None, {
            "config_list": [
                {
                    "model": agent_name,
                    "api_type": "openai",
                    "api_key": "test-only",
                    "base_url": "https://provider.invalid/v1",
                }
            ],
            "streaming": False,
            "max_completion_tokens": 128,
            "max_retries": 0,
        }

    original_converter = factory.llm_config_to_ag2_config

    def convert(value: dict[str, Any]) -> Any:
        return original_converter(value).copy(http_client=client)

    def observers(*, agent_name: str, **kwargs: Any) -> list[Any]:
        async def record(event: BaseEvent) -> None:
            scenario.events[agent_name].append(event)

        return [observer(ToolCallEvent | ToolResultEvent, record)]

    monkeypatch.setattr(factory, "workflow_manager", _WorkflowManager())
    monkeypatch.setattr(
        factory, "get_structured_outputs_for_workflow", lambda _workflow: dict(structured_outputs or {}),
    )
    monkeypatch.setattr(factory, "llm_config_to_ag2_config", convert)
    monkeypatch.setattr(llm_config, "get_llm_config", config)
    monkeypatch.setattr(structured, "get_llm_for_workflow", config)
    monkeypatch.setattr(
        tools,
        "load_agent_tool_functions",
        lambda _workflow: {name: [complete_intake, other_tool] for name in ("AgentA", "AgentC")},
    )
    monkeypatch.setattr(observability, "build_ag2_token_watchdog_observers", observers)
    context = create_context_container(
        initial={_KEY: False},
        chat_id="tool-routing-chat",
        app_id="tool-routing-app",
        authority_policy=policy,
    )
    agents = await factory.create_agents(_WORKFLOW, context_variables=context)
    assert set(agents) == {"AgentA", "AgentB", "AgentC"}
    assert all(type(agent) is Agent for agent in agents.values())
    return agents


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    scenario: _SDKScenario,
    rules: list[dict[str, Any]],
    *,
    allowed: bool = True,
    structured_outputs: Mapping[str, type[BaseModel]] | None = None,
) -> AG2NetworkRunnerResult:
    policy = _policy(rules, allowed=allowed)
    graph = compile_transition_rules_to_graph(
        rules,
        initial_agent_name=scenario.source,
        context_authority_policy=policy,
        agent_id_by_name={name: name for name in ("AgentA", "AgentB", "AgentC")},
    )
    assert TransitionGraph.loads(json.dumps(graph.to_dict())).to_dict() == graph.to_dict()
    async with httpx.AsyncClient(transport=httpx.MockTransport(scenario.respond)) as client:
        agents = await _agents(monkeypatch, scenario, client, policy, structured_outputs)
        result = await AG2NetworkRunner().run(
            AG2NetworkRunnerRequest(
                workflow_name=_WORKFLOW,
                chat_id="tool-routing-chat",
                app_id="tool-routing-app",
                agents=agents,
                transition_rules=rules,
                initial_agent_name=scenario.source,
                initial_message="Complete the current deterministic operation.",
                context_variables={_KEY: False},
                context_authority_policy=policy,
                idle_timeout_seconds=3.0,
                structured_registry=dict(structured_outputs or {}),
            )
        )
    return result


def _packets(result: AG2NetworkRunnerResult, agent: str) -> list[dict[str, Any]]:
    return [
        entry["event_data"]
        for entry in result.wal
        if entry["event_type"] == EV_PACKET
        and result.agent_name_by_id.get(entry["sender_id"]) == agent
    ]


def _assert_real_tool_events(scenario: _SDKScenario, names: tuple[str, ...]) -> None:
    events = scenario.events[scenario.source]
    calls = [event for event in events if isinstance(event, ToolCallEvent)]
    results = [event for event in events if isinstance(event, ToolResultEvent)]
    assert Counter(event.name for event in calls) == Counter(names)
    assert {event.parent_id for event in results} == {event.id for event in calls}
    assert Counter(scenario.calls) == Counter(names)
    for payload in scenario.request_bodies:
        for tool in payload.get("tools", []):
            assert "context_variables" not in tool["function"]["parameters"].get("properties", {})


@pytest.mark.asyncio
async def test_workflow_agents_receive_only_declared_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = _SDKScenario()
    result = await _run(monkeypatch, scenario, _rules())
    assert result.status is RunStatus.COMPLETED, result.error
    assert scenario.requests == {"AgentA": 2, "AgentB": 1}
    for payload in scenario.request_bodies:
        names = {tool["function"]["name"] for tool in payload.get("tools", [])}
        expected = {"complete_intake", "other_tool"} if payload["model"] == "AgentA" else set()
        assert names == expected
        assert payload["max_completion_tokens"] == 128


@pytest.mark.asyncio
async def test_factory_tool_authority_reaches_network_context_equals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = _SDKScenario(mutate_context=True)
    result = await _run(monkeypatch, scenario, _rules("context_equals"))
    assert result.status is RunStatus.COMPLETED, result.error
    _assert_real_tool_events(scenario, ("complete_intake",))
    assert not [event for event in scenario.events["AgentA"] if isinstance(event, ToolErrorEvent)]
    assert result.context_variables[_KEY] is True
    assert scenario.requests == {"AgentA": 2, "AgentB": 1}
    assert _packets(result, "AgentA")[0]["context_updates"]["set"] == {_KEY: True}
    assert len(_packets(result, "AgentB")) == 1


@pytest.mark.asyncio
async def test_declared_self_transition_runs_again_and_then_terminates(monkeypatch):
    scenario = _SDKScenario()
    rules = _rules()
    rules[0]["target_agent"] = "AgentA"
    result = await _run(monkeypatch, scenario, rules)
    assert result.status is RunStatus.COMPLETED, result.error
    assert scenario.requests == {"AgentA": 3}
    assert len(_packets(result, "AgentA")) == 2
    assert not _packets(result, "AgentB")


@pytest.mark.asyncio
async def test_factory_tool_forbidden_write_never_reaches_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = _SDKScenario(mutate_context=True)
    result = await _run(monkeypatch, scenario, _rules("context_equals"), allowed=False)
    _assert_real_tool_events(scenario, ("complete_intake",))
    errors = [event for event in scenario.events["AgentA"] if isinstance(event, ToolErrorEvent)]
    assert len(errors) == 1
    assert isinstance(errors[0].error, ContextAuthorityError)
    assert "context_authority.rejected" in str(errors[0].error)
    assert result.context_variables[_KEY] is False
    assert scenario.calls == ["complete_intake"]
    assert scenario.requests["AgentB"] == 0
    assert all(
        _KEY not in packet["context_updates"]["set"] for packet in _packets(result, "AgentA")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("final_text", ["Intake finished.", ""])
async def test_real_tool_called_handoff_survives_graph_reload(
    monkeypatch: pytest.MonkeyPatch,
    final_text: str,
) -> None:
    scenario = _SDKScenario(final_text=final_text)
    result = await _run(monkeypatch, scenario, _rules())
    assert result.status is RunStatus.COMPLETED, result.error
    _assert_real_tool_events(scenario, ("complete_intake",))
    assert scenario.requests == {"AgentA": 2, "AgentB": 1}
    packet = _packets(result, "AgentA")[0]
    assert packet["routing"]["kind"] == "handoff"
    assert packet["routing"]["tool"] == "complete_intake"
    assert packet["body"] == final_text
    assert len(_packets(result, "AgentB")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,names", [("AgentC", ("complete_intake",)), ("AgentA", ("other_tool",)), ("AgentA", ())]
)
async def test_tool_called_does_not_route_wrong_source_tool_or_text(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    names: tuple[str, ...],
) -> None:
    scenario = _SDKScenario(
        source=source, tool_names=names, final_text="complete_intake was called"
    )
    result = await _run(monkeypatch, scenario, _rules())
    assert result.status is RunStatus.COMPLETED, result.error
    _assert_real_tool_events(scenario, names)
    assert scenario.requests["AgentB"] == 0
    assert _packets(result, "AgentB") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names,target",
    [
        (("complete_intake", "other_tool"), "AgentB"),
        (("other_tool", "complete_intake"), "AgentC"),
    ],
)
async def test_multiple_real_tool_calls_preserve_native_first_emitted_precedence(
    monkeypatch: pytest.MonkeyPatch,
    names: tuple[str, ...],
    target: str,
) -> None:
    rules = _rules()
    rules.insert(
        0,
        {
            "source_agent": "AgentA",
            "target_agent": "AgentC",
            "transition_type": "condition",
            "condition_type": "tool_called",
            "tool_name": "other_tool",
        },
    )
    scenario = _SDKScenario(tool_names=names)
    result = await _run(monkeypatch, scenario, rules)
    assert result.status is RunStatus.COMPLETED, result.error
    _assert_real_tool_events(scenario, names)
    assert scenario.requests == {"AgentA": 2, target: 1}
    assert _packets(result, "AgentA")[0]["routing"]["tool"] == names[0]
    assert len(_packets(result, target)) == 1


@pytest.mark.asyncio
async def test_tool_handoff_pauses_and_resumes_without_duplicate_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = _SDKScenario()
    paused = await _run(monkeypatch, scenario, _rules(pause=True))
    assert paused.status is RunStatus.PAUSED, paused.error
    assert paused.live_run is not None
    try:
        assert scenario.requests == {"AgentA": 2, "AgentB": 1}
        assert len(_packets(paused, "AgentA")) == len(_packets(paused, "AgentB")) == 1
        continued = await paused.live_run.continue_with_user_message("Continue after review.")
        assert continued.status is RunStatus.COMPLETED, continued.error
        assert scenario.requests == {"AgentA": 2, "AgentB": 1}
        assert scenario.calls == ["complete_intake"]
        assert not _packets(continued, "AgentA")
        assert not _packets(continued, "AgentB")
    finally:
        await paused.live_run.close()


class _IntakeSummary(BaseModel):
    intake_complete: bool


@pytest.mark.asyncio
async def test_channel_turn_sends_the_agents_construction_time_response_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AG2-WP-007: the schema the factory gives the agent reaches the model on channel turns.

    AG2's default notify handler asks without a ``response_schema``, so the turn
    uses the one the agent was constructed with.
    """
    scenario = _SDKScenario(tool_names=(), final_text='{"intake_complete": true}')
    result = await _run(monkeypatch, scenario, _rules(), structured_outputs={"AgentA": _IntakeSummary})

    assert result.status is RunStatus.COMPLETED, result.error
    [request] = scenario.request_bodies
    assert request["response_format"]["type"] == "json_schema"
    assert request["response_format"]["json_schema"]["name"] == "_IntakeSummary"
    assert request["response_format"]["json_schema"]["strict"] is True
    assert request["response_format"]["json_schema"]["schema"]["required"] == ["intake_complete"]
    assert result.structured_outputs == [
        {"agent": "AgentA", "model_name": "_IntakeSummary", "structured_data": {"intake_complete": True}},
    ]


@pytest.mark.asyncio
async def test_channel_turn_reply_off_schema_is_corrected_by_the_agents_tool_less_twin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AG2-WP-007: one malformed reply no longer ends the run (mozaiks#1198 runs 30 and 37).

    The correction goes to the agent's twin: same system prompt and response schema,
    no tools. It is shown the rejected reply and the validation error, and AG2 packs
    only the corrected reply.
    """
    scenario = _SDKScenario(tool_names=(), source_replies=("Intake finished.", '{"intake_complete": true}'))
    result = await _run(monkeypatch, scenario, _rules(), structured_outputs={"AgentA": _IntakeSummary})

    assert result.status is RunStatus.COMPLETED, result.error
    assert scenario.requests == {"AgentA": 2}
    assert [packet["body"] for packet in _packets(result, "AgentA")] == ['{"intake_complete": true}']
    assert result.structured_outputs == [
        {"agent": "AgentA", "model_name": "_IntakeSummary", "structured_data": {"intake_complete": True}},
    ]
    turn, correction = scenario.request_bodies
    assert turn["tools"]  # the turn offers AgentA's tools
    assert not correction.get("tools")  # the correction is offered none
    assert correction["messages"][0] == turn["messages"][0]  # the same system prompt
    ask = correction["messages"][-1]
    assert ask["role"] == "user"
    assert "could not be validated as _IntakeSummary" in ask["content"]
    assert "== Your Response ==\nIntake finished." in ask["content"]
    assert "structured output was not a JSON object" in ask["content"]
    assert correction["response_format"]["json_schema"]["name"] == "_IntakeSummary"


@pytest.mark.asyncio
async def test_a_correction_keeps_the_turns_tool_effects_and_routing_and_adds_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A correction only rewrites the reply (#1204 review).

    AgentA's turn runs ``complete_intake`` once, whose ToolCalled edge hands off to
    AgentB, and then replies off schema. The twin corrects the reply without being
    offered any tool: the tool ran exactly once, and the turn's own handoff stands.
    """
    scenario = _SDKScenario(
        tool_names=("complete_intake",),
        source_replies=("", "Intake finished.", '{"intake_complete": true}'),
    )
    result = await _run(monkeypatch, scenario, _rules(), structured_outputs={"AgentA": _IntakeSummary})

    assert result.status is RunStatus.COMPLETED, result.error
    assert scenario.calls == ["complete_intake"]
    assert scenario.requests == {"AgentA": 3, "AgentB": 1}
    [packet] = _packets(result, "AgentA")
    assert packet["body"] == '{"intake_complete": true}'
    assert packet["routing"]["kind"] == "handoff"
    correction = scenario.request_bodies[2]
    assert correction["model"] == "AgentA" and not correction.get("tools")
    assert all(message["role"] in {"system", "user"} for message in correction["messages"])


@pytest.mark.asyncio
async def test_a_registry_key_matched_by_normalized_name_is_corrected_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """The correction resolves the agent's model with the packet check's own lookup rule."""
    scenario = _SDKScenario(tool_names=(), source_replies=("Intake finished.", '{"intake_complete": true}'))
    result = await _run(monkeypatch, scenario, _rules(), structured_outputs={"agent_a": _IntakeSummary})

    assert result.status is RunStatus.COMPLETED, result.error
    assert scenario.requests == {"AgentA": 2}
    assert result.structured_outputs == [
        {"agent": "AgentA", "model_name": "_IntakeSummary", "structured_data": {"intake_complete": True}},
    ]


@pytest.mark.asyncio
async def test_channel_turn_reply_still_off_schema_after_bounded_corrections_fails_the_run_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AG2-WP-007 trigger: Mozaiks corrects channel turns because AG2 packs the raw reply body.

    AgentA is asked once and corrected twice, then the packet check fails the run
    closed. If AG2 starts correcting channel turns itself, the request count here
    changes; that is the signal to revisit the watchpoint and drop the Mozaiks hook.
    """
    scenario = _SDKScenario(tool_names=(), final_text="Intake finished.")
    result = await _run(monkeypatch, scenario, _rules(), structured_outputs={"AgentA": _IntakeSummary})

    assert scenario.requests == {"AgentA": 3}
    assert [packet["body"] for packet in _packets(result, "AgentA")] == ["Intake finished."]
    assert result.status is RunStatus.FAILED
    assert result.error == "structured output validation failed for AgentA: structured output was not a JSON object"
    assert result.structured_outputs == []
