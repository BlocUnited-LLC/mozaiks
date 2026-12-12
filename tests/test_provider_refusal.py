"""A model provider's refusal is reported plainly and is not retried as a task.

Live batch run 56 (mozaiks#1198): the operator's Gemini prepaid credits ran
out. Each AppGenerator task was attempted four times, three provider calls an
attempt, and recorded only ``internal_error``; the run then failed with the
provider's raw response, naming the provider and its console, as the reason
shown to the user.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any

import httpx
import openai
import pytest
from ag2 import Agent
from ag2.events import ModelMessage, ModelResponse
from ag2.middleware import RetryMiddleware
from google.genai.errors import ClientError, ServerError

from mozaiksai.core.adapters.ag2_network_runner import (
    AG2NetworkRunner,
    AG2NetworkRunnerRequest,
    _turn_failure_error,
    _TurnFailureListener,
)
from mozaiksai.core.adapters.ag2_task_batch_runner import (
    AG2TaskBatchRunner,
    AG2TaskBatchRunnerResult,
)
from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
from mozaiksai.core.adapters.provider_refusal import (
    ModelProviderRefused,
    ProviderQuota,
    ProviderRefusalMiddleware,
    build_provider_refusal_middleware,
    classify_provider_refusal,
    refusal_in,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.usage import provider_alerts
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge

# The body Gemini returned in run 56, byte for byte apart from the trailing link.
_DEPLETED = {"error": {
    "code": 402,
    "status": "RESOURCE_EXHAUSTED",
    "message": (
        "Your prepayment credits are depleted. Please go to AI Studio at https://ai.studio/projects "
        "to manage your project and billing."
    ),
}}
_BILLING = ModelProviderRefused("billing", 402).message


class _RecordingLedger:
    """Stands in for the operator alert ledger, so no test writes to MongoDB.

    Every success asks to close; ``hold`` keeps the database from answering.
    """

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []
        self.hold: asyncio.Event | None = None

    def note_refusal(self, **kwargs: Any) -> int:
        return 1

    async def record(self, refusal: ModelProviderRefused, *, now: Any, stamp: int, **kwargs: Any) -> bool:
        if self.hold is not None:
            await self.hold.wait()
        self.records.append({"kind": refusal.kind, "provider": refusal.provider, "model": refusal.model, **kwargs})
        return False

    def begin_close(self, **scope: Any) -> dict[str, Any]:
        return scope

    async def close(self, claim: dict[str, Any]) -> None:
        if self.hold is not None:
            await self.hold.wait()
        self.closed.append(claim)


@pytest.fixture(autouse=True)
def alert_ledger(monkeypatch) -> _RecordingLedger:
    ledger = _RecordingLedger()
    monkeypatch.setattr(provider_alerts, "_global_ledger", ledger)
    return ledger


def _gemini_error(status: int) -> Exception:
    body = _DEPLETED if status == 402 else {"error": {"code": status, "status": "X", "message": "provider text"}}
    return (ClientError if status < 500 else ServerError)(status, body)


def _openai_error(cls: type[openai.APIStatusError], status: int, code: str | None) -> Exception:
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.example.test/v1/chat/completions"))
    return cls("provider text", response=response, body={"code": code})


@pytest.mark.parametrize(
    ("status", "kind"),
    [(401, "credentials"), (402, "billing"), (403, "permission"), (404, "model_unavailable")],
)
def test_gemini_refusals_of_the_account_or_model_are_classified(status: int, kind: str) -> None:
    refusal = classify_provider_refusal(_gemini_error(status))

    assert refusal is not None
    assert (refusal.kind, refusal.status) == (kind, status)


def test_openai_quota_exhaustion_is_a_billing_refusal_but_its_rate_limit_is_not() -> None:
    exhausted = classify_provider_refusal(_openai_error(openai.RateLimitError, 429, "insufficient_quota"))
    rejected_key = classify_provider_refusal(_openai_error(openai.AuthenticationError, 401, "invalid_api_key"))

    assert exhausted is not None and exhausted.kind == "billing"
    assert rejected_key is not None and rejected_key.kind == "credentials"
    assert classify_provider_refusal(_openai_error(openai.RateLimitError, 429, "rate_limit_exceeded")) is None


def _gemini_400(message: str, *details: dict) -> ClientError:
    return ClientError(400, {"error": {
        "code": 400, "status": "INVALID_ARGUMENT", "message": message, "details": list(details),
    }})


def test_a_gemini_key_it_does_not_recognise_is_a_credentials_refusal_but_a_bad_request_is_not() -> None:
    # Gemini answers an invalid key with 400, not 401; this is its live body.
    invalid_key = _gemini_400(
        "API key not valid. Please pass a valid API key.",
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID",
         "domain": "googleapis.com", "metadata": {"service": "generativelanguage.googleapis.com"}},
        {"@type": "type.googleapis.com/google.rpc.LocalizedMessage", "locale": "en-US",
         "message": "API key not valid. Please pass a valid API key."},
    )
    # Run 11's rejected response schema: the request, not the account, was wrong.
    bad_request = _gemini_400("The specified schema produces a constraint that has too many states for serving.")
    other_reason = _gemini_400(
        "Request contains an invalid argument.",
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "INVALID_ARGUMENT"},
    )

    refusal = classify_provider_refusal(invalid_key)
    assert refusal is not None and (refusal.kind, refusal.status) == ("credentials", 400)
    assert classify_provider_refusal(bad_request) is None
    assert classify_provider_refusal(other_reason) is None


@pytest.mark.parametrize(
    "exc",
    [
        _gemini_error(429),
        _gemini_error(500),
        _gemini_error(503),
        _openai_error(openai.InternalServerError, 500, None),
        ConnectionError("Connection error."),
        TimeoutError(),
        ValueError("structured output did not parse"),
    ],
    ids=["gemini-429", "gemini-500", "gemini-503", "openai-500", "connection", "timeout", "value"],
)
def test_failures_that_recover_or_are_not_the_providers_are_not_refusals(exc: Exception) -> None:
    assert classify_provider_refusal(exc) is None


def test_a_refusal_raised_from_is_found_but_one_merely_in_flight_is_not() -> None:
    try:
        raise RuntimeError("wrapped by a client") from _gemini_error(402)
    except RuntimeError as wrapped:
        explicit = wrapped
    try:
        try:
            raise _gemini_error(402)
        except ClientError:
            raise ValueError("an unrelated failure while handling it") from None
    except ValueError as unrelated:
        suppressed = unrelated
    try:
        try:
            raise _gemini_error(402)
        except ClientError:
            raise ValueError("an unrelated failure while handling it")  # noqa: B904
    except ValueError as unrelated:
        implicit = unrelated

    found = classify_provider_refusal(explicit)
    assert found is not None and found.kind == "billing"
    assert classify_provider_refusal(suppressed) is None
    assert classify_provider_refusal(implicit) is None


def test_the_refusal_names_neither_the_provider_nor_its_console() -> None:
    refusal = classify_provider_refusal(_gemini_error(402), provider="google", model="gemini-3.8-flash")

    assert refusal is not None
    assert (refusal.provider, refusal.model) == ("google", "gemini-3.8-flash")
    assert str(refusal) == refusal.message == _BILLING
    assert "The administrator has been alerted" in str(refusal)
    for leak in ("AI Studio", "ai.studio", "prepayment", "RESOURCE_EXHAUSTED", "402", "Gemini", "Google", "gemini"):
        assert leak not in str(refusal)


def test_a_refusal_wrapped_by_a_caller_is_still_recognised() -> None:
    refusal = ModelProviderRefused("billing", 402)
    try:
        try:
            raise refusal
        except ModelProviderRefused:
            raise RuntimeError("the turn failed")  # noqa: B904
    except RuntimeError as wrapped:
        assert refusal_in(wrapped) is refusal
    assert refusal_in(RuntimeError("the turn failed")) is None


# --- the real Gemini client -------------------------------------------------


def _gemini_reply(text: str) -> dict:
    return {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1, "totalTokenCount": 4},
    }


def _gemini_agent(name: str, handler, **extra: Any) -> Agent:
    """The workflow factory's order: retry outside, refusal innermost by the client."""
    model_config = llm_config_to_ag2_config({
        "config_list": [{"api_type": "google", "model": "gemini-3.8-flash", "api_key": "test-key"}],
        "timeout": 600,
        "http_client": httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        **extra,
    })
    refusal_middleware = build_provider_refusal_middleware(
        provider="google", model="gemini-3.8-flash", agent_name=name,
        workflow_name="AppGenerator", context_variables={"app_id": "app-1"},
    )
    return Agent(name, prompt="Register the app.", config=model_config,
                 middleware=[RetryMiddleware(max_retries=2), refusal_middleware])


