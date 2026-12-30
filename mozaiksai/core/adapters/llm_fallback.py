# ==============================================================================
# FILE: mozaiksai/core/adapters/llm_fallback.py
# DESCRIPTION: Ordered LLM provider configuration for AG2-based workflows.
#
# Purpose: build an ordered ``config_list`` with a primary model and any
# configured additional models. The typed AG2 adapter selects the first entry;
# this configuration does not implement automatic provider failover.
#
# Also provides ``llm_config_to_ag2_config`` which converts a config_list dict
# to the typed AG2 ModelConfig subclass for the selected provider.
#
# Integration: workflow.llm_config builds the provider list; workflow agent
# creation passes it to llm_config_to_ag2_config.
#
# Env vars (all optional):
#   LLM_PRIMARY_API_TYPE         provider type: openai | google | anthropic | ollama (google)
#   LLM_PRIMARY_MODEL            model id for primary provider (gemini-3.8-flash)
#   LLM_PRIMARY_API_KEY          api key for primary provider (falls back to provider-specific var)
#   LLM_PRIMARY_BASE_URL         optional base URL override (Azure, Ollama host, etc.)
#   LLM_FALLBACK_MODELS          comma-separated model ids, in priority order
#   LLM_FALLBACK_API_KEYS        comma-separated api keys, parallel to models
#   LLM_FALLBACK_BASE_URLS       comma-separated base URLs, parallel to models
#   LLM_TEMPERATURE              optional shared temperature (provider default)
#   LLM_FALLBACK_ENABLED         set to "false" to omit additional entries (true)
#
# Provider-specific API key env vars (resolved when LLM_PRIMARY_API_KEY is unset):
#   GEMINI_API_KEY / GOOGLE_API_KEY   — used when LLM_PRIMARY_API_TYPE=google
#   ANTHROPIC_API_KEY                 — used when LLM_PRIMARY_API_TYPE=anthropic
#   OPENAI_API_KEY                    — used when LLM_PRIMARY_API_TYPE=openai
# ==============================================================================
from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

from logs.logging_config import get_core_logger

logger = get_core_logger("llm_fallback")


class _GeminiTimeoutAsyncClient(httpx.AsyncClient):
    """Keep the configured HTTPX timeout when google-genai passes timeout=None."""

    _mozaiks_ag2_session_owned: bool

    def build_request(self, *args: Any, **kwargs: Any) -> httpx.Request:
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.timeout
        return super().build_request(*args, **kwargs)


class _BorrowedGeminiTransport(httpx.AsyncBaseTransport):
    """Route Gemini requests through a caller-owned HTTPX client without owning it."""

    def __init__(self, client: httpx.AsyncClient, *, close_client: bool = False) -> None:
        if client.is_closed:
            raise ValueError("Gemini http_client is already closed")
        self._client = client
        self._close_client = close_client

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        headers = httpx.Headers(self._client.headers)
        headers.update(request.headers)
        request.headers = headers
        return await self._client.send(request, stream=True)

    async def aclose(self) -> None:
        # The original client belongs to the caller and must remain open.
        if self._close_client:
            await self._client.aclose()


