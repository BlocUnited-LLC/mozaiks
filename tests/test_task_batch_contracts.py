from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from ag2 import Agent
from ag2.annotations import CONTEXT_OPTION_NAME, Inject
from ag2.context import ConversationContext
from ag2.network.policies import CHANNEL_STATE_DEP
from ag2.stream import MemoryStream
from ag2.testing import TestConfig
from pydantic import BaseModel, ConfigDict

from mozaiksai.core.adapters.ag2_task_batch_runner import (
    AG2TaskBatchRunner,
    AG2TaskBatchRunnerRequest,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.authority import (
    CONTEXT_AUTHORITY_WRITER_DEP,
    ContextAuthorityClass,
    ScopedContextWriter,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.execution.middleware import TaskPromptProjection
from mozaiksai.core.workflow.task_batches import (
    execute_task_batches_for_trigger,
    load_task_batches_config,
    parse_task_batches_config,
    resolve_path_value,
)


def _ag2_task_context(kwargs: dict) -> dict:
    state = kwargs["dependencies"][CHANNEL_STATE_DEP]
    return dict(state.context_vars)


def _ag2_dependency_context(kwargs: dict) -> ConversationContext:
    return ConversationContext(
        stream=MemoryStream(),
        variables=dict(kwargs.get("variables") or {}),
        dependencies=dict(kwargs.get("dependencies") or {}),
    )


def _valid_payload() -> dict:
    return {
        "version": 1,
        "batches": [
            {
                "id": "document_reviews",
                "trigger_agent": "TriageAgent",
                "source": {
                    "kind": "context_variable",
                    "path": "review_plan.tasks",
                    "task_model": "DocumentReviewTask",
                },
                "worker": {
                    "mode": "ag2_agent",
                    "agent_field": "initial_agent",
                    "prompt_field": "initial_message",
                },
                "execution": {
                    "concurrency": 4,
                    "failure_policy": "fail_batch",
                },
                "result": {
                    "context_key": "document_review_results",
                    "status_key": "document_review_status",
                },
            }
        ],
    }


class _Reply:
    def __init__(self, body: str) -> None:
        self.body = body


class _RunnerAgent(Agent):
    def __init__(
        self,
        body: str,
        *,
        fail: bool = False,
        cancel: bool = False,
        delay_seconds: float = 0.0,
    ) -> None:
        super().__init__("WorkerAgent", prompt="deterministic test worker")
        self.body = body
        self.fail = fail
        self.cancel = cancel
        self.delay_seconds = delay_seconds
        self.ask_calls: list[dict] = []

    async def ask(self, message, **kwargs):  # type: ignore[override]
        self.ask_calls.append({"message": message, "kwargs": kwargs})
        if self.delay_seconds:
            import asyncio

            await asyncio.sleep(self.delay_seconds)
        if self.cancel:
            import asyncio

            raise asyncio.CancelledError()
        if self.fail:
            raise RuntimeError("planned worker failure")
        return _Reply(self.body)


class _RequiredWorkerOutput(BaseModel):
    ok: bool


def _runner_request(agent: Agent, **overrides) -> AG2TaskBatchRunnerRequest:
    payload = {
        "workflow_name": "TaskBatchWorkflow",
        "batch_id": "document_reviews",
        "task_id": "review_a",
        "chat_id": "chat-1",
        "app_id": "app-1",
        "agent_name": "WorkerAgent",
        "agent": agent,
        "prompt": "Review document A.",
        "context_variables": {"current_task_id": "review_a"},
        "structured_registry": {},
        "timeout_seconds": 5,
    }
    payload.update(overrides)
    return AG2TaskBatchRunnerRequest(**payload)


def _event_names(result) -> list[str]:
    return [event["event"] for event in result.lifecycle_events]


def _stable_lifecycle_shape(result) -> list[dict]:
    shape: list[dict] = []
    for event in result.lifecycle_events:
        stable = {
            key: value
            for key, value in event.items()
            if key not in {"task_id", "created_at", "expires_at", "task_stream_id"}
        }
        shape.append(stable)
    return shape


def test_parse_task_batches_config_accepts_canonical_payload() -> None:
    config = parse_task_batches_config(_valid_payload())

    assert config.version == 1
    assert config.batches[0].id == "document_reviews"
    assert config.batches[0].source.task_model == "DocumentReviewTask"
    assert config.batches[0].execution.concurrency == 4


def test_worker_identity_only_applies_when_declared_and_rejects_ambiguous_inputs():
    payload = _valid_payload()
    raw = payload["batches"][0]
    raw.update(id="workflow_generation_tasks", trigger_agent="PackBuildCoordinator")
    assert parse_task_batches_config(payload).batches[0].worker.identity_fields({}) == {}
    fields = raw["worker"]["response_identity"] = [
        {"task_field": "document", "response_field": "document_id"},
        {"task_field": "revision", "response_field": "revision", "optional": True},
    ]
    worker = parse_task_batches_config(payload).batches[0].worker
    assert worker.identity_fields({"document": "a"}) == {"document_id": "document"}
    assert worker.identity_fields({"document": "b", "revision": 2}) == {"document_id": "document", "revision": "revision"}
    for task in ({}, {"document": " "}, {"document": []}, {"document": "a", "revision": True}):
        with pytest.raises(ValueError, match="response_identity"):
            worker.identity_fields(task)
    fields.append({"task_field": "other", "response_field": "revision"})
    with pytest.raises(ValueError, match="distinct response fields"):
        parse_task_batches_config(payload)


def test_parse_task_batches_config_accepts_minimal_conveyor_payload() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "conveyors": [
                {
                    "id": "workflow_generation",
                    "decomposition_agent": "DecompositionAgent",
                    "execution_agents": ["AgentRosterAgent", "ToolsAgent"],
                    "concurrency": 3,
                }
            ],
        }
    )

    batch = config.batches[0]
    assert batch.id == "workflow_generation"
    assert batch.trigger_agent == "DecompositionAgent"
    assert batch.source.kind == "structured_output"
    assert batch.source.path == "DecompositionPlan.tasks"
    assert batch.source.task_model == "DecomposedTask"
    assert batch.worker.agent_field == "execution_agent"
    assert batch.worker.prompt_field == "task_prompt"
    assert batch.execution.dependency_field == "depends_on"
    assert batch.execution.concurrency == 3
    assert batch.result.context_key == "workflow_generation_results"
    assert batch.result.status_key == "workflow_generation_status"
    assert batch.result.require_owned_paths is False
    assert batch.allowed_execution_agents == ["AgentRosterAgent", "ToolsAgent"]