def _spent_credits(calls: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit(":", 1)[-1])
        return httpx.Response(402, json=_DEPLETED)

    return handler


@pytest.mark.asyncio
async def test_spent_gemini_credits_reach_the_caller_as_a_refusal_through_the_real_client(alert_ledger) -> None:
    calls: list[str] = []

    with pytest.raises(ModelProviderRefused) as caught:
        await _gemini_agent("AdminRegistryAgent", _spent_credits(calls)).ask("Register it.")

    assert caught.value.kind == "billing"
    assert isinstance(caught.value.__cause__, ClientError)
    # AG2-WP-017: AG2's RetryMiddleware retries every exception type, so each
    # task attempt still makes three refused calls; the task makes one attempt.
    assert calls == ["generateContent"] * 3
    # The operator hears which provider, model, app and agent: once per refused call.
    await provider_alerts.drain_provider_alerts()
    assert alert_ledger.records == [{
        "kind": "billing", "provider": "google", "model": "gemini-3.8-flash", "app_id": "app-1",
        "agent_name": "AdminRegistryAgent", "workflow_name": "AppGenerator",
    }] * 3
    assert alert_ledger.closed == []


@pytest.mark.asyncio
async def test_a_successful_call_closes_the_operator_alert(alert_ledger) -> None:
    reply = await _gemini_agent("DesignDocsAgent", lambda request: httpx.Response(200, json=_gemini_reply("Done."))).ask("Go.")
    await provider_alerts.drain_provider_alerts()

    assert reply.body == "Done."
    assert alert_ledger.records == []
    assert alert_ledger.closed == [{"app_id": "app-1", "provider": "google", "model": "gemini-3.8-flash"}]