def create_gemini_http_client(
    timeout: Any,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    owned_by_ag2_session: bool = False,
) -> httpx.AsyncClient:
    """Create an HTTPX client whose timeout applies to google-genai requests."""
    if isinstance(timeout, httpx.Timeout):
        timeout_values = (timeout.connect, timeout.read, timeout.write, timeout.pool)
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
            for value in timeout_values
        ):
            raise ValueError("timeout must be a finite positive number of seconds")
        configured_timeout: float | httpx.Timeout = timeout
    elif (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be a finite positive number of seconds")
    else:
        configured_timeout = float(timeout)
    client = _GeminiTimeoutAsyncClient(timeout=configured_timeout, transport=transport)
    client._mozaiks_ag2_session_owned = owned_by_ag2_session
    return client


async def close_ag2_session_http_client(client: Any) -> None:
    """Close only clients created by this adapter for an AG2 session."""
    if getattr(client, "_mozaiks_ag2_session_owned", False):
        await client.aclose()


def _http_timeout_matches(client_timeout: httpx.Timeout, selected_timeout: Any) -> bool:
    fields = ("connect", "read", "write", "pool")
    if isinstance(selected_timeout, httpx.Timeout):
        return all(
            getattr(client_timeout, name) == getattr(selected_timeout, name)
            for name in fields
        )
    if isinstance(selected_timeout, bool) or not isinstance(selected_timeout, (int, float)):
        return False
    selected_seconds = float(selected_timeout)
    return all(getattr(client_timeout, name) == selected_seconds for name in fields)


def resolve_structured_output_mode(llm_config: Mapping[str, Any] | None = None) -> str:
    """Resolve the explicit AG2 schema transport; native remains the default."""
    mode = (llm_config or {}).get(
        "structured_output_mode", os.getenv("LLM_STRUCTURED_OUTPUT_MODE", "native"),
    )
    if not isinstance(mode, str) or mode not in ("native", "prompted"):
        raise ValueError("structured_output_mode must be 'native' or 'prompted'")
    return mode


def response_schema_to_ag2(response_schema: Any, llm_config: Mapping[str, Any] | None) -> Any:
    """Select AG2's transport without changing the model or its local validation."""
    if resolve_structured_output_mode(llm_config) == "prompted":
        from ag2.response import PromptedSchema, ResponseSchema

        inner = ResponseSchema.ensure_schema(response_schema)
        prompted = PromptedSchema(inner)
        if inner.json_schema:
            # AG2 renders indented JSON by default. Keep its validator and
            # instruction text, changing only whitespace outside JSON strings.
            body = json.dumps(inner.json_schema, separators=(",", ":"))
            prompted.system_prompt = (
                "You must respond with valid JSON that conforms to the following JSON schema:\n"
                f"```json\n{body}\n```\n"
                "Do not include any text, markdown formatting, or explanation outside the JSON object."
            )
        return prompted
    return response_schema

# ---------------------------------------------------------------------------
# Config reader helpers
# ---------------------------------------------------------------------------

def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _env_list(key: str) -> list[str]:
    raw = _env(key)
    return [v.strip() for v in raw.split(",") if v.strip()] if raw else []


# ---------------------------------------------------------------------------
# Fallback config builder
# ---------------------------------------------------------------------------

DEFAULT_LLM_API_TYPE = "google"
DEFAULT_LLM_MODEL = "gemini-3.8-flash"
# A call that does not stream receives nothing until its reply is complete, so
# the read timeout bounds that wait. Live builds' longest model calls took about
# 200 s; this leaves room above that.
DEFAULT_MODEL_CALL_TIMEOUT_SECONDS = 600
DEFAULT_MODELS_BY_API_TYPE = {"google": DEFAULT_LLM_MODEL}


def configured_default_model(api_type: str) -> str | None:
    """Keep the generic model override from crossing into an OpenAI route."""
    model = _env("DEFAULT_LLM_MODEL").strip()
    if api_type == "openai" and model.lower().removeprefix("models/").startswith("gemini-"):
        return None
    return model or None


def require_active_model(model: str) -> None:
    if not isinstance(model, str) or not model.strip():
        raise ValueError("A nonempty model is required for the selected provider")
    model_id = model.strip().lower()
    # Chat Completions search models retrieve from the web even with no tool declaration.
    for search_model in ("gpt-5-search-api", "gpt-4o-search-preview", "gpt-4o-mini-search-preview"):
        if model_id == search_model or model_id.startswith(search_model + "-"):
            raise ValueError("Dedicated web search models are unsupported. Use an approved Responses workflow.")
    if model_id == "gpt-5-nano" or model_id.startswith("gpt-5-nano-"):
        raise ValueError(
            "GPT-5 Nano has been retired. Configure an explicit supported model and "
            "verify its API protocol and request limits before retrying."
        )

MODEL_API_KEY_ENV_NAMES: dict[str, tuple[str, ...]] = {
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "LLM_PRIMARY_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY", "LLM_PRIMARY_API_KEY"),
    "openai": ("LLM_PRIMARY_API_KEY", "OPENAI_API_KEY"),
    "ollama": (),
}


def _supported_provider(value: Any) -> str:
    api_type = value.strip().lower() if isinstance(value, str) else ""
    if api_type not in MODEL_API_KEY_ENV_NAMES:
        raise ValueError("Unsupported LLM provider api_type")
    return api_type


def journey_headers() -> dict[str, str]:
    """Every Responses send in a qualified Studio inherits the original grant."""
    if "MOZAIKS_JOURNEY_GATEWAY_BASE_URL" not in os.environ:
        return {}
    grant_id = os.getenv("MOZAIKS_JOURNEY_ALLOWANCE_ID", "")
    if not re.fullmatch(r"[a-f0-9]{64}", grant_id):
        raise ValueError("Journey workers require the original authorized allowance ID")
    return {"X-Mozaiks-Journey-Instance": grant_id}