def test_parse_task_batches_config_rejects_duplicate_batch_ids() -> None:
    payload = _valid_payload()
    payload["batches"].append(dict(payload["batches"][0]))

    with pytest.raises(ValueError, match="duplicate task batch id"):
        parse_task_batches_config(payload)


def test_parse_task_batches_config_rejects_duplicate_conveyor_and_batch_ids() -> None:
    payload = _valid_payload()
    payload["conveyors"] = [
        {
            "id": "document_reviews",
            "decomposition_agent": "TriageAgent",
            "execution_agents": ["ReviewAgent"],
        }
    ]

    with pytest.raises(ValueError, match="duplicate task batch id"):
        parse_task_batches_config(payload)


@pytest.mark.asyncio
async def test_ag2_task_batch_runner_emits_authentic_start_and_completion_evidence() -> None:
    agent = _RunnerAgent('{"ok": true}')

    result = await AG2TaskBatchRunner().run(_runner_request(agent))

    assert result.status is RunStatus.COMPLETED
    assert result.output == {"ok": True}
    assert result.task_id
    assert result.capability == "mozaiks.task_batch.TaskBatchWorkflow.document_reviews.WorkerAgent"
    assert result.lifecycle_status == "completed"
    assert result.channel_id is None
    assert result.close_reason == "agent_ask_completed"
    assert _event_names(result) == ["TaskStarted", "TaskCompleted"]
    started = result.lifecycle_events[0]
    assert started["task_id"] == result.task_id
    assert started["capability"] == result.capability
    assert started["payload"]["mozaiks_task_id"] == "review_a"
    completed = result.lifecycle_events[1]
    assert completed["task_id"] == result.task_id
    assert completed["result"] == {"ok": True}
    assert result.started_at
    assert result.completed_at

    ask_kwargs = agent.ask_calls[0]["kwargs"]
    assert "response_schema" not in ask_kwargs
    assert TaskPromptProjection not in ask_kwargs["dependencies"]
    assert "TaskConfig" not in repr(ask_kwargs)
    assert not ask_kwargs.get("tools")
    assert "run_subtask" not in repr(ask_kwargs)
    assert "run_subtasks" not in repr(ask_kwargs)
    assert "background_agent_tool" not in repr(ask_kwargs)
    assert "dynamic_agent" not in repr(ask_kwargs)


@pytest.mark.asyncio
async def test_ag2_task_batch_runner_composes_task_with_public_agent_ask() -> None:
    agent = Agent(
        "WorkerAgent",
        prompt="deterministic test worker",
        config=TestConfig('{"ok": true}'),
    )

    result = await AG2TaskBatchRunner().run(_runner_request(agent))

    assert result.status is RunStatus.COMPLETED
    assert result.output == {"ok": True}
    assert result.lifecycle_status == "completed"
    assert result.close_reason == "agent_ask_completed"
    assert _event_names(result) == ["TaskStarted", "TaskCompleted"]
    started, completed = result.lifecycle_events
    assert started["payload"]["agent_name"] == agent.name
    assert started["payload"]["mozaiks_task_id"] == "review_a"
    assert started["task_id"] == completed["task_id"] == result.task_id


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["native", "prompted"])
async def test_per_call_response_contract_reaches_provider_and_preserves_worker_default(monkeypatch, mode):
    pytest.importorskip("openai")
    httpx2 = pytest.importorskip("httpx2")
    from ag2.config import OpenAICompletionsConfig

    from mozaiksai.core.workflow.agents import factory
    from tests.test_structured_output_fail_closed import _patch_agent_factory

    class Correction(BaseModel):
        model_config = ConfigDict(extra="forbid")
        decision: str

    bodies = [{"decision": "reuse"}, {"ok": True}, {"decision": "reuse", "ok": True}]
    requests = []

    def respond(request):
        assert request.url.host == "provider.invalid"
        body = bodies[len(requests)]
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "test-response", "object": "chat.completion", "created": 1, "model": "test-model",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(body),
            }}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
        })

    registry = {"WorkerAgent": _RequiredWorkerOutput}
    _patch_agent_factory(monkeypatch, agent_config={"name": "WorkerAgent", "structured_outputs_required": True},
                         registry=registry)
    monkeypatch.setenv("LLM_STRUCTURED_OUTPUT_MODE", mode)
    monkeypatch.setattr(factory, "Agent", Agent)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        provider = OpenAICompletionsConfig("test-model", api_key="test-only", base_url="https://provider.invalid",
                                           max_retries=0, streaming=False, http_client=http)
        monkeypatch.setattr(factory, "llm_config_to_ag2_config", lambda _: provider)
        agent = (await factory.create_agents("TaskBatchWorkflow"))["WorkerAgent"]
        # Per-call preparation uses the worker's creation-time transport, including on resume.
        monkeypatch.setenv("LLM_STRUCTURED_OUTPUT_MODE", "native" if mode == "prompted" else "prompted")
        for i, model in enumerate([Correction, None, Correction]):
            result = await AG2TaskBatchRunner().run(_runner_request(
                agent, response_model=model, structured_registry=registry,
            ))
            if i == 2:
                assert result.status is RunStatus.FAILED
                assert result.close_reason == "structured_output_validation_failed"
            else:
                assert result.status is RunStatus.COMPLETED, result.error
                assert result.output == bodies[i]
                assert _event_names(result) == ["TaskStarted", "TaskCompleted"]

    assert registry == {"WorkerAgent": _RequiredWorkerOutput}
    assert len(requests) == 3
    for request, field in zip(requests, ["decision", "ok", "decision"], strict=True):
        if mode == "native":
            schema = request["response_format"]["json_schema"]["schema"]
            assert list(schema["properties"]) == [field]
            assert schema["additionalProperties"] is False
        else:
            assert "response_format" not in request
            prompt = "\n".join(str(message["content"]) for message in request["messages"])
            assert f'"{field}"' in prompt
            other_field = "ok" if field == "decision" else "decision"
            assert f'"{other_field}"' not in prompt