@pytest.mark.asyncio
async def test_an_unanswering_alert_database_delays_neither_a_refusal_nor_a_success(alert_ledger) -> None:
    alert_ledger.hold = asyncio.Event()

    with pytest.raises(ModelProviderRefused):
        await asyncio.wait_for(_gemini_agent("AdminRegistryAgent", _spent_credits([])).ask("Register it."), timeout=5)
    reply = await asyncio.wait_for(
        _gemini_agent("DesignDocsAgent", lambda request: httpx.Response(200, json=_gemini_reply("Done."))).ask("Go."),
        timeout=5,
    )

    assert reply.body == "Done."
    assert (alert_ledger.records, alert_ledger.closed) == ([], [])
    alert_ledger.hold.set()
    await provider_alerts.drain_provider_alerts()
    assert len(alert_ledger.records) == 3 and len(alert_ledger.closed) == 1


@pytest.mark.asyncio
async def test_a_failing_report_never_replaces_the_refusal(monkeypatch) -> None:
    def broken_report(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the alert path broke")

    monkeypatch.setattr(provider_alerts, "report_provider_refusal", broken_report)

    with pytest.raises(ModelProviderRefused):
        await _gemini_agent("AdminRegistryAgent", _spent_credits([])).ask("Register it.")


@pytest.mark.asyncio
async def test_a_busy_gemini_model_is_still_retried_and_recovers() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit(":", 1)[-1])
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "busy"}})
        return httpx.Response(200, json=_gemini_reply("Recovered."))

    reply = await _gemini_agent("DesignDocsAgent", handler).ask("Design it.")

    assert reply.body == "Recovered."
    assert len(calls) == 2


