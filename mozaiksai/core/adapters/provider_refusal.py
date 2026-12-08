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

A refusal is HTTP 401, 402, 403 or 404, OpenAI's ``insufficient_quota`` 429,
or Google's ``API_KEY_INVALID`` 400, each read from the SDK error's structured
fields, never its message text. Rate limits, overload and server errors are
not refusals: they recover, and AG2's ``RetryMiddleware`` and the provider
SDKs retry them.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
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


class ModelProviderRefused(Exception):
    """The model provider refused the account or model; retrying cannot help.

    ``str()`` is the provider-neutral message, safe to show a user;
    ``provider`` and ``model`` are for the operator only.
    """

    def __init__(
        self, kind: RefusalKind, status: int, *, provider: str | None = None, model: str | None = None,
    ) -> None:
        self.kind: RefusalKind = kind
        self.status = status
        self.provider = provider
        self.model = model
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


def _error_info_reasons(exc: BaseException) -> set[str]:
    # google-genai keeps the response body as ``details``:
    # {"error": {"details": [{"@type": "...google.rpc.ErrorInfo", "reason": ...}]}}
    details = getattr(exc, "details", None)
    error = details.get("error") if isinstance(details, dict) else None
    entries = error.get("details") if isinstance(error, dict) else None
    if not isinstance(entries, list):
        return set()
    return {
        entry["reason"]
        for entry in entries
        if isinstance(entry, dict)
        and str(entry.get("@type", "")).endswith("google.rpc.ErrorInfo")
        and isinstance(entry.get("reason"), str)
    }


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
        if kind is None and status == 429 and getattr(link, "code", None) in _QUOTA_EXHAUSTED_CODES:
            kind = "billing"
        if kind is None and status == 400 and _error_info_reasons(link) & _INVALID_KEY_REASONS:
            kind = "credentials"
        if kind is not None:
            return ModelProviderRefused(kind, status, provider=provider, model=model)
    return None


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
    "ProviderRefusalMiddleware",
    "build_provider_refusal_middleware",
    "classify_provider_refusal",
    "refusal_in",
]