@pytest.mark.asyncio
async def test_ag2_task_batch_runner_exposes_scoped_writer_through_dependencies_only() -> None:
    policy = build_context_authority_policy(
        workflow_name="TaskBatchWorkflow",
        definitions={
            "app_validation_status": {
                "authority_class": ContextAuthorityClass.CLOSED_WRITER_QUALITY_STATE,
                "writer_ids": ["deterministic_tool"],
                "model_visible": False,
            }
        },
    )
    agent = _RunnerAgent('{"ok": true}')
    projection = TaskPromptProjection(system_message="Review this bounded correction.")

    result = await AG2TaskBatchRunner().run(
        _runner_request(
            agent,
            context_variables={"current_task_id": "review_a"},
            context_authority_policy=policy,
            prompt_projection=projection,
        )
    )

    assert result.status is RunStatus.COMPLETED
    ask_kwargs = agent.ask_calls[0]["kwargs"]
    assert ask_kwargs["dependencies"][TaskPromptProjection] is projection
    assert ask_kwargs["variables"] == {"current_task_id": "review_a"}
    assert CONTEXT_AUTHORITY_WRITER_DEP not in ask_kwargs["variables"]
    writer = ask_kwargs["dependencies"][CONTEXT_AUTHORITY_WRITER_DEP]
    assert isinstance(writer, ScopedContextWriter)

    context = _ag2_dependency_context(ask_kwargs)
    injected = Inject(CONTEXT_AUTHORITY_WRITER_DEP).set_param_name("writer")
    resolved = injected.use(**{CONTEXT_OPTION_NAME: context})
    assert resolved["writer"] is writer


@pytest.mark.asyncio
async def test_ag2_task_batch_runner_emits_failure_evidence_for_worker_exception() -> None:
    agent = _RunnerAgent("{}", fail=True)

    result = await AG2TaskBatchRunner().run(_runner_request(agent))

    assert result.status is RunStatus.FAILED
    assert result.lifecycle_status == "failed"
    assert result.close_reason == "worker_failed"
    assert result.channel_id is None
    assert _event_names(result) == ["TaskStarted", "TaskFailed"]
    assert result.lifecycle_events[-1]["error"] == "planned worker failure"


@pytest.mark.asyncio
async def test_ag2_task_batch_runner_represents_timeout_as_task_expiry() -> None:
    agent = _RunnerAgent("{}", delay_seconds=2.0)

    result = await AG2TaskBatchRunner().run(
        _runner_request(agent, timeout_seconds=1)
    )

    assert result.status is RunStatus.PAUSED
    assert result.lifecycle_status == "expired"
    assert result.close_reason == "expired"
    assert result.channel_id is None
    assert _event_names(result) == ["TaskStarted", "TaskExpired"]
    assert "did not complete within 1 seconds" in str(result.error)


@pytest.mark.asyncio
async def test_ag2_task_batch_runner_represents_worker_cancellation_truthfully() -> None:
    agent = _RunnerAgent("{}", cancel=True)

    result = await AG2TaskBatchRunner().run(_runner_request(agent))

    assert result.status is RunStatus.PAUSED
    assert result.lifecycle_status == "cancelled"
    assert result.close_reason == "cancelled"
    assert result.channel_id is None
    assert _event_names(result) == ["TaskStarted", "TaskCancelled"]
    assert result.lifecycle_events[-1]["reason"] == "cancelled"


@pytest.mark.asyncio
async def test_ag2_task_batch_runner_fails_lifecycle_on_structured_output_validation_error() -> None:
    agent = _RunnerAgent('{"unexpected": true}')

    result = await AG2TaskBatchRunner().run(
        _runner_request(
            agent,
            structured_registry={"WorkerAgent": _RequiredWorkerOutput},
        )
    )

    assert result.status is RunStatus.FAILED
    assert result.lifecycle_status == "failed"
    assert result.close_reason == "structured_output_validation_failed"
    assert result.channel_id is None
    assert _event_names(result) == ["TaskStarted", "TaskFailed"]
    assert "structured output validation failed" in str(result.error)
    assert "structured output validation failed" in result.lifecycle_events[-1]["error"]