@pytest.mark.anyio
async def test_a_refused_turn_fails_the_run_in_the_refusals_own_words() -> None:
    """Run 56's ending: the next workflow turn met the same refusal."""
    calls: list[str] = []
    agent = _gemini_agent("AdminRegistryAgent", _spent_credits(calls))
    agent._mozaiks_context_bridge = ContextVariablesBridge({})  # type: ignore[attr-defined]

    result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
        workflow_name="RefusalSmoke",
        chat_id="chat-1",
        app_id="app-1",
        agents={"AdminRegistryAgent": agent},
        transition_rules=[{"source_agent": "AdminRegistryAgent", "target_agent": "terminate",
                           "transition_type": "after_turn"}],
        initial_agent_name="AdminRegistryAgent",
        initial_message="Register the app.",
        idle_timeout_seconds=10.0,
    ))

    assert result.status is RunStatus.FAILED
    assert result.error == _BILLING
    assert calls


@pytest.mark.asyncio
async def test_any_other_turn_failure_still_names_its_agent() -> None:
    listener = _TurnFailureListener()
    await listener.on_turn_failed("channel", "agent-id", "envelope", RuntimeError("planned agent failure"))

    failure = await listener.wait_for_failure("channel")

    assert _turn_failure_error(failure, "PlannerAgent") == "AG2 turn failed for PlannerAgent: planned agent failure"


# --- workflow agents ----------------------------------------------------------


class _RefusingProvider:
    model = "offline-refusal"
    provider = "google"

    def __init__(self) -> None:
        self.calls = 0

    def copy(self):
        return self

    def create(self):
        async def client(events, context, *, tools, response_schema, serializer):
            self.calls += 1
            raise _gemini_error(402)

        return client


class _AnsweringProvider(_RefusingProvider):
    def create(self):
        async def client(events, context, *, tools, response_schema, serializer):
            self.calls += 1
            return ModelResponse(ModelMessage("Done."))

        return client


