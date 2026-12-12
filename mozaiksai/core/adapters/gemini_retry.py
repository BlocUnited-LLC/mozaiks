"""Wait and retry a Gemini call the provider is too busy to serve.

Live batch run 92 (mozaiks#1198, 2026-12-12): Gemini answered "503 UNAVAILABLE:
This model is currently experiencing high demand". AG2's ``RetryMiddleware``
sent the call again at once, twice, with no wait between attempts; all three
requests landed inside the same spike within seconds, and the build stage
failed.

google-genai has its own policy for exactly this: exponential backoff with
jitter on 408 and 5xx responses and dropped connections. It runs only when it
is given ``HttpRetryOptions``, and AG2 1.4.1's ``GeminiConfig`` has no field
for them (``AG2-WP-018``), although AG2 already turns on the equivalent SDK
retries for OpenAI and Anthropic. :class:`RetryingGeminiConfig` adds that one
field and passes the SDK's policy through the per-request config AG2 already
spreads into ``GenerateContentConfig`` (``AG2-PRI-004``). The waits, jitter and
status filter are google-genai's own; Mozaiks adds no retry loop. Delete this
module when AG2's ``GeminiConfig`` accepts retry options.

AG2's media-acceptance table (``ag2.config.input_acceptance``) matches configs
by exact type and has no entry for this subclass. Do not serve a Gemini agent
over AG-UI, A2UI or as an A2A server while it exists: AG2 would advertise and
pass media for it as for an unknown config.
"""

from __future__ import annotations

from dataclasses import dataclass

from ag2.config import GeminiConfig  # type: ignore[attr-defined]
from ag2.config.gemini.gemini_client import CreateConfig
from google.genai import types

# 429 is left out on purpose. google-genai does not read google.rpc.RetryInfo,
# so it would back off from a spent daily quota for no purpose; that 429 must
# reach ProviderRefusalMiddleware at once (AG2-WP-017).
RETRYABLE_HTTP_STATUSES = (408, 500, 502, 503, 504)

# The budget AG2 gives the OpenAI and Anthropic SDKs (max_retries=2). The SDK
# also re-sends a request that timed out, so a larger budget would repeat a
# slow, billed generation more often than any other provider does.
DEFAULT_MAX_RETRIES = 2


def gemini_retry_options(max_retries: int | None = None) -> types.HttpRetryOptions:
    """google-genai's retry policy: ``max_retries`` re-sends, two when omitted; ``0`` sends once.

    The waits are google-genai's own: exponential from one second, with jitter.
    """
    retries = DEFAULT_MAX_RETRIES if max_retries is None else max_retries
    return types.HttpRetryOptions(attempts=retries + 1, http_status_codes=list(RETRYABLE_HTTP_STATUSES))


@dataclass(slots=True)
class RetryingGeminiConfig(GeminiConfig):
    """``GeminiConfig`` that hands google-genai its retry policy on every request."""

    retry_options: types.HttpRetryOptions | None = None

    def _build_create_config(self) -> CreateConfig:
        # Called through the class: zero-argument super() does not work in a
        # slots dataclass, which is rebuilt as a new class.
        config = GeminiConfig._build_create_config(self)  # noqa: SLF001 - AG2-PRI-004
        if self.retry_options is not None:
            # Per-request options are merged over the client's: its httpx
            # client, timeout and api_version are kept.
            config["http_options"] = types.HttpOptions(retry_options=self.retry_options)  # type: ignore[typeddict-unknown-key]
        return config


__all__ = ["DEFAULT_MAX_RETRIES", "RETRYABLE_HTTP_STATUSES", "RetryingGeminiConfig", "gemini_retry_options"]