@pytest.mark.asyncio
async def test_ag2_task_batch_lifecycle_evidence_shape_is_repeatable_offline() -> None:
    first = await AG2TaskBatchRunner().run(_runner_request(_RunnerAgent('{"ok": true}')))
    second = await AG2TaskBatchRunner().run(_runner_request(_RunnerAgent('{"ok": true}')))

    assert _stable_lifecycle_shape(first) == _stable_lifecycle_shape(second)
    assert first.task_id != second.task_id
    assert first.channel_id is None
    assert second.channel_id is None


def test_load_task_batches_config_resolves_workflow_local_file(tmp_path: Path) -> None:
    workflow_dir = tmp_path / "TaskBatchWorkflow"
    batch_dir = workflow_dir / "extended_orchestration"
    batch_dir.mkdir(parents=True)
    (batch_dir / "task_batches.yaml").write_text(
        """
version: 1
batches:
  - id: document_reviews
    trigger_agent: TriageAgent
    source:
      kind: context_variable
      path: review_plan.tasks
      task_model: DocumentReviewTask
    result:
      context_key: document_review_results
      status_key: document_review_status
""".lstrip(),
        encoding="utf-8",
    )

    config = load_task_batches_config("TaskBatchWorkflow", workflows_root=tmp_path)

    assert config is not None
    assert config.batches[0].id == "document_reviews"


def test_resolve_path_value_reads_context_variable_paths() -> None:
    payload = {"app_task_batch_items": [{"task_id": "a"}, {"task_id": "b"}]}

    assert resolve_path_value(payload, "app_task_batch_items.1.task_id") == "b"


@pytest.mark.asyncio
async def test_execute_task_batches_for_trigger_collects_worker_outputs() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "batches": [
                {
                    "id": "app_build_tasks",
                    "trigger_agent": "AppPlanAgent",
                    "source": {
                        "kind": "context_variable",
                        "path": "app_task_batch_items",
                        "task_model": "AppBuildTask",
                    },
                    "worker": {
                        "mode": "ag2_agent",
                        "agent_field": "initial_agent",
                        "prompt_field": "initial_message",
                        "context_fields": ["task_type"],
                    },
                    "execution": {"concurrency": 2, "failure_policy": "fail_batch"},
                    "result": {
                        "context_key": "app_task_batch_results",
                        "status_key": "app_task_batch_status",
                    },
                }
            ],
        }
    )

    seen_variables: list[dict] = []

    class _FakeAgent:
        async def ask(self, message, **kwargs):
            variables = _ag2_task_context(kwargs)
            seen_variables.append(variables)
            task_id = variables["current_build_task_id"]
            return SimpleNamespace(
                body=json.dumps(
                    {
                        "agent_message": f"done {task_id}",
                        "code_files": [
                            {
                                "filename": f"modules/{task_id}/module.yaml",
                                "content": "name: test",
                            }
                        ],
                    }
                )
            )

    context = {
        "app_task_batch_items": [
            {
                "task_id": "profiles",
                "task_type": "module_contract",
                "initial_agent": "WorkerAgent",
                "initial_message": "Build profiles.",
                "owned_paths": ["modules/profiles/module.yaml"],
            },
            {
                "task_id": "feed",
                "task_type": "module_contract",
                "initial_agent": "WorkerAgent",
                "initial_message": "Build feed.",
                "depends_on": ["profiles"],
                "owned_paths": ["modules/feed/module.yaml"],
            },
        ],
    }

    result = await execute_task_batches_for_trigger(
        workflow_name="AppGenerator",
        trigger_agent="AppPlanAgent",
        batches_config=config,
        agents={"WorkerAgent": _FakeAgent()},
        context_variables=context,
        fresh_agents_per_task=False,
    )

    assert result["app_build_tasks"]["status"] == "completed"
    assert context["app_task_batch_status"] == "completed"
    assert sorted(k for k in context["app_task_batch_results"] if not k.startswith("_")) == [
        "feed",
        "profiles",
    ]
    assert context["app_task_batch_results"]["_meta"]["concurrency"] == 2
    assert context["app_task_batch_results"]["profiles"]["code_files"][0]["filename"] == (
        "modules/profiles/module.yaml"
    )
    lifecycle = context["app_task_batch_results"]["profiles"]["_ag2_task_lifecycle"]
    assert lifecycle["channel_id"] is None
    assert lifecycle["status"] == "completed"
    assert [event["event"] for event in lifecycle["events"]] == [
        "TaskStarted",
        "TaskCompleted",
    ]
    assert seen_variables[0]["task_run_mode"] is True
    assert seen_variables[0]["current_build_task_type"] == "module_contract"
    assert seen_variables[0]["dependency_task_outputs"] == {}
    feed_variables = next(
        variables
        for variables in seen_variables
        if variables["current_build_task_id"] == "feed"
    )
    assert "profiles" in feed_variables["dependency_task_outputs"]
    assert feed_variables["dependency_task_outputs"]["profiles"]["code_files"][0]["filename"] == (
        "modules/profiles/module.yaml"
    )
    assert feed_variables["app_task_batch_results"]["_meta"]["status"] == "running"
    assert feed_variables["app_task_batch_results"]["_meta"]["completed_tasks"] == ["profiles"]