@pytest.mark.asyncio
async def test_every_workflow_agent_reports_a_refusal_from_innermost(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from tests.test_workflow_provider_retry import _writer_with_guard

    provider = _RefusingProvider()
    guard = AsyncMock()
    writer = await _writer_with_guard(monkeypatch, provider, guard)

    with pytest.raises(ModelProviderRefused):
        await writer.ask("Write it.")

    assert provider.calls == 3
    assert guard.await_count == 3
    # Innermost: nothing between it and the provider client can raise.
    refusal_middleware = writer.middleware[-1].middleware
    assert refusal_middleware.cls is ProviderRefusalMiddleware
    # The factory tells it what the operator needs to hear.
    options = dict(refusal_middleware.options)
    assert (options["provider"], options["model"], options["agent_name"], options["workflow_name"]) == (
        "openai", "offline-refusal", "Writer", "RetryFlow",
    )


@pytest.mark.asyncio
async def test_a_wallet_denial_is_not_mistaken_for_a_provider_refusal(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from mozaiksai.core.tokens.guard import TokenUsageDecision, TokenUsageDenied
    from tests.test_workflow_provider_retry import _writer_with_guard

    denied = TokenUsageDenied(TokenUsageDecision(
        allowed=False, reason="insufficient_tokens", error_code="INSUFFICIENT_TOKENS",
    ))
    denied.status_code = 402  # type: ignore[attr-defined]  # as if it spoke HTTP
    provider = _AnsweringProvider()
    writer = await _writer_with_guard(monkeypatch, provider, AsyncMock(side_effect=denied))

    with pytest.raises(TokenUsageDenied):
        await writer.ask("Write it.")

    assert provider.calls == 0


# --- task batches -----------------------------------------------------------


class _RefusedWorker(Agent):
    def __init__(self) -> None:
        super().__init__("WorkerAgent", prompt="deterministic test worker")

    async def ask(self, *msg: Any, **kwargs: Any):  # type: ignore[override]
        try:
            raise _gemini_error(402)
        except ClientError as exc:
            raise ModelProviderRefused("billing", 402) from exc


@pytest.mark.asyncio
async def test_a_refused_task_worker_closes_as_provider_refused() -> None:
    from tests.test_task_batch_contracts import _runner_request

    result = await AG2TaskBatchRunner().run(_runner_request(_RefusedWorker()))

    assert result.status is RunStatus.FAILED
    assert result.close_reason == "provider_refused"
    assert result.error == _BILLING


async def _batch_attempts(monkeypatch, close_reason: str) -> tuple[Counter, dict]:
    from mozaiksai.core.workflow import task_batches as tb
    from tests.test_task_batch_recovery import _config, _context, _execute

    config, context, counts = _config(), _context(), Counter()
    config.batches[0].recovery = None

    async def run(self, request):
        counts[request.task_id] += 1
        if request.task_id == "models":
            return AG2TaskBatchRunnerResult(status=RunStatus.FAILED, close_reason=close_reason, error=_BILLING)
        task = request.context_variables["current_task"]
        files = [{"filename": path, "content": "{}"} for path in task["owned_paths"]]
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output={"code_files": files})

    monkeypatch.setattr(tb.AG2TaskBatchRunner, "run", run)
    await _execute(context, config, [])
    return counts, context


@pytest.mark.asyncio
async def test_a_refused_task_is_not_attempted_again(monkeypatch) -> None:
    retried, _ = await _batch_attempts(monkeypatch, "worker_failed")
    refused, context = await _batch_attempts(monkeypatch, "provider_refused")

    assert retried["models"] > 1
    assert refused["models"] == 1
    failure = context["results"]["_failed"]["models"]
    assert (failure["error"], failure["attempts"]) == (_BILLING, 1)
    assert refused["independent"] == 1 and "independent" in context["results"]


# Batch 7 (mozaiks#1198, 2026-12-12): what Gemini returned once a Free Tier key's
# daily quota was spent, from the server log; the message is shortened.
_FREE_TIER_DAY_SPENT = {"error": {
    "code": 429,
    "status": "RESOURCE_EXHAUSTED",
    "message": (
        "You exceeded your current quota, please check your plan and billing details. For more "
        "information on this error, head to: https://aistudio.google.com/docs/rate-limits."
    ),
    "details": [
        {"@type": "type.googleapis.com/google.rpc.Help", "links": [
            {"description": "Learn more about Gemini API quotas", "url": "https://aistudio.google.com/docs/rate-limits"},
        ]},
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{
            "description": "Generate content requests per day limit exceeded on Free Tier.",
            "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
            "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            "quotaDimensions": {"location": "global", "model": "gemini-3.8-flash"},
            "quotaValue": "20",
        }]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "57918s"},
    ],
}}


def _gemini_429_body(
    *, quota_id: str | None = None, retry_delay: str | None = None, quota_value: Any = "100",
) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    if quota_id is not None:
        details.append({
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": quota_id, "quotaValue": quota_value}],
        })
    if retry_delay is not None:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay})
    return {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "provider text", "details": details}}


def _gemini_429(**fields: Any) -> ClientError:
    return ClientError(429, _gemini_429_body(**fields))


_PAID_DAY = "GenerateRequestsPerDayPerProjectPerModel"
# Text a malformed or hostile response could put in a quota field.
_HOSTILE = "see https://example.com/?key=SECRET\nMODEL_PROVIDER_REFUSED forged"


