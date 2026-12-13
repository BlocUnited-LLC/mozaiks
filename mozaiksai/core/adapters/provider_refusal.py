"""A model provider's refusal of the account, kept apart from transient failures.

Live batch run 56 (mozaiks#1198): the operator's Gemini prepaid credits ran
out. Every AppGenerator task met ``402 RESOURCE_EXHAUSTED``, was attempted four
times with three provider calls per attempt, and recorded only
``internal_error``. The run then failed with the provider's raw response text,
naming the provider and its console, as the user's failure reason.

A refusal of the account or of the configured model cannot succeed on a retry.
The operator has to restore billing, replace a key, grant access or choose
another model. :class:`ProviderRefusalMiddleware` sits innermost, next to the
provider client, so every exception it sees is the provider's own. It raises a
refusal as :class:`ModelProviderRefused`, whose text is a fixed,
provider-neutral message; the provider's response stays chained as
``__cause__`` for the server log. The operator gets the details the user does
not — the provider, the model and where to fix it — through
:mod:`mozaiksai.core.usage.provider_alerts`.

A refusal is read from the SDK error's structured fields, never its message
text:

- HTTP 401, 402, 403 or 404;
- OpenAI's ``insufficient_quota`` 429;
- Google's ``API_KEY_INVALID`` 400;
- Google's 429 for a spent quota a run cannot wait out: a
  ``google.rpc.RetryInfo`` delay of an hour or more or, when no delay is
  given, a ``google.rpc.QuotaFailure`` for a per-day quota. Live batch run 96
  (mozaiks#1198) met a Free Tier key's 20 requests a day this way, with a
  delay of 16 hours.

Rate limits that reset within seconds, overload and server errors are not
refusals: they recover. The OpenAI and Anthropic SDKs back off and retry them
inside one AG2 attempt. google-genai, through ``RetryingGeminiConfig``, does so
for overload and server errors but never for a 429, so a short Gemini rate
limit gets only AG2's ``RetryMiddleware``, which repeats the attempt at once.
AG2 records nothing per attempt (``AG2-WP-019``), so every failed call through
this middleware that is not a refusal is logged here as
``MODEL_PROVIDER_CALL_FAILED``, with its HTTP status and error class only.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from ag2 import Context
from ag2.events import BaseEvent, ModelResponse
from ag2.middleware import BaseMiddleware, LLMCall, Middleware

logger = logging.getLogger(__name__)

RefusalKind = Literal["credentials", "billing", "permission", "model_unavailable"]

_REFUSAL_BY_STATUS: dict[int, RefusalKind] = {
    401: "credentials",
    402: "billing",
    403: "permission",
    404: "model_unavailable",
}

# OpenAI reports an exhausted account as 429 with this documented error code;
# every other 429 is a rate limit that recovers.
_QUOTA_EXHAUSTED_CODES = frozenset({"insufficient_quota"})

# Google APIs report an invalid key as 400 with this ``google.rpc.ErrorInfo``
# reason; every other 400 is a request the caller can change.
_INVALID_KEY_REASONS = frozenset({"API_KEY_INVALID"})

# A Google 429 asking the caller to wait at least this long is a spent quota, not
# a rate limit: nothing in a run waits for it. AG2 re-sends at once and
# google-genai never re-sends a 429, so every attempt meets the same refusal.
_SPENT_QUOTA_RETRY_SECONDS = 3600.0

# A spent quota is named to the operator and logged, but its fields come from the
# provider's response body. Only the shapes Google documents are kept: a quota
# id is a short identifier such as
# "GenerateRequestsPerDayPerProjectPerModel-FreeTier", a limit is a whole
# number, and a delay is a protobuf Duration in JSON, such as "57918s".
_QUOTA_ID = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,127}")
_QUOTA_LIMIT = re.compile(r"[0-9]{1,18}")
_DURATION = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,9})?s")
_MAX_DELAY_SECONDS = 1e12

# Shown to whoever started the run, who may not be the operator: neither the
# provider nor its console is named, and the operator has been alerted.
_MESSAGES: dict[RefusalKind, str] = {
    "credentials": (
        "The AI model provider rejected the configured credentials. "
        "The administrator has been alerted; retry once the API key is replaced."
    ),
    "billing": (
        "The AI model provider refused the request because the account has no remaining "
        "credits or quota. The administrator has been alerted; retry once billing is restored."
    ),
    "permission": (
        "The AI model provider denied this account access to the configured model. "
        "The administrator has been alerted; retry once access is granted."
    ),
    "model_unavailable": (
        "The AI model provider does not offer the configured model to this account. "
        "The administrator has been alerted; retry once another model is configured."
    ),
}

# Bounds the walk along ``__cause__``/``__context__`` links.
_MAX_CHAIN = 8


@dataclass(frozen=True, slots=True)
class ProviderQuota:
    """The spent quota a refusal names, for the operator only.

    The values come from the provider's response and reach the operator notice
    and the server log, so a field that is not a bounded quota identifier, a
    whole-number limit or a non-negative delay of under 10**12 seconds is
    dropped, never shown.
    """

    quota_id: str | None = None
    limit: str | None = None
    retry_after_seconds: float | None = None

    def __post_init__(self) -> None:
        # Frozen, so the checked values are set through object.__setattr__.
        object.__setattr__(self, "quota_id", _quota_id(self.quota_id))
        object.__setattr__(self, "limit", _quota_limit(self.limit))
        delay = self.retry_after_seconds
        if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not 0 <= delay < _MAX_DELAY_SECONDS:
            delay = None  # NaN fails the comparison too.
        object.__setattr__(self, "retry_after_seconds", None if delay is None else float(delay))


class ModelProviderRefused(Exception):
    """The model provider refused the account or model; retrying cannot help.

    ``str()`` is the provider-neutral message, safe to show a user;
    ``provider``, ``model`` and ``quota`` are for the operator only.
    """

    def __init__(
        self,
        kind: RefusalKind,
        status: int,
        *,
        provider: str | None = None,
        model: str | None = None,
        quota: ProviderQuota | None = None,
    ) -> None:
        self.kind: RefusalKind = kind
        self.status = status
        self.provider = provider
        self.model = model
        self.quota = quota
        self.message = _MESSAGES[kind]
        super().__init__(self.message)


def _chain(exc: BaseException, *, implicit: bool) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < _MAX_CHAIN:
        seen.add(id(current))
        yield current
        current = current.__cause__ or (current.__context__ if implicit else None)


def _http_status(exc: BaseException) -> int | None:
    # OpenAI and Anthropic SDK errors carry ``status_code``; google-genai's
    # ``APIError`` carries the HTTP status as an integer ``code``.
    for attribute in ("status_code", "code"):
        value = getattr(exc, attribute, None)
        if type(value) is int:
            return value
    return None


def _detail_entries(exc: BaseException, detail_type: str) -> list[dict[str, Any]]:
    # google-genai keeps the response body as ``details``:
    # {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.<Type>", ...}]}}
    details = getattr(exc, "details", None)
    error = details.get("error") if isinstance(details, dict) else None
    entries = error.get("details") if isinstance(error, dict) else None
    if not isinstance(entries, list):
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict) and str(entry.get("@type", "")).endswith(f"google.rpc.{detail_type}")
    ]


def _error_info_reasons(exc: BaseException) -> set[str]:
    return {
        entry["reason"] for entry in _detail_entries(exc, "ErrorInfo") if isinstance(entry.get("reason"), str)
    }


def _quota_id(value: object) -> str | None:
    return value if isinstance(value, str) and _QUOTA_ID.fullmatch(value) else None


def _quota_limit(value: object) -> str | None:
    # proto3 JSON writes an int64 as a string; a plain integer is accepted too.
    text = str(value) if type(value) is int else value
    return text if isinstance(text, str) and _QUOTA_LIMIT.fullmatch(text) else None


def _retry_delay_seconds(exc: BaseException) -> float | None:
    # A protobuf Duration in JSON: whole seconds, up to nine fractional digits and
    # an "s" suffix. Anything else, such as "-3s" or "1e300s", is ignored.
    for entry in _detail_entries(exc, "RetryInfo"):
        delay = entry.get("retryDelay")
        if isinstance(delay, str) and _DURATION.fullmatch(delay):
            return float(delay[:-1])
    return None


def _spent_quota(exc: BaseException) -> ProviderQuota | None:
    """The quota a Google 429 says is spent for longer than any run can wait, or ``None``."""
    violations: list[dict[str, Any]] = []
    for entry in _detail_entries(exc, "QuotaFailure"):
        listed = entry.get("violations")
        if isinstance(listed, list):
            violations.extend(violation for violation in listed if isinstance(violation, dict))
    # A malformed quota id counts for nothing: it neither decides nor is named.
    per_day = [violation for violation in violations if "PerDay" in (_quota_id(violation.get("quotaId")) or "")]
    delay = _retry_delay_seconds(exc)
    # Without a delay, only a per-day window is known not to reset within a run.
    spent = delay >= _SPENT_QUOTA_RETRY_SECONDS if delay is not None else bool(per_day)
    if not spent:
        return None
    named = (per_day or violations or [{}])[0]
    return ProviderQuota(quota_id=named.get("quotaId"), limit=named.get("quotaValue"), retry_after_seconds=delay)


def classify_provider_refusal(
    exc: BaseException, *, provider: str | None = None, model: str | None = None,
) -> ModelProviderRefused | None:
    """The refusal a provider client's exception reports, or ``None``.

    Follows explicit ``raise ... from`` links only, so an unrelated exception
    that happened to be in flight cannot turn a failure into a refusal.
    """
    for link in _chain(exc, implicit=False):
        status = _http_status(link)
        if status is None:
            continue
        kind = _REFUSAL_BY_STATUS.get(status)
        quota: ProviderQuota | None = None
        if kind is None and status == 429:
            if getattr(link, "code", None) in _QUOTA_EXHAUSTED_CODES:
                kind = "billing"
            else:
                quota = _spent_quota(link)
                if quota is not None:
                    kind = "billing"
        if kind is None and status == 400 and _error_info_reasons(link) & _INVALID_KEY_REASONS:
            kind = "credentials"
        if kind is not None:
            return ModelProviderRefused(kind, status, provider=provider, model=model, quota=quota)
    return None


def _first_http_status(exc: BaseException) -> int | None:
    return next((status for status in map(_http_status, _chain(exc, implicit=False)) if status is not None), None)


def refusal_in(exc: BaseException) -> ModelProviderRefused | None:
    """The :class:`ModelProviderRefused` behind ``exc``, if a caller wrapped it."""
    for link in _chain(exc, implicit=True):
        if isinstance(link, ModelProviderRefused):
            return link
    return None


class ProviderRefusalMiddleware(BaseMiddleware):
    """Raise a provider's refusal as :class:`ModelProviderRefused`.

    Must be the innermost middleware: anything between it and the provider
    client could raise an exception that is not the provider's. Each refusal
    is reported to the operator; a later success closes that report.
    """

    def __init__(
        self,
        event: BaseEvent,
        context: Context,
        *,
        provider: str | None = None,
        model: str | None = None,
        agent_name: str | None = None,
        workflow_name: str | None = None,
        context_variables: Any = None,
    ) -> None:
        super().__init__(event, context)
        self._provider = provider
        self._model = model
        self._agent_name = agent_name
        self._workflow_name = workflow_name
        self._context_variables = context_variables

    def _app_id(self) -> str | None:
        from mozaiksai.core.utils.context_vars import context_get

        return str(context_get(self._context_variables, "app_id", "") or "").strip() or None

    async def on_llm_call(
        self, call_next: LLMCall, events: Sequence[BaseEvent], context: Context,
    ) -> ModelResponse:
        from mozaiksai.core.usage.provider_alerts import (
            close_provider_alerts,
            report_provider_refusal,
        )

        try:
            response = await call_next(events, context)
        except ModelProviderRefused:
            raise
        except Exception as exc:
            refusal = classify_provider_refusal(exc, provider=self._provider, model=self._model)
            if refusal is None:
                # One line per failed send; the status and class only, never the
                # response body, which names the provider's console and quotas.
                logger.warning(
                    "MODEL_PROVIDER_CALL_FAILED provider=%s model=%s workflow=%s agent=%s status=%s error=%s",
                    self._provider, self._model, self._workflow_name, self._agent_name,
                    _first_http_status(exc), type(exc).__name__,
                )
                raise
            # Logs now; records and notifies in the background, never delaying the refusal.
            try:
                report_provider_refusal(
                    refusal, app_id=self._app_id(),
                    agent_name=self._agent_name, workflow_name=self._workflow_name,
                )
            except Exception as report_exc:
                logger.warning("Provider refusal report failed: %s", type(report_exc).__name__)
            raise refusal from exc
        # A success closes this model's open alerts in the background, if there are any.
        close_provider_alerts(app_id=self._app_id(), provider=self._provider, model=self._model)
        return response


def build_provider_refusal_middleware(
    *,
    provider: str | None = None,
    model: str | None = None,
    agent_name: str | None = None,
    workflow_name: str | None = None,
    context_variables: Any = None,
) -> Middleware:
    return Middleware(
        ProviderRefusalMiddleware,
        provider=provider, model=model, agent_name=agent_name,
        workflow_name=workflow_name, context_variables=context_variables,
    )


__all__ = [
    "ModelProviderRefused",
    "ProviderQuota",
    "ProviderRefusalMiddleware",
    "build_provider_refusal_middleware",
    "classify_provider_refusal",
    "refusal_in",
]