@pytest.mark.asyncio
async def test_conveyor_executes_dependency_graph_and_injects_upstream_outputs() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "conveyors": [
                {
                    "id": "workflow_generation",
                    "decomposition_agent": "DecompositionAgent",
                    "execution_agents": ["AgentRosterAgent", "TransitionGraphAgent"],
                    "concurrency": 2,
                }
            ],
        }
    )

    seen_variables: dict[str, dict] = {}

    class _FakeAgent:
        def __init__(self, name: str) -> None:
            self.name = name

        async def ask(self, message, **kwargs):
            variables = _ag2_task_context(kwargs)
            task_id = variables["current_task_id"]
            seen_variables[task_id] = variables
            if self.name == "AgentRosterAgent":
                return SimpleNamespace(
                    body=json.dumps(
                        {
                            "task_id": task_id,
                            "agents": ["IntakeAgent", "ReviewAgent"],
                            "summary": "Agent roster complete.",
                        }
                    )
                )
            dependency_outputs = variables["dependency_task_outputs"]
            roster = dependency_outputs["agent_roster"]["agents"]
            return SimpleNamespace(
                body=json.dumps(
                    {
                        "task_id": task_id,
                        "transition_sources": roster,
                        "summary": "Transition graph used upstream roster.",
                    }
                )
            )

    context = {}
    structured_output = {
        "DecompositionPlan": {
            "tasks": [
                {
                    "task_id": "agent_roster",
                    "execution_agent": "AgentRosterAgent",
                    "task_prompt": "Create the agent roster.",
                    "depends_on": [],
                },
                {
                    "task_id": "transition_graph",
                    "execution_agent": "TransitionGraphAgent",
                    "task_prompt": "Create transitions from the agent roster.",
                    "depends_on": ["agent_roster"],
                },
            ]
        }
    }

    await execute_task_batches_for_trigger(
        workflow_name="AgentGenerator",
        trigger_agent="DecompositionAgent",
        batches_config=config,
        agents={
            "AgentRosterAgent": _FakeAgent("AgentRosterAgent"),
            "TransitionGraphAgent": _FakeAgent("TransitionGraphAgent"),
        },
        context_variables=context,
        structured_output=structured_output,
        fresh_agents_per_task=False,
    )

    assert context["workflow_generation_status"] == "completed"
    assert context["workflow_generation_results"]["transition_graph"]["transition_sources"] == [
        "IntakeAgent",
        "ReviewAgent",
    ]
    transition_context = seen_variables["transition_graph"]
    assert transition_context["decomposition_plan"]["tasks"][0]["task_id"] == "agent_roster"
    assert transition_context["dependency_task_outputs"] == {
        "agent_roster": context["workflow_generation_results"]["agent_roster"]
    }
    assert transition_context["completed_task_outputs"]["agent_roster"]["summary"] == (
        "Agent roster complete."
    )
    assert transition_context["workflow_generation_results"]["_meta"]["completed_tasks"] == [
        "agent_roster"
    ]


@pytest.mark.asyncio
async def test_conveyor_rejects_task_for_agent_outside_allowed_execution_agents() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "conveyors": [
                {
                    "id": "workflow_generation",
                    "decomposition_agent": "DecompositionAgent",
                    "execution_agents": ["AgentRosterAgent"],
                }
            ],
        }
    )

    with pytest.raises(RuntimeError, match="outside allowed conveyor agents"):
        await execute_task_batches_for_trigger(
            workflow_name="AgentGenerator",
            trigger_agent="DecompositionAgent",
            batches_config=config,
            agents={"ToolsAgent": object()},
            context_variables={},
            structured_output={
                "DecompositionPlan": {
                    "tasks": [
                        {
                            "task_id": "tools",
                            "execution_agent": "ToolsAgent",
                            "task_prompt": "Create tools.",
                        }
                    ]
                }
            },
            fresh_agents_per_task=False,
        )


@pytest.mark.asyncio
async def test_execute_task_batches_rejects_cyclic_dependencies_before_worker_execution() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "conveyors": [
                {
                    "id": "workflow_generation",
                    "decomposition_agent": "DecompositionAgent",
                    "execution_agents": ["AgentRosterAgent"],
                    "concurrency": 1,
                }
            ],
        }
    )

    class _UnexpectedAgent:
        async def ask(self, message, **kwargs):
            raise AssertionError("cyclic dependencies must fail before worker execution")

    with pytest.raises(ValueError, match="unresolved or cyclic dependencies"):
        await execute_task_batches_for_trigger(
            workflow_name="AgentGenerator",
            trigger_agent="DecompositionAgent",
            batches_config=config,
            agents={"AgentRosterAgent": _UnexpectedAgent()},
            context_variables={},
            structured_output={
                "DecompositionPlan": {
                    "tasks": [
                        {
                            "task_id": "agent_roster",
                            "execution_agent": "AgentRosterAgent",
                            "task_prompt": "Create the agent roster.",
                            "depends_on": ["transition_graph"],
                        },
                        {
                            "task_id": "transition_graph",
                            "execution_agent": "AgentRosterAgent",
                            "task_prompt": "Create the transition graph.",
                            "depends_on": ["agent_roster"],
                        },
                    ]
                }
            },
            fresh_agents_per_task=False,
        )


@pytest.mark.asyncio
async def test_execute_task_batches_rejects_overlapping_owned_paths() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "batches": [
                {
                    "id": "app_build_tasks",
                    "trigger_agent": "AppPlanAgent",
                    "source": {
                        "kind": "context_variable",
                        "path": "app_task_batch_items",
                        "task_model": "AppBuildTask",
                    },
                    "result": {
                        "context_key": "app_task_batch_results",
                        "status_key": "app_task_batch_status",
                        "require_owned_paths": True,
                    },
                }
            ],
        }
    )

    context = {
        "app_task_batch_items": [
            {
                "task_id": "profiles",
                "initial_agent": "WorkerAgent",
                "initial_message": "Build profiles.",
                "owned_paths": ["modules/shared/module.yaml"],
            },
            {
                "task_id": "feed",
                "initial_agent": "WorkerAgent",
                "initial_message": "Build feed.",
                "owned_paths": ["modules/shared/module.yaml"],
            },
        ],
    }

    with pytest.raises(ValueError, match="owned_paths declared by multiple tasks"):
        await execute_task_batches_for_trigger(
            workflow_name="AppGenerator",
            trigger_agent="AppPlanAgent",
            batches_config=config,
            agents={"WorkerAgent": object()},
            context_variables=context,
            fresh_agents_per_task=False,
        )