def journey_responses_base_url(
    provider: Mapping[str, Any], *, responses: bool, configured_url: str | None, provider_count: int,
) -> str | None:
    """In an isolated acceptance worker, require the selected route and its local credential."""
    pinned = os.getenv("MOZAIKS_JOURNEY_GATEWAY_BASE_URL")
    if pinned is None:
        return configured_url
    parsed = urlsplit(pinned)
    if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1") or not parsed.port
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path.rstrip("/") != "/v1"):
        raise ValueError("journey provider gateway requires a loopback /v1 endpoint")
    local_token = os.getenv("JOURNEY_GATEWAY_TOKEN")
    expected_model = os.getenv("LLM_PRIMARY_MODEL")
    if (provider_count != 1 or not expected_model or provider.get("model") != expected_model
            or provider.get("api_type", "openai") != "openai" or responses is not True
            or not local_token or provider.get("api_key") != local_token or os.getenv("JOURNEY_UPSTREAM_OPENAI_API_KEY")):
        raise ValueError("journey worker requires one approved Responses model and its local gateway token")
    if any(os.getenv(key) for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")):
        raise ValueError("journey workers require direct loopback transport")
    pinned = pinned.rstrip("/")
    routes = (configured_url, provider.get("api_base"), provider.get("base_url"), os.getenv("OPENAI_BASE_URL"),
              os.getenv("CAPABILITY_LLM_API_BASE"), os.getenv("LLM_PRIMARY_BASE_URL"))
    if any(value and (not isinstance(value, str) or value.rstrip("/") != pinned) for value in routes):
        raise ValueError("provider configuration conflicts with the pinned journey gateway")
    return pinned


def apply_journey_output_limit(options: dict[str, Any]) -> None:
    """Bound both workflow and flat refinement profiles in an isolated Responses worker."""
    if os.getenv("MOZAIKS_JOURNEY_GATEWAY_BASE_URL") is None:
        return
    try:
        maximum = int(os.environ["LLM_MAX_TOKENS"])
    except (KeyError, ValueError):
        raise ValueError("journey workers require a positive LLM_MAX_TOKENS") from None
    value = options.setdefault("max_output_tokens", maximum)
    if type(value) is not int or not 16 <= value <= maximum:
        raise ValueError("Responses output limit exceeds the journey allowance or is invalid")


def resolve_response_storage(value: Any) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ValueError("OpenAI Responses store must be a boolean")
    return value


def _optional_secret(env_name: str) -> str:
    from mozaiksai.core.secrets import SecretResolutionError, resolve_secret

    try:
        return resolve_secret(env_name)
    except SecretResolutionError as exc:
        if exc.source != "missing":
            raise
        return ""


def resolve_model_api_key(
    api_type: str,
    explicit_key: str | None = None,
    *,
    include_primary_key: bool = True,
) -> str:
    """Resolve the selected provider's key through the app's secret policy.

    Explicit per-call keys take precedence. A missing optional reference permits
    the next supported handle; invalid policy and configured vault failures do
    not silently fall through to a different credential. Explicit non-primary
    provider calls exclude the primary provider's generic key handle. Ollama
    needs no key.
    """
    names = MODEL_API_KEY_ENV_NAMES[_supported_provider(api_type)]
    if explicit_key:
        return explicit_key
    for env_name in names:
        if env_name == "LLM_PRIMARY_API_KEY" and not include_primary_key:
            continue
        value = _optional_secret(env_name)
        if value:
            return value
    return ""


def resolve_configured_provider_key(api_type: str) -> str:
    """Use a generic primary key only for its configured provider."""
    primary_provider = _env("LLM_PRIMARY_API_TYPE", DEFAULT_LLM_API_TYPE).lower()
    return resolve_model_api_key(api_type, include_primary_key=api_type == primary_provider)


def build_fallback_config_list(
    *,
    primary_model: str | None = None,
    primary_api_key: str | None = None,
    primary_api_type: str | None = None,
    primary_base_url: str | None = None,
    fallback_models: list[str] | None = None,
    fallback_api_keys: list[str] | None = None,
    fallback_base_urls: list[str] | None = None,
    include_primary_key: bool = True,
) -> list[dict[str, Any]]:
    """Build an AG2-compatible ``config_list`` with a primary model and fallbacks.

    The typed AG2 configuration path selects the first entry. Additional entries
    preserve configured order but do not enable automatic provider failover.

    Each entry includes an ``api_type`` field so downstream routing (via
    ``llm_config_to_ag2_config``) can select the right AG2 config class without
    inspecting model name patterns.

    Returns a list with at least one entry (the primary). Falls back to env
    vars for any kwarg not explicitly provided.

    Example AG2 usage::

        llm_config = {
            "config_list": build_fallback_config_list(),
            "temperature": 0.0,
            "timeout": 120,
        }
    """
    fallback_enabled = _env("LLM_FALLBACK_ENABLED", "true").lower() != "false"

    # ---- Primary ----
    resolved_api_type = _supported_provider(
        primary_api_type or _env("LLM_PRIMARY_API_TYPE", DEFAULT_LLM_API_TYPE)
    )
    resolved_primary = (
        primary_model or _env("LLM_PRIMARY_MODEL") or configured_default_model(resolved_api_type)
        or DEFAULT_MODELS_BY_API_TYPE.get(resolved_api_type)
    )
    if not resolved_primary:
        raise ValueError("LLM_PRIMARY_MODEL is required for the selected provider")
    require_active_model(resolved_primary)
    resolved_api_key = resolve_model_api_key(
        resolved_api_type,
        primary_api_key or None,
        include_primary_key=include_primary_key,
    )
    resolved_base_url = primary_base_url or _env("LLM_PRIMARY_BASE_URL") or None

    primary_entry: dict[str, Any] = {"model": resolved_primary, "api_type": resolved_api_type}
    if resolved_api_key:
        primary_entry["api_key"] = resolved_api_key
    if resolved_base_url:
        primary_entry["base_url"] = resolved_base_url

    config_list: list[dict[str, Any]] = [primary_entry]

    if not fallback_enabled:
        return config_list

    # ---- Fallbacks ----
    resolved_fallback_models = fallback_models if fallback_models is not None else _env_list("LLM_FALLBACK_MODELS")
    if not resolved_fallback_models:
        return config_list
    resolved_fallback_keys = (
        fallback_api_keys if fallback_api_keys is not None
        else [key.strip() for key in _optional_secret("LLM_FALLBACK_API_KEYS").split(",") if key.strip()]
    )
    resolved_fallback_urls = fallback_base_urls if fallback_base_urls is not None else _env_list("LLM_FALLBACK_BASE_URLS")

    for idx, model in enumerate(resolved_fallback_models):
        require_active_model(model)
        entry: dict[str, Any] = {"model": model, "api_type": resolved_api_type}
        if idx < len(resolved_fallback_keys) and resolved_fallback_keys[idx]:
            entry["api_key"] = resolved_fallback_keys[idx]
        elif resolved_api_key:
            # Reuse primary key when no per-fallback key is set
            entry["api_key"] = resolved_api_key
        if idx < len(resolved_fallback_urls) and resolved_fallback_urls[idx]:
            entry["base_url"] = resolved_fallback_urls[idx]
        config_list.append(entry)

    if len(config_list) > 1:
        model_names = [e["model"] for e in config_list]
        logger.debug(
            "LLM_FALLBACK_CONFIG primary=%s fallbacks=%s",
            model_names[0],
            model_names[1:],
        )

    return config_list


# ---------------------------------------------------------------------------
# AG2 typed config factory
# ---------------------------------------------------------------------------

def _model_call_limits(
    llm_config: dict[str, Any],
    entry: dict[str, Any],
    supported: tuple[str, ...],
) -> dict[str, int]:
    """Keep explicit safety controls; never silently ignore an unsupported one."""
    limits: dict[str, int] = {}
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens", "max_retries"):
        if key not in entry and key not in llm_config:
            continue
        if key not in supported:
            raise ValueError(f"{key} is not supported by the selected AG2 model configuration")
        value = entry[key] if key in entry else llm_config[key]
        minimum = 0 if key == "max_retries" else 1
        if type(value) is not int or value < minimum:
            raise ValueError(f"{key} must be an integer >= {minimum}; omit it to use the provider default")
        limits[key] = value
    if len(limits.keys() - {"max_retries"}) > 1:
        raise ValueError("Configure only one output token limit for the selected provider")
    return limits


def llm_config_to_ag2_config(llm_config: dict[str, Any]) -> Any:
    """Convert an AG2 ``llm_config`` dict to a typed AG2 ``ModelConfig`` instance.

    Routes to the correct provider config class based on the ``api_type`` field
    in the first ``config_list`` entry.  Supported api_type values:

    - ``"openai"`` (default) → ``OpenAICompletionsConfig``
    - ``"google"``           → ``RetryingGeminiConfig``  (Google AI Studio)
    - ``"anthropic"``        → ``AnthropicConfig``
    - ``"ollama"``           → ``OllamaConfig``  (local inference)

    An omitted provider selects OpenAI. An unsupported provider raises before client creation.

    Explicit output/retry limits use the provider's native AG2 field names.
    Provider-entry values override shared defaults. Unsupported, ambiguous,
    or invalid limit declarations fail before constructing a provider client.

    Every provider SDK backs off and retries a busy or failing provider inside
    one AG2 attempt: OpenAI and Anthropic through AG2's own ``max_retries``,
    Gemini through google-genai's retry policy, which AG2 1.4.1 cannot set
    (``RetryingGeminiConfig``, ``AG2-WP-018``). For Gemini, ``max_retries`` is
    the number of SDK re-sends; omitted, it is two, as for OpenAI and Anthropic.

    Provider calls do not stream unless ``streaming`` is set: no Mozaiks
    consumer reads provider chunks, and AG2's ``RetryMiddleware`` cannot repeat
    a call that already published one.
    """
    config_list = llm_config.get("config_list") or []
    if not config_list:
        raise ValueError("llm_config has no config_list entries")
    entry = config_list[0]
    api_type = _supported_provider(entry.get("api_type", "openai"))
    model = entry.get("model")
    require_active_model(model)
    api_key = entry.get("api_key") or None
    use_responses = llm_config.get(
        "use_responses_api", llm_config.get("responses_api", entry.get("use_responses_api", entry.get("responses_api", False))),
    )
    base_url = journey_responses_base_url(entry, responses=use_responses, configured_url=entry.get("base_url") or None,
                                         provider_count=len(config_list))
    temperature = llm_config.get("temperature")
    streaming_raw = llm_config.get("streaming")
    streaming = False if streaming_raw is None else bool(streaming_raw)
    timeout = llm_config.get("timeout")
    # Only the Gemini branch uses a caller-supplied http_client, which then
    # carries its own timeout; every other provider ignores it.
    uses_supplied_client = api_type == "google" and llm_config.get("http_client") is not None
    if timeout is None and not streaming and not uses_supplied_client:
        timeout = DEFAULT_MODEL_CALL_TIMEOUT_SECONDS

    if api_type != "google" and (entry.get("thinking_level") is not None or llm_config.get("thinking_level") is not None):
        raise ValueError("thinking_level is only supported by the Gemini model configuration")

    if api_type == "google":
        from mozaiksai.core.adapters.gemini_retry import RetryingGeminiConfig, gemini_retry_options

        limits = _model_call_limits(llm_config, entry, ("max_output_tokens", "max_retries"))
        retry_options = gemini_retry_options(limits.pop("max_retries", None))
        kwargs: dict[str, Any] = {
            "model": model,
            "api_key": api_key,
            "temperature": temperature,
            "streaming": streaming,
            **limits,
        }
        if "max_output_tokens" in kwargs:
            # The SDK otherwise follows a continuation token with another billable request.
            kwargs["automatic_continuation"] = False
        api_version = entry.get("api_version", llm_config.get("api_version"))
        if api_version is None and not _env("GOOGLE_GENAI_API_VERSION"):
            model_id = model.removeprefix("models/")
            beta_alias = model_id.startswith("gemini-") and (
                model_id.endswith("-latest") or "preview" in model_id.split("-")
            )
            if model_id == DEFAULT_LLM_MODEL or beta_alias:
                api_version = "v1beta"
        if api_version is not None:
            if api_version not in ("v1", "v1beta"):
                raise ValueError("Gemini api_version must be v1 or v1beta")
            kwargs["api_version"] = api_version
        thinking_level = entry["thinking_level"] if "thinking_level" in entry else llm_config.get("thinking_level")
        if thinking_level is not None:
            if not isinstance(thinking_level, str) or thinking_level not in {"low", "medium", "high"}:
                raise ValueError("thinking_level must be low, medium, or high")
            kwargs["thinking_level"] = thinking_level
        # AG2 exposes an HTTP client for Gemini rather than a timeout
        # field. Caller-supplied clients remain caller-owned; workflow configs
        # get a client using the shared AG2 timeout's seconds unit.
        http_client = llm_config.get("http_client")
        if http_client is None and timeout is not None:
            http_client = create_gemini_http_client(timeout, owned_by_ag2_session=True)
        elif http_client is not None:
            selected_timeout = timeout if timeout is not None else http_client.timeout
            timeout_aware = isinstance(http_client, _GeminiTimeoutAsyncClient)
            timeout_matches = _http_timeout_matches(http_client.timeout, selected_timeout)
            if not timeout_aware or not timeout_matches:
                client_is_adapter_owned = bool(
                    getattr(http_client, "_mozaiks_ag2_session_owned", False)
                )
                http_client = create_gemini_http_client(
                    selected_timeout,
                    transport=_BorrowedGeminiTransport(
                        http_client,
                        close_client=client_is_adapter_owned,
                    ),
                    owned_by_ag2_session=True,
                )
        if http_client is not None:
            kwargs["http_client"] = http_client
        if llm_config.get("response_modalities"):
            kwargs["response_modalities"] = llm_config["response_modalities"]
        if llm_config.get("image_config") is not None:
            kwargs["image_config"] = llm_config["image_config"]
        return RetryingGeminiConfig(**kwargs, retry_options=retry_options)
    if api_type == "anthropic":
        from ag2.config import AnthropicConfig  # type: ignore[attr-defined]
        kwargs = {
            "model": model,
            "api_key": api_key,
            "base_url": base_url,
            "streaming": streaming,
            # The Anthropic SDK refuses a non-streaming call whose output budget
            # could outlast its default timeout unless a timeout is given.
            "timeout": timeout,
            **_model_call_limits(llm_config, entry, ("max_tokens", "max_retries")),
        }
        return AnthropicConfig(**kwargs)
    if api_type == "ollama":
        from ag2.config import OllamaConfig  # type: ignore[attr-defined]
        kwargs = {
            "model": model,
            "host": base_url or "http://localhost:11434",
            "temperature": temperature,
            "streaming": streaming,
            **_model_call_limits(llm_config, entry, ("max_tokens",)),
        }
        return OllamaConfig(**kwargs)

    if use_responses:
        from ag2.config import OpenAIResponsesConfig

        response_kwargs: dict[str, Any] = {
            "model": model,
            "api_key": api_key,
            "base_url": base_url,
            "streaming": streaming,
            **_model_call_limits(llm_config, entry, ("max_output_tokens", "max_retries")),
        }
        if timeout is not None:
            response_kwargs["timeout"] = timeout
        if temperature is not None:
            response_kwargs["temperature"] = temperature
        if headers := journey_headers():
            response_kwargs["default_headers"] = headers
        apply_journey_output_limit(response_kwargs)
        response_kwargs["store"] = resolve_response_storage(llm_config.get("store", entry.get("store")))
        for key in ("max_tool_calls", "parallel_tool_calls", "reasoning"):
            if key in llm_config:
                response_kwargs[key] = llm_config[key]
            elif key in entry:
                response_kwargs[key] = entry[key]
        return OpenAIResponsesConfig(**response_kwargs)

    from ag2.config import OpenAICompletionsConfig
    kwargs = {
        "model": model,
        "api_key": api_key,
        "base_url": base_url,
        "temperature": temperature,
        "streaming": streaming,
        **_model_call_limits(llm_config, entry, ("max_tokens", "max_completion_tokens", "max_retries")),
    }
    if timeout is not None:
        kwargs["timeout"] = timeout
    if "reasoning_effort" in llm_config or "reasoning_effort" in entry:
        kwargs["reasoning_effort"] = llm_config.get("reasoning_effort", entry.get("reasoning_effort"))
    return OpenAICompletionsConfig(**kwargs)


__all__ = [
    "DEFAULT_LLM_API_TYPE",
    "DEFAULT_LLM_MODEL",
    "DEFAULT_MODELS_BY_API_TYPE",
    "MODEL_API_KEY_ENV_NAMES",
    "resolve_model_api_key",
    "resolve_response_storage",
    "build_fallback_config_list",
    "llm_config_to_ag2_config",
    "resolve_structured_output_mode",
    "response_schema_to_ag2",
]