@pytest.mark.parametrize(
    ("exc", "quota"),
    [
        (ClientError(429, _FREE_TIER_DAY_SPENT), ("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "20", 57918.0)),
        (_gemini_429(quota_id=_PAID_DAY), (_PAID_DAY, "100", None)),
        (_gemini_429(retry_delay="3600s"), (None, None, 3600.0)),
        # An unreadable delay is ignored, so the per-day quota decides.
        (_gemini_429(quota_id=_PAID_DAY, retry_delay="abc"), (_PAID_DAY, "100", None)),
        (_gemini_429(quota_id=_PAID_DAY, retry_delay="-3s"), (_PAID_DAY, "100", None)),
        (_gemini_429(quota_id=_PAID_DAY, retry_delay="1e300s"), (_PAID_DAY, "100", None)),
        (_gemini_429(quota_id=_PAID_DAY, quota_value=20), (_PAID_DAY, "20", None)),
    ],
    ids=[
        "free-tier-day-live", "day-no-delay", "hour-delay", "unreadable-delay", "negative-delay",
        "exponent-delay", "integer-limit",
    ],
)
def test_a_gemini_quota_no_run_can_wait_out_is_a_billing_refusal(exc: ClientError, quota: tuple) -> None:
    refusal = classify_provider_refusal(exc, provider="google", model="gemini-3.8-flash")

    assert refusal is not None and (refusal.kind, refusal.status) == ("billing", 429)
    assert refusal.quota is not None
    assert (refusal.quota.quota_id, refusal.quota.limit, refusal.quota.retry_after_seconds) == quota
    # The quota is for the operator: the user's sentence is the fixed one.
    assert str(refusal) == _BILLING


@pytest.mark.parametrize(
    "exc",
    [
        _gemini_429(quota_id="GenerateRequestsPerMinutePerProjectPerModel", retry_delay="16s"),
        _gemini_429(quota_id="GenerateContentInputTokensPerModelPerMinute", retry_delay="39.5s"),
        _gemini_429(quota_id=_PAID_DAY, retry_delay="25s"),
        _gemini_429(retry_delay="3599.5s"),
        _gemini_429(quota_id="GenerateRequestsPerMinutePerProjectPerModel"),
        _gemini_429(),
        # A malformed field decides nothing: these are not known to be per-day.
        _gemini_429(quota_id=_PAID_DAY + " " + _HOSTILE),
        _gemini_429(quota_id=_PAID_DAY + "\n"),
        _gemini_429(retry_delay="1e300s"),
        _gemini_429(retry_delay="3600s\n"),
    ],
    ids=[
        "minute-requests", "minute-tokens", "day-quota-about-to-reset", "under-an-hour", "minute-no-delay", "bare",
        "malformed-day-id", "day-id-with-newline", "exponent-delay", "delay-with-newline",
    ],
)
def test_a_gemini_rate_limit_that_resets_within_a_run_is_not_a_refusal(exc: ClientError) -> None:
    assert classify_provider_refusal(exc) is None


@pytest.mark.parametrize(
    ("exc", "quota", "sentence"),
    [
        (
            _gemini_429(quota_id=_PAID_DAY, quota_value=_HOSTILE, retry_delay="3600s"),
            (_PAID_DAY, None, 3600.0), f"Quota {_PAID_DAY} is spent; it resets in about 1 h.",
        ),
        (
            _gemini_429(quota_id=_PAID_DAY, quota_value="２０"),
            (_PAID_DAY, None, None), f"Quota {_PAID_DAY} is spent.",
        ),
        (_gemini_429(quota_id=_PAID_DAY, quota_value=-1), (_PAID_DAY, None, None), f"Quota {_PAID_DAY} is spent."),
        (
            _gemini_429(quota_id=_HOSTILE, retry_delay="57918s"),
            (None, "100", 57918.0), "The provider's quota (limit 100) is spent; it resets in about 16 h.",
        ),
        (
            _gemini_429(quota_id="PerDay" + "x" * 123, retry_delay="3600s"),
            (None, "100", 3600.0), "The provider's quota (limit 100) is spent; it resets in about 1 h.",
        ),
    ],
    ids=["hostile-limit", "fullwidth-digit-limit", "negative-limit", "hostile-id", "overlong-id"],
)
def test_a_spent_quota_names_only_a_well_formed_quota_id_and_limit(
    exc: ClientError, quota: tuple, sentence: str,
) -> None:
    refusal = classify_provider_refusal(exc, provider="google", model="gemini-3.8-flash")

    assert refusal is not None and refusal.kind == "billing" and refusal.quota is not None
    assert (refusal.quota.quota_id, refusal.quota.limit, refusal.quota.retry_after_seconds) == quota
    notice = provider_alerts.operator_notice(refusal, agent_name="ValueInterviewAgent")
    assert sentence in notice
    for text in ("example.com", "SECRET", "forged", "\n", "２"):
        assert text not in notice


def test_a_provider_quota_keeps_no_field_it_cannot_vouch_for() -> None:
    dropped = ProviderQuota(quota_id=_HOSTILE, limit=_HOSTILE, retry_after_seconds=float("nan"))
    assert (dropped.quota_id, dropped.limit, dropped.retry_after_seconds) == (None, None, None)
    for delay in (float("inf"), -1.0, 1e12, True, "3600"):
        assert ProviderQuota(retry_after_seconds=delay).retry_after_seconds is None  # type: ignore[arg-type]

    kept = ProviderQuota(quota_id=_PAID_DAY, limit="20", retry_after_seconds=57918)
    assert (kept.quota_id, kept.limit, kept.retry_after_seconds) == (_PAID_DAY, "20", 57918.0)


@pytest.mark.asyncio
async def test_a_spent_gemini_daily_quota_reaches_the_caller_as_a_refusal_through_the_real_client(
    alert_ledger, caplog,
) -> None:
    calls: list[str] = []

    def spent_day(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit(":", 1)[-1])
        return httpx.Response(429, json=_FREE_TIER_DAY_SPENT)

    with caplog.at_level(logging.INFO), pytest.raises(ModelProviderRefused) as caught:
        # google-genai never backs off from a 429, so this is quick.
        await asyncio.wait_for(_gemini_agent("ValueInterviewAgent", spent_day).ask("Interview."), timeout=10)

    assert (caught.value.kind, caught.value.status) == ("billing", 429)
    assert str(caught.value) == _BILLING
    # Only AG2's three attempts reach Gemini (AG2-WP-017).
    assert calls == ["generateContent"] * 3
    refused = [record.getMessage() for record in caplog.records if record.getMessage().startswith("MODEL_PROVIDER_REFUSED")]
    assert len(refused) == 3
    assert "Quota GenerateRequestsPerDayPerProjectPerModel-FreeTier (limit 20) is spent; it resets in about 16 h." in refused[0]
    assert "MODEL_PROVIDER_CALL_FAILED" not in caplog.text
    await provider_alerts.drain_provider_alerts()
    assert [record["kind"] for record in alert_ledger.records] == ["billing"] * 3


@pytest.mark.asyncio
async def test_every_failed_send_that_is_not_a_refusal_is_logged_without_the_providers_text(caplog) -> None:
    calls: list[str] = []

    def busy(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit(":", 1)[-1])
        return httpx.Response(503, json={"error": {
            "code": 503, "status": "UNAVAILABLE",
            "message": "This model is currently experiencing high demand. See https://ai.dev/rate-limit",
        }})

    with caplog.at_level(logging.WARNING), pytest.raises(ServerError):
        # max_retries 0: google-genai sends once, so each AG2 attempt is one send.
        await _gemini_agent("DesignDocsAgent", busy, max_retries=0).ask("Design it.")

    failed = [record.getMessage() for record in caplog.records if "MODEL_PROVIDER_CALL_FAILED" in record.getMessage()]
    assert failed == [
        "MODEL_PROVIDER_CALL_FAILED provider=google model=gemini-3.8-flash workflow=AppGenerator "
        "agent=DesignDocsAgent status=503 error=ServerError"
    ] * 3
    assert calls == ["generateContent"] * 3


@pytest.mark.asyncio
async def test_a_successful_call_logs_no_failed_send(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        reply = await _gemini_agent(
            "DesignDocsAgent", lambda request: httpx.Response(200, json=_gemini_reply("Done.")),
        ).ask("Go.")

    assert reply.body == "Done."
    assert "MODEL_PROVIDER_CALL_FAILED" not in caplog.text
