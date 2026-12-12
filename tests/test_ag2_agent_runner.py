"""Tests for AG2StructuredAgentRunner.

Determinism requirements verified here
---------------------------------------
- retry_count is caller-controlled and passed exclusively to RetryMiddleware.
- schema_validation_retries is caller-controlled and passed exclusively to
  reply.content(retries=...).
- The two retry parameters are independently configurable and cover distinct
  failure layers (provider/execution vs schema validation).
- Retries are bounded; no unbounded loop is possible.
- Empty output raises regardless of retry configuration.
- Mozaiks Pydantic model_validate runs after AG2 content() resolution.
- Sensitive provider errors are not re-wrapped or re-exposed by the runner.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from ag2.middleware.builtin import RetryMiddleware
from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError

from mozaiksai.core.adapters.ag2_agent_runner import AG2StructuredAgentRunner
from mozaiksai.core.usage.context import AuxiliaryUsageContext

_USAGE_CONTEXT = AuxiliaryUsageContext(app_id="host", user_id="owner")


@pytest.mark.parametrize("options", [{}, {"api_type": "openai"}, {"config_list": [{"api_type": "google"}]}])
def test_auxiliary_missing_model_fails_before_provider_selection(options, monkeypatch):
    from mozaiksai.core.adapters import ag2_agent_runner

    monkeypatch.setattr(ag2_agent_runner, "resolve_configured_provider_key", lambda _: pytest.fail("Unexpected key lookup"))
    with pytest.raises(ValueError, match="nonempty model"):
        AG2StructuredAgentRunner()._make_agent(agent_name="fixture", system_prompt="s", llm_config=options, middleware=[])


@pytest.mark.parametrize("flat", [False, True])
def test_auxiliary_config_preserves_responses_api_and_provider_controls(monkeypatch, flat):
    from copy import deepcopy
    from types import SimpleNamespace

    from ag2.config import OpenAIResponsesConfig

    from mozaiksai.core.adapters import ag2_agent_runner

    monkeypatch.setattr(
        ag2_agent_runner, "Agent",
        lambda name, prompt, **kwargs: SimpleNamespace(**kwargs),
    )
    source = {
        "config_list": [{"model": "test-model", "api_key": "test"}],
        "use_responses_api": True, "streaming": False,
        "max_output_tokens": 128, "max_retries": 0, "timeout": 7,
    }
    if flat:
        source = {**source.pop("config_list")[0], **source}
    original = deepcopy(source)
    agent = AG2StructuredAgentRunner()._make_agent(
        agent_name="Agent", system_prompt="system", llm_config=source, middleware=[],
    )
    assert isinstance(agent.config, OpenAIResponsesConfig)
    assert agent.config.max_output_tokens == 128
    assert agent.config.max_retries == 0
    assert agent.config.timeout == 7
    assert agent.config.streaming is False
    assert source == original

# ---------------------------------------------------------------------------
# Shared response model
# ---------------------------------------------------------------------------

class _RunnerResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str


# ---------------------------------------------------------------------------
# Fake infrastructure
# ---------------------------------------------------------------------------

class _SchemaValidationError(Exception):
    """Simulates AG2's internal ValidationError raised by reply.content() when
    schema validation fails.  AG2 source (ag2==1.0.1, AgentReply.content):

        try:
            return await schema.validate(current.body, ...)
        except ValidationError as e:
            if attempt > max_retries:
                raise e
            current = await current.ask(...)

    This fake is raised by _FakeReply.content() to simulate that path.
    """


class _FakeReply:
    """Deterministic reply stand-in.

    ``outcomes`` is an ordered list of values to produce on successive
    validation attempts inside content().  Each entry is either a plain value
    to return or a _SchemaValidationError instance to raise.

    This mirrors AG2's actual retry loop in AgentReply.content():
    - attempt 1..max_retries: on ValidationError, continue to next outcome.
    - attempt max_retries+1: on ValidationError, raise immediately.

    content() records the ``retries`` kwarg it received so tests can assert
    the runner passed the correct value.
    """

    def __init__(self, *outcomes: Any) -> None:
        self._outcomes = list(outcomes)
        self.retries_received: int | None = None

    async def content(self, *, retries: int = 0) -> Any:
        self.retries_received = retries
        max_retries = max(retries, 0)
        attempt = 0
        for outcome in self._outcomes:
            attempt += 1
            if isinstance(outcome, _SchemaValidationError):
                if attempt > max_retries:
                    raise outcome
                # continue to next outcome (simulates AG2 ask() retry turn)
            else:
                return outcome
        # Should never be reached if outcomes are specified correctly in tests.
        raise AssertionError(  # pragma: no cover
            f"_FakeReply ran out of outcomes after {attempt} attempt(s)"
        )


class _OwnedHTTPClientProbe:
    _mozaiks_ag2_session_owned = True

    def __init__(self) -> None:
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_structured_runner_closes_owned_gemini_client_after_turn(outcome, monkeypatch):
    started = asyncio.Event()
    client = _OwnedHTTPClientProbe()

    class OneTurnAgent:
        config = SimpleNamespace(http_client=client)

        async def ask(self, *args: Any, **kwargs: Any) -> _FakeReply:
            started.set()
            if outcome == "failure":
                raise RuntimeError("expected provider failure")
            if outcome == "cancel":
                await asyncio.Event().wait()
            return _FakeReply(_RunnerResponse(status="complete"))

    runner = AG2StructuredAgentRunner()
    monkeypatch.setattr(runner, "_make_agent", lambda **kwargs: OneTurnAgent())
    call = {
        "agent_name": "OneTurn",
        "system_prompt": "test",
        "user_prompt": "run",
        "llm_config": None,
        "response_schema": _RunnerResponse,
        "usage_context": _USAGE_CONTEXT,
    }
    if outcome == "cancel":
        task = asyncio.create_task(runner.run(**call))
        await asyncio.wait_for(started.wait(), timeout=3.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome == "failure":
        with pytest.raises(RuntimeError, match="expected provider failure"):
            await runner.run(**call)
    else:
        assert await runner.run(**call) == _RunnerResponse(status="complete")

    assert client.close_calls == 1


class _FakeAgent:
    """Agent stand-in that returns a pre-configured _FakeReply on ask()."""

    def __init__(
        self,
        system_prompt: str,
        llm_config: dict[str, Any],
        reply: _FakeReply,
    ) -> None:
        self.system_prompt = system_prompt
        self.llm_config = llm_config
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    async def ask(self, user_prompt: str, **kwargs: Any) -> _FakeReply:
        self.calls.append({"user_prompt": user_prompt, **kwargs})
        return self.reply


def _make_runner(reply: _FakeReply) -> tuple[AG2StructuredAgentRunner, list[_FakeAgent]]:
    """Helper: build a runner whose factory captures the created agent."""
    created: list[_FakeAgent] = []

    def factory(system_prompt: str, llm_config: dict[str, Any], *, middleware: list) -> _FakeAgent:
        agent = _FakeAgent(system_prompt, llm_config, reply)
        agent.middleware = middleware
        created.append(agent)
        return agent

    return AG2StructuredAgentRunner(agent_factory=factory, stream_factory=lambda: "stream"), created


# ---------------------------------------------------------------------------
# Existing behaviour (preserved)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ag2_structured_agent_runner_calls_agent_with_schema_and_defaults() -> None:
    """Agent middleware is persistent; ask receives stream, schema, and observers."""
    reply = _FakeReply(_RunnerResponse(status="ok"))
    runner, created = _make_runner(reply)

    result = await runner.run(
        agent_name="ControlPlaneCheckpoint",
        system_prompt="system",
        user_prompt="user",
        llm_config={"model": "gpt-test", "temperature": 0.0},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
    )

    assert result == _RunnerResponse(status="ok")
    assert len(created) == 1
    assert created[0].system_prompt == "system"
    assert created[0].llm_config == {"model": "gpt-test", "temperature": 0.0}
    assert created[0].calls[0]["user_prompt"] == "user"
    assert created[0].calls[0]["stream"] == "stream"
    assert created[0].calls[0]["response_schema"] is _RunnerResponse
    assert "middleware" not in created[0].calls[0]
    assert len(created[0].middleware) == 3
    assert created[0].calls[0]["observers"]


@pytest.mark.asyncio
async def test_ag2_structured_agent_runner_validates_dict_result() -> None:
    """Dict returned by content() is validated into the Pydantic model."""
    reply = _FakeReply({"status": "ok"})
    runner, _ = _make_runner(reply)

    result = await runner.run(
        agent_name="ControlPlaneCheckpoint",
        system_prompt="system",
        user_prompt="user",
        llm_config={},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
    )

    assert result == _RunnerResponse(status="ok")


# ---------------------------------------------------------------------------
# Schema validation retry tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_valid_first_response_succeeds_without_retry() -> None:
    """A valid first response resolves immediately; no retry turn is triggered."""
    reply = _FakeReply(_RunnerResponse(status="first"))
    runner, _ = _make_runner(reply)

    result = await runner.run(
        agent_name="Agent",
        system_prompt="s",
        user_prompt="u",
        llm_config={},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
        schema_validation_retries=2,
    )

    assert result == _RunnerResponse(status="first")
    # content() was called once with the configured retries value
    assert reply.retries_received == 2


@pytest.mark.asyncio
async def test_schema_validation_retry_is_triggered_on_invalid_output() -> None:
    """Invalid first response triggers a retry; corrected second response succeeds."""
    error = _SchemaValidationError("model returned wrong schema")
    reply = _FakeReply(error, _RunnerResponse(status="corrected"))
    runner, _ = _make_runner(reply)

    result = await runner.run(
        agent_name="Agent",
        system_prompt="s",
        user_prompt="u",
        llm_config={},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
        schema_validation_retries=1,
    )

    assert result == _RunnerResponse(status="corrected")


@pytest.mark.asyncio
async def test_corrected_retry_output_succeeds() -> None:
    """Two consecutive invalid responses, then a valid one on the third attempt."""
    e1 = _SchemaValidationError("first failure")
    e2 = _SchemaValidationError("second failure")
    reply = _FakeReply(e1, e2, _RunnerResponse(status="third"))
    runner, _ = _make_runner(reply)

    result = await runner.run(
        agent_name="Agent",
        system_prompt="s",
        user_prompt="u",
        llm_config={},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
        schema_validation_retries=2,
    )

    assert result == _RunnerResponse(status="third")


@pytest.mark.asyncio
async def test_schema_validation_retries_stop_at_configured_limit() -> None:
    """Retries stop exactly at schema_validation_retries; the error propagates."""
    error = _SchemaValidationError("persistent schema error")
    # Two errors exceeds schema_validation_retries=1 (max 1 retry → 2 attempts).
    reply = _FakeReply(error, error)
    runner, _ = _make_runner(reply)

    with pytest.raises(_SchemaValidationError):
        await runner.run(
            agent_name="Agent",
            system_prompt="s",
            user_prompt="u",
            llm_config={},
            response_schema=_RunnerResponse,
            usage_context=_USAGE_CONTEXT,
            schema_validation_retries=1,
        )


@pytest.mark.asyncio
async def test_zero_schema_validation_retries_performs_no_correction_turn() -> None:
    """schema_validation_retries=0: first failure raises immediately, no retry turn."""
    error = _SchemaValidationError("immediate failure")
    reply = _FakeReply(error)
    runner, _ = _make_runner(reply)

    with pytest.raises(_SchemaValidationError):
        await runner.run(
            agent_name="Agent",
            system_prompt="s",
            user_prompt="u",
            llm_config={},
            response_schema=_RunnerResponse,
            usage_context=_USAGE_CONTEXT,
            schema_validation_retries=0,
        )

    # content() was called with retries=0
    assert reply.retries_received == 0


@pytest.mark.asyncio
async def test_empty_output_raises_regardless_of_retry_config() -> None:
    """None from content() raises ValueError even when retries are configured."""
    reply = _FakeReply(None)
    runner, _ = _make_runner(reply)

    with pytest.raises(ValueError, match="ControlPlaneCheckpoint returned an empty response"):
        await runner.run(
            agent_name="ControlPlaneCheckpoint",
            system_prompt="s",
            user_prompt="u",
            llm_config={},
            response_schema=_RunnerResponse,
            usage_context=_USAGE_CONTEXT,
            schema_validation_retries=3,
        )


@pytest.mark.asyncio
async def test_dict_result_validated_into_pydantic_model() -> None:
    """A raw dict returned by content() is coerced into the declared response model."""
    reply = _FakeReply({"status": "from_dict"})
    runner, _ = _make_runner(reply)

    result = await runner.run(
        agent_name="Agent",
        system_prompt="s",
        user_prompt="u",
        llm_config={},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
    )

    assert isinstance(result, _RunnerResponse)
    assert result.status == "from_dict"


@pytest.mark.asyncio
async def test_already_instantiated_model_passes_through() -> None:
    """A content() result that is already the target model type is returned as-is."""
    instance = _RunnerResponse(status="already_model")
    reply = _FakeReply(instance)
    runner, _ = _make_runner(reply)

    result = await runner.run(
        agent_name="Agent",
        system_prompt="s",
        user_prompt="u",
        llm_config={},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
    )

    assert result is instance


# ---------------------------------------------------------------------------
# Distinct responsibility tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_retry_middleware_and_content_retries_are_configured_separately() -> None:
    """RetryMiddleware receives retry_count; content() receives schema_validation_retries.

    Both parameters are caller-controlled integers.  They are independently
    configurable and cover distinct failure layers:
    - retry_count → RetryMiddleware → provider/execution failures
    - schema_validation_retries → reply.content(retries=...) → schema validation failures
    """
    reply = _FakeReply(_RunnerResponse(status="ok"))
    runner, created = _make_runner(reply)

    await runner.run(
        agent_name="Agent",
        system_prompt="s",
        user_prompt="u",
        llm_config={},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
        retry_count=3,
        schema_validation_retries=5,
    )

    # Verify RetryMiddleware received retry_count=3. It is outermost, so the
    # usage middleware (and its wallet preflight) runs inside every attempt.
    middleware_list = created[0].middleware
    assert len(middleware_list) == 3
    retry_mw = middleware_list[0]
    assert isinstance(retry_mw, RetryMiddleware)
    assert retry_mw._max_retries == 3  # noqa: SLF001
    assert not isinstance(middleware_list[1], RetryMiddleware)
    # Innermost, as on workflow agents: a refusal is classified before AG2 retries it.
    from mozaiksai.core.adapters.provider_refusal import ProviderRefusalMiddleware

    refusal_mw = middleware_list[2]
    assert refusal_mw.cls is ProviderRefusalMiddleware
    # An empty profile selects OpenAI, as llm_config_to_ag2_config does.
    assert {key: refusal_mw.options[key] for key in ("provider", "model", "agent_name")} == {
        "provider": "openai", "model": None, "agent_name": "Agent",
    }

    # Verify content() received schema_validation_retries=5
    assert reply.retries_received == 5


@pytest.mark.asyncio
async def test_schema_validation_retries_passed_correctly_with_default_retry_count() -> None:
    """Default retry_count=2 does not affect schema_validation_retries."""
    reply = _FakeReply(_RunnerResponse(status="ok"))
    runner, created = _make_runner(reply)

    await runner.run(
        agent_name="Agent",
        system_prompt="s",
        user_prompt="u",
        llm_config={},
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
        schema_validation_retries=4,
    )

    retry_mw = created[0].middleware[0]
    assert retry_mw._max_retries == 2  # default retry_count  # noqa: SLF001
    assert reply.retries_received == 4  # schema_validation_retries is independent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_name", "bad_value", "error_type"),
    [
        ("retry_count", -1, ValueError),
        ("retry_count", True, TypeError),
        ("retry_count", 11, ValueError),
        ("schema_validation_retries", -1, ValueError),
        ("schema_validation_retries", False, TypeError),
        ("schema_validation_retries", 11, ValueError),
    ],
)
async def test_retry_limits_reject_invalid_values(
    field_name: str,
    bad_value: Any,
    error_type: type[Exception],
) -> None:
    """Retry knobs reject negative, boolean, and excessive values before AG2 calls."""
    reply = _FakeReply(_RunnerResponse(status="ok"))
    runner, created = _make_runner(reply)
    kwargs = {
        "agent_name": "Agent",
        "system_prompt": "s",
        "user_prompt": "u",
        "llm_config": {},
        "response_schema": _RunnerResponse,
        "usage_context": _USAGE_CONTEXT,
        field_name: bad_value,
    }

    with pytest.raises(error_type):
        await runner.run(**kwargs)

    assert created == []


@pytest.mark.asyncio
async def test_no_retry_becomes_unbounded() -> None:
    """Retries are bounded: schema_validation_retries=N yields at most N+1 total attempts."""
    n = 2
    errors = [_SchemaValidationError(f"fail {i}") for i in range(n + 1)]
    # n+1 errors with retries=n → the (n+1)th attempt exceeds max_retries → raises
    reply = _FakeReply(*errors)
    runner, _ = _make_runner(reply)

    with pytest.raises(_SchemaValidationError):
        await runner.run(
            agent_name="Agent",
            system_prompt="s",
            user_prompt="u",
            llm_config={},
            response_schema=_RunnerResponse,
            usage_context=_USAGE_CONTEXT,
            schema_validation_retries=n,
        )

    # Exactly n+1 validation attempts were made before raising
    # (Verified indirectly: if it were unbounded, _FakeReply.content() would
    # have raised AssertionError from exhausting outcomes, not _SchemaValidationError.)


@pytest.mark.asyncio
async def test_provider_error_not_exposed_through_schema_validation_path() -> None:
    """Schema validation errors from content() propagate directly without wrapping.

    The runner does not inspect, log, or re-raise provider error internals.
    Callers receive the exact exception type that AG2's content() raises on
    exhausted validation retries — no additional wrapping that could leak
    sensitive prompt or provider details.
    """
    original_error = _SchemaValidationError("schema parse failure")
    reply = _FakeReply(original_error)
    runner, _ = _make_runner(reply)

    with pytest.raises(_SchemaValidationError) as exc_info:
        await runner.run(
            agent_name="Agent",
            system_prompt="s",
            user_prompt="u",
            llm_config={},
            response_schema=_RunnerResponse,
            usage_context=_USAGE_CONTEXT,
            schema_validation_retries=0,
        )

    # The raised exception is the original, unwrapped object.
    assert exc_info.value is original_error


@pytest.mark.asyncio
async def test_invalid_dict_result_raises_pydantic_validation_error() -> None:
    """A dict that fails Pydantic model_validate raises PydanticValidationError.

    Mozaiks Pydantic validation runs after AG2 content() and enforces the
    strict schema (extra='forbid').  This confirms Mozaiks remains the final
    canonical validator even after AG2 accepts the output.
    """
    reply = _FakeReply({"status": "ok", "unexpected_field": "bad"})
    runner, _ = _make_runner(reply)

    with pytest.raises(PydanticValidationError):
        await runner.run(
            agent_name="Agent",
            system_prompt="s",
            user_prompt="u",
            llm_config={},
            response_schema=_RunnerResponse,
            usage_context=_USAGE_CONTEXT,
        )



@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [None, "provider", "model"])
@pytest.mark.parametrize("capability", ["scope", "coding"])
async def test_saved_model_preserves_only_matching_profile_limits(mismatch, capability, monkeypatch):
    from pathlib import Path

    from mozaiksai.control_plane.config import ControlPlaneConfig, load_control_plane_config_yaml

    app_root = Path(__file__).resolve().parents[1] / "factory_app" / "app"
    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_MODEL", "gpt-5-mini")
    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API", "false")
    raw = load_control_plane_config_yaml(app_root)
    profile = raw["llm_profiles"][raw[capability]["llm_profile"]]
    profile["llm_config"] = {
        "api_type": "google" if mismatch == "provider" else "openai",
        "model": "gpt-4.1-nano" if mismatch == "model" else "gpt-5-mini",
        "base_url": "https://provider.invalid/v1",
        "max_completion_tokens": 128,
        "max_retries": 0,
        "retry_count": 0,
        "schema_validation_retries": 0,
    }
    options = ControlPlaneConfig.model_validate(raw).for_refinement_model("openai").resolve_capability_llm_config(capability)
    assert options.pop("use_responses_api") is False
    if mismatch is None:
        assert options == profile["llm_config"]
    else:
        assert options == {"api_type": "openai", "model": "gpt-5-mini"}

    reply = _FakeReply(_RunnerResponse(status="ok"))
    runner, created = _make_runner(reply)
    await runner.run(
        agent_name="Agent",
        system_prompt="System",
        user_prompt="Request",
        llm_config=options,
        response_schema=_RunnerResponse,
        usage_context=_USAGE_CONTEXT,
    )
    expected_retries = 0 if mismatch is None else 2
    assert created[0].middleware[0]._max_retries == expected_retries  # noqa: SLF001
    assert reply.retries_received == expected_retries



@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile_model", "version", "expected"),
    [
        ("gemini-flash-latest", "v1", "v1"),
        ("gemini-flash-latest", None, "v1beta"),
        ("models/gemini-flash-latest", None, "v1beta"),
    ],
)
async def test_saved_gemini_model_preserves_matching_profile_endpoint_and_limits(
    monkeypatch, profile_model, version, expected,
):
    from pathlib import Path

    import httpx
    from ag2 import Agent

    from mozaiksai.control_plane.config import ControlPlaneConfig, load_control_plane_config_yaml
    from mozaiksai.core.adapters.llm_fallback import (
        close_ag2_session_http_client,
        llm_config_to_ag2_config,
    )

    monkeypatch.setenv("MOZAIKS_STUDIO_GEMINI_MODEL", "gemini-flash-latest")
    monkeypatch.delenv("GOOGLE_GENAI_API_VERSION", raising=False)
    raw = load_control_plane_config_yaml(Path(__file__).resolve().parents[1] / "factory_app" / "app")
    profile = raw["llm_profiles"][raw["coding"]["llm_profile"]]["llm_config"]
    profile.update(
        model=profile_model, max_output_tokens=256, thinking_level="low",
        retry_count=0, schema_validation_retries=0,
    )
    if version is not None:
        profile["api_version"] = version
    options = ControlPlaneConfig.model_validate(raw).for_refinement_model("gemini").resolve_capability_llm_config("coding")
    assert options == {**profile, "model": "gemini-flash-latest"}

    paths = []

    def respond(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": "Done"}]}, "finishReason": "STOP"}],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        typed = llm_config_to_ag2_config({"config_list": [{**options, "api_key": "test-key"}], "http_client": client})
        try:
            assert (typed.max_output_tokens, typed.thinking_level, typed.automatic_continuation) == (256, "low", False)
            await Agent("fixture", config=typed).ask("Reply once")
        finally:
            await close_ag2_session_http_client(typed.http_client)
    assert paths == [f"/{expected}/models/gemini-flash-latest:generateContent"]


@pytest.mark.parametrize("profile_responses", [True, False])
def test_responses_model_keeps_bounds_only_from_matching_protocol(profile_responses, monkeypatch):
    from pathlib import Path

    from mozaiksai.control_plane.config import ControlPlaneConfig, load_control_plane_config_yaml

    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API", "true")
    app_root = Path(__file__).resolve().parents[1] / "factory_app" / "app"
    raw = load_control_plane_config_yaml(app_root)
    transport = {
        "base_url": "https://provider.invalid/v1",
        "max_output_tokens": 128,
        "store": False,
        "max_retries": 0,
    }
    raw["llm_profiles"][raw["scope"]["llm_profile"]]["llm_config"] = {
        "api_type": "openai", "model": "gpt-6-luna", "use_responses_api": profile_responses,
        **transport, "max_completion_tokens": 256,
    }
    options = ControlPlaneConfig.model_validate(raw).for_refinement_model("openai").resolve_capability_llm_config("scope")
    assert options["use_responses_api"] is True
    assert "max_completion_tokens" not in options
    assert {key: options[key] for key in transport if key in options} == (transport if profile_responses else {})