@pytest.mark.asyncio
async def test_execute_task_batches_materializes_typed_worker_files_before_validation() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "batches": [
                {
                    "id": "app_build_tasks",
                    "trigger_agent": "AppPlanAgent",
                    "source": {
                        "kind": "context_variable",
                        "path": "app_task_batch_items",
                        "task_model": "AppBuildTask",
                    },
                    "result": {
                        "context_key": "app_task_batch_results",
                        "status_key": "app_task_batch_status",
                        "require_owned_paths": True,
                    },
                }
            ],
        }
    )

    class _FakeAgent:
        async def ask(self, message, **kwargs):
            return SimpleNamespace(
                body=json.dumps(
                    {
                        "DatabaseOutput": {
                            "database_files": [
                                {
                                    "path": "data/contract.json",
                                    "kind": "data_contract_json",
                                    "purpose": "Data contract artifact.",
                                    "entity_refs": ["ticket"],
                                    "content": "{\"surfaces\":[]}\n",
                                }
                            ],
                            "pending_schema_migration": None,
                            "agent_message": "Staged data contract.",
                        }
                    }
                )
            )

    approved_contract = {"version": "1", "surfaces": []}
    bridge = ContextVariablesBridge({
        "data_contract": approved_contract,
        "app_task_batch_items": [
            {
                "task_id": "data_contract",
                "initial_agent": "WorkerAgent",
                "initial_message": "Build data contract.",
                "owned_paths": ["data/contract.json"],
            },
        ],
    })
    context = bridge.snapshot()

    async def checkpoint(updates):
        for key, value in updates.items():
            bridge.set(key, value)

    await execute_task_batches_for_trigger(
        workflow_name="AppGenerator",
        trigger_agent="AppPlanAgent",
        batches_config=config,
        agents={"WorkerAgent": _FakeAgent()},
        context_variables=context,
        fresh_agents_per_task=False,
        checkpoint=checkpoint,
    )

    output = context["app_task_batch_results"]["data_contract"]
    assert output["code_files"] == [
        {"filename": "data/contract.json", "content": json.dumps(approved_contract, indent=2)}
    ]
    assert bridge.snapshot()["data_contract"] == approved_contract


@pytest.mark.asyncio
async def test_page_bundle_task_preserves_valid_worker_sections_and_plan_identity() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "batches": [
                {
                    "id": "app_build_tasks",
                    "trigger_agent": "AppPlanAgent",
                    "source": {
                        "kind": "context_variable",
                        "path": "app_task_batch_items",
                        "task_model": "AppBuildTask",
                    },
                    "result": {
                        "context_key": "app_task_batch_results",
                        "status_key": "app_task_batch_status",
                        "require_owned_paths": True,
                    },
                }
            ],
        }
    )

    class _FakeAgent:
        async def ask(self, message, **kwargs):
            return SimpleNamespace(
                body=json.dumps(
                    {
                        "manifest": {
                            "app_name": "Support",
                            "default_route": "/tickets",
                            "auth_strategy": "role-based",
                            "roles": ["support"],
                        },
                        "pages": [
                            {
                                "name": "Tickets",
                                "route": "/tickets",
                                "schema_version": "mozaiks.app_page.v1",
                                "title": "Tickets",
                                "page_type": "record_list",
                                "layout": "full-width",
                                "sections": [
                                    {
                                        "id": "worker-table",
                                        "primitive": "DataTable",
                                        "config": {"columns": ["subject"], "data_source": {"module_id": "tickets", "action_id": "list_tickets"}, "search": True},
                                    }
                                ],
                            },
                            {"schema_version": "mozaiks.app_page.v1", "name": "Settings", "route": "/settings", "title": "Settings", "page_type": "settings", "layout": "full-width", "sections": [{"id": "settings-header", "primitive": "PageHeader", "config": {"title": "Queue Settings"}}]},
                        ],
                        "journeys": [{
                            "journey_id": "inspect-ticket", "task": "Find a ticket",
                            "starting_state": "Signed in", "success_criterion": "The ticket opens",
                            "audiences": [{"id": "assignee", "label": "Assignee", "description": "Reviews an assigned ticket."}],
                        }],
                        "agent_message": "Generated pages.",
                    }
                )
            )

    context = {
        "app_id": "host",
        "build_mode": "revision",
        "run_build_binding": {
            "target_app_id": "support", "build_id": "build-one", "build_registry_id": "registry", "phase": "refinement",
        },
        "revision_source_artifact_version_id": "original-support",
        "revision_journey_catalog_source": {
            "source_id": "original-support",
            "document": json.dumps({"app_id": "support", "journeys": [
                {"journey_id": "inspect-ticket", "task": "Inspect", "starting_state": "Signed in", "success_criterion": "Open"},
                {"journey_id": "reply", "task": "Reply", "starting_state": "Open", "success_criterion": "Saved"},
            ]}),
        },
        "generated_files": {"modules/tickets/module.yaml": yaml.safe_dump({
            "module": {"id": "tickets"}, "actions": [{"id": "list_tickets", "output_schema": {
                "type": "object", "properties": {
                    "items": {"type": "array", "items": {
                        "type": "object", "properties": {"subject": {"type": "string"}},
                    }},
                    "total": {"type": "integer"},
                },
            }}],
        })},
        "build_timestamp": "2026-09-12T00:00:00Z",
        "app_build_plan": {
            "pages": [
                {
                    "name": "Tickets",
                    "route": "/tickets",
                    "purpose": "Review tickets.",
                    "sections_hint": [
                        {
                            "primitive": "ResourceTable",
                            "section_id_hint": "tickets-table",
                            "data_source": {"module_id": "tickets", "action_id": "list_tickets"},
                        }
                    ],
                },
                {
                    "name": "Settings",
                    "route": "/settings",
                    "purpose": "Configure queue defaults.",
                    "sections_hint": [
                        {
                            "primitive": "PageHeader",
                            "section_id_hint": "settings-header",
                            "config_hint": "{\"title\": \"Settings\"}",
                        }
                    ],
                },
            ]
        },
        "app_task_batch_items": [
            {
                "task_id": "pages",
                "task_type": "page_bundle",
                "initial_agent": "WorkerAgent",
                "initial_message": "Build pages.",
                "owned_paths": ["app.json", "ui/pages/tickets.yaml", "ui/pages/settings.yaml", "config/journeys.json"],
            },
        ],
    }

    await execute_task_batches_for_trigger(
        workflow_name="AppGenerator",
        trigger_agent="AppPlanAgent",
        batches_config=config,
        agents={"WorkerAgent": _FakeAgent()},
        context_variables=context,
        fresh_agents_per_task=False,
    )

    code_files = context["app_task_batch_results"]["pages"]["code_files"]
    output = context["app_task_batch_results"]["pages"]
    file_map = {entry["filename"]: entry["content"] for entry in code_files}
    assert set(file_map) >= {"provenance.yaml", "ui/pages/tickets.yaml", "ui/pages/settings.yaml"}
    assert "2026-09-12T00:00:00" in file_map["provenance.yaml"]
    catalog = json.loads(file_map["config/journeys.json"])
    assert catalog["app_id"] == "support"
    assert [row["journey_id"] for row in catalog["journeys"]] == ["inspect-ticket", "reply"]
    assert catalog["journeys"][0]["task"] == "Find a ticket"
    assert catalog["journeys"][1]["task"] == "Reply"
    assert catalog["journeys"][0]["audiences"][0]["id"] == "assignee"
    assert output["_page_materialization_source"] == "app_schema_output"
    assert output["_page_materialized_paths"] == [
        "ui/pages/tickets.yaml",
        "ui/pages/settings.yaml",
    ]
    tickets_page = yaml.safe_load(file_map["ui/pages/tickets.yaml"])
    assert tickets_page["sections"][0]["primitive"] == "DataTable"
    assert tickets_page["sections"][0]["id"] == "worker-table"
    assert tickets_page["sections"][0]["config"]["search"] is True
    assert tickets_page["sections"][0]["config"]["data_key"] == "items"
    assert tickets_page["sections"][0]["config"]["api_endpoint"] == "/api/modules/tickets/list_tickets"
    assert yaml.safe_load(file_map["ui/pages/settings.yaml"])["route"] == "/settings"


