"""A transient provider failure must not end a workflow turn.

Live traversal run 4 (mozaiks#1005, finding 4) lost a whole stage to one
provider ``Connection error``. Run 32 (mozaiks#1198) lost DesignDocs to Gemini
``503 UNAVAILABLE`` ("high demand"), sent as an error chunk 78 seconds into a
streamed reply. AG2's ``RetryMiddleware`` repeats an LLM call only when the
failed attempt published nothing, so it cannot help a call that was streaming
when the provider gave up, and it was attached only to agents with a response
schema. Provider calls now return complete responses by default, and every
workflow agent carries the retry.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import httpx2
import pytest
from ag2 import Agent
from ag2.events import ModelMessage, ModelResponse
from ag2.middleware import RetryMiddleware

from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
from mozaiksai.core.workflow.agents import factory


def _openai_llm_config(**extra):
    return {"config_list": [{"api_type": "openai", "model": "gpt-5-mini", "api_key": "test-key"}], **extra}


def test_provider_streaming_follows_the_ag2_default_unless_configured() -> None:
    assert llm_config_to_ag2_config(_openai_llm_config()).streaming is False
    assert llm_config_to_ag2_config(_openai_llm_config(streaming=True)).streaming is True


def test_the_default_gemini_provider_also_returns_complete_responses() -> None:
    gemini = {"config_list": [{"api_type": "google", "model": "gemini-3.8-flash", "api_key": "test-key"}]}
    assert llm_config_to_ag2_config(gemini).streaming is False
    assert llm_config_to_ag2_config({**gemini, "streaming": True}).streaming is True


class _FlakyProvider:
    """Fails the first call before publishing anything, then answers."""

    model = "offline-retry"
    provider = "openai"

    def __init__(self) -> None:
        self.calls = 0

    def copy(self):
        return self

    def create(self):
        async def client(events, context, *, tools, response_schema, serializer):
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("Connection error.")
            return ModelResponse(ModelMessage("Completed."))

        return client


@pytest.mark.asyncio
async def test_workflow_agent_without_a_schema_retries_a_transient_provider_failure(monkeypatch) -> None:
    from mozaiksai.core.tokens.guard import TokenUsageGuard
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import tools
    from mozaiksai.core.workflow.outputs import structured

    config = {
        "agents": {"agents": {
            "Writer": {"name": "Writer", "system_message": "Write the reply.", "structured_outputs_required": False},
        }},
        "context_variables": {"definitions": {}, "agents": {}},
    }
    provider = _FlakyProvider()
    monkeypatch.setattr(factory, "workflow_manager", SimpleNamespace(
        get_config=lambda _: config, get_auto_tool_agents=lambda _: set(),
    ))
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda _: {})
    monkeypatch.setattr(factory, "llm_config_to_ag2_config", lambda _: provider)
    stub_config = AsyncMock(return_value=(None, {"config_list": [{"model": provider.model, "api_key": "test"}]}))
    monkeypatch.setattr(llm_config, "get_llm_config", stub_config)
    monkeypatch.setattr(structured, "get_llm_for_workflow", stub_config)
    monkeypatch.setattr(TokenUsageGuard, "check_or_raise", AsyncMock())
    monkeypatch.setattr(tools, "load_agent_tool_functions", lambda _: {})

    agents = await factory.create_agents("RetryFlow", context_variables={})
    reply = await agents["Writer"].ask("Write it.")

    assert reply.body == "Completed."
    assert provider.calls == 2


async def _writer_with_guard(monkeypatch, provider, guard):
    from mozaiksai.core.tokens.guard import TokenUsageGuard
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import tools
    from mozaiksai.core.workflow.outputs import structured

    config = {
        "agents": {"agents": {
            "Writer": {"name": "Writer", "system_message": "Write the reply.", "structured_outputs_required": False},
        }},
        "context_variables": {"definitions": {}, "agents": {}},
    }
    monkeypatch.setattr(factory, "workflow_manager", SimpleNamespace(
        get_config=lambda _: config, get_auto_tool_agents=lambda _: set(),
    ))
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda _: {})
    monkeypatch.setattr(factory, "llm_config_to_ag2_config", lambda _: provider)
    stub_config = AsyncMock(return_value=(None, {"config_list": [{"model": provider.model, "api_key": "test"}]}))
    monkeypatch.setattr(llm_config, "get_llm_config", stub_config)
    monkeypatch.setattr(structured, "get_llm_for_workflow", stub_config)
    monkeypatch.setattr(TokenUsageGuard, "check_or_raise", guard)
    monkeypatch.setattr(tools, "load_agent_tool_functions", lambda _: {})
    agents = await factory.create_agents("RetryFlow", context_variables={})
    return agents["Writer"]


@pytest.mark.asyncio
async def test_every_provider_attempt_passes_the_wallet_preflight(monkeypatch) -> None:
    """A retry is a new provider call, so it is checked against the wallet again."""
    provider = _FlakyProvider()
    guard = AsyncMock()
    writer = await _writer_with_guard(monkeypatch, provider, guard)

    reply = await writer.ask("Write it.")

    assert reply.body == "Completed."
    assert provider.calls == 2
    assert guard.await_count == 2


@pytest.mark.asyncio
async def test_a_retry_never_reaches_the_provider_once_the_wallet_is_empty(monkeypatch) -> None:
    """Another call can empty the wallet between attempts; the retry is then refused."""
    from mozaiksai.core.tokens.guard import TokenUsageDecision, TokenUsageDenied

    denied = TokenUsageDenied(TokenUsageDecision(
        allowed=False, reason="insufficient_tokens", error_code="INSUFFICIENT_TOKENS",
    ))
    provider = _FlakyProvider()
    guard = AsyncMock(side_effect=[None, denied, denied])
    writer = await _writer_with_guard(monkeypatch, provider, guard)

    with pytest.raises(TokenUsageDenied):
        await writer.ask("Write it.")

    assert provider.calls == 1


def _completion_json(text: str) -> dict:
    return {
        "id": "chatcmpl-retry",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-5-mini",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }


@pytest.mark.asyncio
async def test_a_dropped_provider_connection_is_retried_through_the_real_openai_client() -> None:
    requests: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            raise httpx2.ConnectError("Connection error.", request=request)
        return httpx2.Response(200, json=_completion_json("Recovered."))

    # The SDK's own retries are disabled so this proves the agent-level retry.
    model_config = llm_config_to_ag2_config(_openai_llm_config(max_retries=0)).copy(
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    agent = Agent("Designer", prompt="Design the contract.", config=model_config,
                  middleware=[RetryMiddleware(max_retries=2)])

    reply = await agent.ask("Design it.")

    assert reply.body == "Recovered."
    assert len(requests) == 2
    assert not any(body.get("stream") for body in requests)


_HIGH_DEMAND = {"error": {
    "code": 503, "status": "UNAVAILABLE",
    "message": "This model is currently experiencing high demand. Please try again later.",
}}


def _gemini_reply(text: str) -> dict:
    return {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1, "totalTokenCount": 4},
    }


def _gemini_agent(handler, **extra) -> Agent:
    model_config = llm_config_to_ag2_config({
        "config_list": [{"api_type": "google", "model": "gemini-3.8-flash", "api_key": "test-key"}],
        "timeout": 600,  # the workflow config default
        "http_client": httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        **extra,
    })
    return Agent("DesignDocsAgent", prompt="Design the app.", config=model_config,
                 middleware=[RetryMiddleware(max_retries=2)])


def _gemini_server(paths: list[str]):
    """Gemini as run 32 met it: a busy model fails each first attempt."""

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path.rsplit(":", 1)[-1])
        if paths[-1] == "streamGenerateContent":
            # Streamed: output starts, then the provider gives up mid-reply.
            partial = {"candidates": [{"content": {"role": "model", "parts": [{"text": "Partial design"}]}}]}
            body = f"data: {json.dumps(partial)}\r\n\r\ndata: {json.dumps(_HIGH_DEMAND)}\r\n\r\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())
        if len(paths) == 1:
            return httpx.Response(503, json=_HIGH_DEMAND)
        return httpx.Response(200, json=_gemini_reply("Recovered."))

    return handler


@pytest.mark.asyncio
async def test_gemini_high_demand_is_retried_through_the_real_gemini_client() -> None:
    paths: list[str] = []

    reply = await _gemini_agent(_gemini_server(paths)).ask("Design it.")

    assert reply.body == "Recovered."
    assert paths == ["generateContent", "generateContent"]


@pytest.mark.asyncio
async def test_a_streamed_reply_the_provider_abandons_cannot_be_retried() -> None:
    # Why streaming is off by default: once output was published, AG2 refuses
    # to repeat the call, and the stage fails as run 32 did.
    from google.genai.errors import ServerError

    paths: list[str] = []

    with pytest.raises(ServerError, match="UNAVAILABLE"):
        await _gemini_agent(_gemini_server(paths), streaming=True).ask("Design it.")

    assert paths == ["streamGenerateContent"]


def _checkpoint_agent(profile: dict) -> Agent:
    """The agent a refinement checkpoint runs for a flat model profile, built by the real runner."""
    from mozaiksai.core.adapters.ag2_agent_runner import AG2StructuredAgentRunner

    return AG2StructuredAgentRunner()._make_agent(
        agent_name="Classifier", system_prompt="Classify it.", llm_config=profile, middleware=[],
    )


@pytest.mark.parametrize("with_client", [False, True])
def test_a_call_that_does_not_stream_is_always_bounded(with_client) -> None:
    # A checkpoint profile names no timeout; the workflow config path passes 600.
    # Only Gemini uses a supplied http_client, so it cannot excuse another provider.
    profile = {"api_type": "openai", "model": "gpt-5-mini", "api_key": "test-key"}
    if with_client:
        profile["http_client"] = httpx.AsyncClient(timeout=47)
    agent = _checkpoint_agent(profile)
    assert (agent.config.streaming, agent.config.timeout) == (False, 600)
    # A streamed call keeps the provider's own default, as before.
    assert llm_config_to_ag2_config(_openai_llm_config(streaming=True)).timeout != 600


@pytest.mark.asyncio
async def test_a_caller_supplied_gemini_client_keeps_its_own_timeout() -> None:
    # SimpleLLMCapabilityService hands Gemini its own client and names no timeout.
    read_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        read_timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json=_gemini_reply("Done."))

    model_config = llm_config_to_ag2_config({
        "config_list": [{"api_type": "google", "model": "gemini-3.8-flash", "api_key": "test-key"}],
        "http_client": httpx.AsyncClient(timeout=47, transport=httpx.MockTransport(handler)),
    })

    reply = await Agent("Writer", prompt="Write it.", config=model_config).ask("Write it.")

    assert reply.body == "Done."
    assert read_timeouts == [47]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_client", [False, True])
async def test_anthropic_large_output_budget_reaches_the_provider_without_streaming(with_client) -> None:
    # Review of this change at 55b82d7c9, at 2fed2d2e7 for checkpoint profiles,
    # and at 42b9797af for a profile carrying an http_client: with streaming off
    # and no timeout, the Anthropic SDK refused a 32000-token budget before any
    # HTTP request.
    pytest.importorskip("anthropic")
    requests: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "msg_retry", "type": "message", "role": "assistant", "model": "claude-test",
            "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 3, "output_tokens": 1},
        })

    profile = {"api_type": "anthropic", "model": "claude-test", "api_key": "test-key", "max_tokens": 32000}
    if with_client:
        profile["http_client"] = httpx.AsyncClient(timeout=47)
    model_config = _checkpoint_agent(profile).config
    assert (model_config.streaming, model_config.timeout) == (False, 600)
    agent = Agent("Builder", prompt="Build it.", config=model_config.copy(
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ))

    reply = await agent.ask("Build it.")

    assert reply.body == "Done."
    assert [(body.get("stream"), body["max_tokens"]) for body in requests] == [(None, 32000)]


def test_every_gemini_config_carries_the_sdk_retry_policy() -> None:
    from mozaiksai.core.adapters.gemini_retry import RetryingGeminiConfig

    gemini = {"config_list": [{"api_type": "google", "model": "gemini-3.8-flash", "api_key": "test-key"}]}
    config = llm_config_to_ag2_config(gemini)

    assert isinstance(config, RetryingGeminiConfig)
    # Two re-sends, the budget AG2 gives OpenAI and Anthropic; 429 is never re-sent.
    assert config.retry_options.attempts == 3
    assert config.retry_options.http_status_codes == [408, 500, 502, 503, 504]
    assert llm_config_to_ag2_config({**gemini, "max_retries": 0}).retry_options.attempts == 1
    assert llm_config_to_ag2_config({**gemini, "max_retries": 3}).retry_options.attempts == 4
    entry_override = {"config_list": [{**gemini["config_list"][0], "max_retries": 1}], "max_retries": 4}
    assert llm_config_to_ag2_config(entry_override).retry_options.attempts == 2
    copied = config.copy(temperature=0.5)
    assert isinstance(copied, RetryingGeminiConfig) and copied.retry_options == config.retry_options


@pytest.mark.asyncio
async def test_sustained_gemini_high_demand_backs_off_inside_each_ag2_attempt() -> None:
    """Batch 7 run 92: three back-to-back sends all met the same spike."""
    import time
    from itertools import pairwise

    from google.genai import types
    from google.genai.errors import ServerError

    from mozaiksai.core.adapters.gemini_retry import RETRYABLE_HTTP_STATUSES, RetryingGeminiConfig

    sent: list[float] = []

    def busy(request: httpx.Request) -> httpx.Response:
        sent.append(time.monotonic())
        return httpx.Response(503, json=_HIGH_DEMAND)

    config = RetryingGeminiConfig(
        model="gemini-3.8-flash", api_key="test-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(busy)),
        retry_options=types.HttpRetryOptions(
            attempts=3, initial_delay=0.05, max_delay=1, exp_base=2, jitter=0,
            http_status_codes=list(RETRYABLE_HTTP_STATUSES),
        ),
    )
    agent = Agent("DesignDocsAgent", prompt="Design the app.", config=config,
                  middleware=[RetryMiddleware(max_retries=2)])

    with pytest.raises(ServerError, match="UNAVAILABLE"):
        await agent.ask("Design it.")

    # Three google-genai sends inside each of AG2's three attempts.
    assert len(sent) == 9
    gaps = [later - earlier for earlier, later in pairwise(sent)]
    for attempt in range(3):
        first_wait, second_wait = gaps[3 * attempt], gaps[3 * attempt + 1]
        assert first_wait >= 0.04 and second_wait >= 0.08


@pytest.mark.asyncio
async def test_a_backed_off_gemini_retry_keeps_the_callers_client_and_timeout() -> None:
    # The retry policy travels per request; the client's httpx client and timeout must survive it.
    read_timeouts: list[float] = []

    def busy_then_done(request: httpx.Request) -> httpx.Response:
        read_timeouts.append(request.extensions["timeout"]["read"])
        if len(read_timeouts) == 1:
            return httpx.Response(503, json=_HIGH_DEMAND)
        return httpx.Response(200, json=_gemini_reply("Done."))

    model_config = llm_config_to_ag2_config({
        "config_list": [{"api_type": "google", "model": "gemini-3.8-flash", "api_key": "test-key"}],
        "http_client": httpx.AsyncClient(timeout=47, transport=httpx.MockTransport(busy_then_done)),
    })

    # No RetryMiddleware: the second send can only be google-genai's.
    reply = await Agent("Writer", prompt="Write it.", config=model_config).ask("Write it.")

    assert reply.body == "Done."
    assert read_timeouts == [47, 47]