@pytest.mark.asyncio
async def test_module_contract_task_allows_optional_contract_family_outputs() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "batches": [
                {
                    "id": "app_build_tasks",
                    "trigger_agent": "AppPlanAgent",
                    "source": {
                        "kind": "context_variable",
                        "path": "app_task_batch_items",
                        "task_model": "AppBuildTask",
                    },
                    "result": {
                        "context_key": "app_task_batch_results",
                        "status_key": "app_task_batch_status",
                        "require_owned_paths": True,
                    },
                }
            ],
        }
    )

    class _FakeAgent:
        async def ask(self, message, **kwargs):
            return SimpleNamespace(
                body=json.dumps(
                    {
                        "code_files": [
                            {
                                "filename": "modules/tickets/module.yaml",
                                "content": "id: tickets\n",
                            },
                            {
                                "filename": "modules/tickets/contracts/events.yaml",
                                "content": "events: []\n",
                            },
                            {
                                "filename": "modules/tickets/contracts/reactions.yaml",
                                "content": "reactions: []\n",
                            },
                        ]
                    }
                )
            )

    context = {
        "app_task_batch_items": [
            {
                "task_id": "tickets_contract",
                "task_type": "module_contract",
                "capability_pack_id": "tickets",
                "initial_agent": "WorkerAgent",
                "initial_message": "Build tickets contract.",
                "owned_paths": [
                    "modules/tickets/module.yaml",
                    "modules/tickets/contracts/events.yaml",
                    "modules/tickets/contracts/notifications.yaml",
                ],
            },
        ],
    }

    await execute_task_batches_for_trigger(
        workflow_name="AppGenerator",
        trigger_agent="AppPlanAgent",
        batches_config=config,
        agents={"WorkerAgent": _FakeAgent()},
        context_variables=context,
        fresh_agents_per_task=False,
    )

    assert context["app_task_batch_status"] == "completed"


@pytest.mark.asyncio
async def test_execute_task_batches_rejects_worker_output_outside_owned_paths() -> None:
    config = parse_task_batches_config(
        {
            "version": 1,
            "batches": [
                {
                    "id": "app_build_tasks",
                    "trigger_agent": "AppPlanAgent",
                    "source": {
                        "kind": "context_variable",
                        "path": "app_task_batch_items",
                        "task_model": "AppBuildTask",
                    },
                    "execution": {"retry_limit": 0},
                    "result": {
                        "context_key": "app_task_batch_results",
                        "status_key": "app_task_batch_status",
                        "require_owned_paths": True,
                    },
                }
            ],
        }
    )

    class _FakeAgent:
        async def ask(self, message, **kwargs):
            return SimpleNamespace(
                body=json.dumps(
                    {
                        "agent_message": "done",
                        "code_files": [
                            {
                                "filename": "modules/feed/module.yaml",
                                "content": "name: feed",
                            }
                        ],
                    }
                )
            )

    context = {
        "app_task_batch_items": [
            {
                "task_id": "profiles",
                "initial_agent": "WorkerAgent",
                "initial_message": "Build profiles.",
                "owned_paths": ["modules/profiles/module.yaml"],
            },
        ],
    }

    with pytest.raises(RuntimeError, match="outside owned_paths"):
        await execute_task_batches_for_trigger(
            workflow_name="AppGenerator",
            trigger_agent="AppPlanAgent",
            batches_config=config,
            agents={"WorkerAgent": _FakeAgent()},
            context_variables=context,
            fresh_agents_per_task=False,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize("failure_kind", ["ownership", "null_manifest", "task_identity", "form_payload", "submit_source"])
async def test_task_output_validation_uses_the_declared_retry_budget(repair: bool, failure_kind: str) -> None:
    payload = _valid_payload()
    batch = payload["batches"][0]
    batch["execution"]["retry_limit"] = 1
    batch["result"]["require_owned_paths"] = True
    config = parse_task_batches_config(payload)
    valid = {"code_files": [{"filename": "modules/profiles/module.yaml", "content": "id: profiles"}]}
    if failure_kind == "ownership":
        invalid = {"code_files": [{"filename": "modules/other/module.yaml", "content": "id: other"}]}
        error = "outside owned_paths"
    elif failure_kind == "null_manifest":
        invalid = {
            "module_contract": {"module_id": "profiles", "module_yaml": None},
            "code_files": [{"filename": "modules/profiles/module.yaml", "content": "id: profiles"}],
        }
        error = "module_yaml is null"
    elif failure_kind == "task_identity":
        invalid = {**valid, "task_id": "another_task"}
        error = "mismatched task_id"
    else:
        from tests.test_page_schema_runtime_validation import _valid_page

        page = _valid_page(sections=[{
            "id": "edit", "primitive": "Form", "config": {
                "fields": [{"name": "name", "label": "Name", "type": "text"},
                           {"name": "notes", "label": "Notes", "type": "textarea"}],
                "submit_action": {"label": "Save", "action_type": "submit",
                                  "data_source": {"module_id": "profiles", "action_id": "update"},
                                  "payload": {"record_id": "{selected_row.id}"}},
            },
        }])
        invalid = {"code_files": [{"filename": "ui/pages/home.yaml", "content": yaml.safe_dump(page)}]}
        page["sections"][0]["config"]["submit_action"]["payload"].update({
            "name": "{form.name}", "notes": "{form.notes}",
        })
        valid = {"code_files": [{"filename": "ui/pages/home.yaml", "content": yaml.safe_dump(page)}]}
        error = "page_schema.incomplete_form_payload"
        if failure_kind == "submit_source":
            page["sections"][0]["config"]["submit_action"]["data_source"] = None
            invalid = {"code_files": [{"filename": "ui/pages/home.yaml", "content": yaml.safe_dump(page)}]}
            error = "submit actions require data_source"

    class RepairAgent(_RunnerAgent):
        async def ask(self, message, **kwargs):
            self.ask_calls.append({"message": message, "kwargs": kwargs})
            return _Reply(json.dumps(valid if repair and len(self.ask_calls) == 2 else invalid))

    agent = RepairAgent("")
    context = {"review_plan": {"tasks": [{
        "task_id": "profiles", "initial_agent": "WorkerAgent", "initial_message": "Build profiles.",
        "owned_paths": ["modules/profiles/module.yaml"],
    }]}}
    if failure_kind in {"form_payload", "submit_source"}:
        context["review_plan"]["tasks"][0].update({
            "task_type": "page_bundle", "owned_paths": ["ui/pages/home.yaml"],
        })
        context["app_build_plan"] = {"pages": [{"name": "home", "route": "/home"}]}
        context["generated_files"] = {
            "modules/profiles/module.yaml": "module:\n  id: profiles\nactions:\n- id: update\n",
        }

    async def execute():
        return await execute_task_batches_for_trigger(
            workflow_name="TaskBatchWorkflow", trigger_agent="TriageAgent", batches_config=config,
            agents={"WorkerAgent": agent}, context_variables=context, fresh_agents_per_task=False,
        )

    if repair:
        await execute()
        assert context["document_review_status"] == "completed"
        actual = context["document_review_results"]["profiles"]["code_files"]
        if failure_kind in {"form_payload", "submit_source"}:
            saved = yaml.safe_load(actual[0]["content"])
            action = saved["sections"][0]["config"]["submit_action"]
            assert action["href"] == "/api/modules/profiles/update"
            assert action["payload"] == {"record_id": "{selected_row.id}", "name": "{form.name}", "notes": "{form.notes}"}
            assert "data_source" not in action
        else:
            assert actual == valid["code_files"]
    else:
        with pytest.raises(RuntimeError, match=error):
            await execute()
        assert context["document_review_status"] == "failed"
        assert "profiles" not in context["document_review_results"]
    assert len(agent.ask_calls) == 2
    assert "[TASK VALIDATION FEEDBACK]" not in agent.ask_calls[0]["message"]
    assert "[TASK VALIDATION FEEDBACK]" in agent.ask_calls[1]["message"]
    assert error in agent.ask_calls[1]["message"]
    assert "[REJECTED TASK OUTPUT]" not in agent.ask_calls[0]["message"]
    rejected_json = agent.ask_calls[1]["message"].split("complete task output.\n", 1)[1]
    assert json.loads(rejected_json) == invalid
