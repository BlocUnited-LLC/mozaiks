from __future__ import annotations

import json
import os
from dataclasses import asdict
from typing import Any

from logs.logging_config import get_workflow_logger
from mozaiksai.core.adapters.llm_fallback import (
    apply_journey_output_limit,
    create_gemini_http_client,
    journey_headers,
    journey_responses_base_url,
    require_active_model,
    resolve_response_storage,
)
from mozaiksai.core.tokens.guard import TokenUsageGuard
from mozaiksai.core.workflow.llm_config import get_llm_config

logger = get_workflow_logger("capabilities.simple_llm")


class SimpleLLMCapabilityService:
    """Minimal, product-agnostic LLM bridge for single-call capabilities.

    Notes:
    - No hardcoded product prompts or business semantics.
    - No authorization, entitlements, pricing, gating, or enforcement.
    - Host control planes should provide any capability-specific configuration.
    """

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        token_usage_guard: TokenUsageGuard | None = None,
    ) -> None:
        self._timeout = float(timeout)
        self._client = create_gemini_http_client(self._timeout)
        self._token_usage_guard = token_usage_guard

    async def aclose(self) -> None:
        if not self._client.is_closed:
            await self._client.aclose()

    async def generate_response(
        self,
        *,
        prompt: str,
        workflows: list[dict[str, Any]],
        app_id: str | None,
        user_id: str | None,
        ui_context: dict[str, Any] | None = None,
        workspace_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a single chat completion call and return content + usage."""
        from mozaiksai.core.runtime.app.ai_config import load_runtime_ai_config

        ai_config = load_runtime_ai_config()
        system_prompt = str(ai_config.get("ask", {}).get("ask_mode_prompt") or "").strip()

        # Append workspace context so the LLM knows what the user has access to
        context_parts: list[str] = []
        if app_id:
            context_parts.append(f"Current app ID: {app_id}")
        if user_id:
            context_parts.append(f"User: {user_id}")
        if workflows:
            active = [str(w.get("workflow_name")) for w in workflows if w.get("workflow_name")]
            if active:
                context_parts.append(f"Active workflows: {', '.join(active)}")
        page_context = ""
        if isinstance(ui_context, dict):
            page_context = str(ui_context.get("page_context") or "").strip()
        if page_context:
            context_parts.append(f"The user is currently on this screen: {page_context}")
        if isinstance(workspace_context, dict):
            for label, value in workspace_context.items():
                rendered = str(value).strip()
                if rendered:
                    context_parts.append(f"{label}: {rendered}")

        if context_parts:
            system_prompt = (system_prompt + "\n\n" if system_prompt else "") + "\n".join(context_parts)

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": str(prompt or "")})

        return await self.generate_chat_completion(
            messages=messages,
            app_id=app_id,
            user_id=user_id,
            ui_context=ui_context,
            workflows=workflows,
        )

    async def generate_chat_completion(
        self,
        *,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        llm_config: dict[str, Any] | None = None,
        app_id: str | None,
        user_id: str | None,
        ui_context: dict[str, Any] | None = None,
        workflows: list[dict[str, Any]] | None = None,
        extra_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute one provider call and return content + usage."""
        provider = await self._select_provider(llm_config)
        model = provider["model"]
        require_active_model(str(model))
        # Request overrides are applied to both provider payloads.
        if extra_payload and "model" in extra_payload:
            require_active_model(str(extra_payload["model"]))
        # Raw payload overrides cannot authorize separately billed web search.
        if extra_payload and (
            "web_search_options" in extra_payload
            or any(
                isinstance(tool, dict) and str(tool.get("type", "")).startswith("web_search")
                for tool in extra_payload.get("tools") or ()
            )
        ):
            raise ValueError("Hosted web search must be configured through the workflow agent")
        if temperature is None and provider.get("temperature") is not None:
            try:
                temperature = float(provider["temperature"])
            except (TypeError, ValueError):
                logger.warning(
                    "LLM_CONFIG_INVALID_TEMPERATURE: %r — ignoring, using API default",
                    provider["temperature"],
                )
                provider.pop("temperature", None)
        await (self._token_usage_guard or TokenUsageGuard()).check_or_raise(
            app_id=app_id,
            user_id=user_id,
            required_tokens=self._estimate_required_tokens(
                messages=messages,
                llm_config=provider,
                extra_payload=extra_payload,
            ),
        )

        api_type = str(provider.get("api_type") or "openai").lower()
        use_responses = self._should_use_responses_api(model=model, llm_config=provider)
        configured_base = provider.get("api_base") or provider.get("base_url") or os.getenv("CAPABILITY_LLM_API_BASE")
        entries = (llm_config or {}).get("config_list")
        api_base = journey_responses_base_url(
            {**provider, "model": (extra_payload or {}).get("model", model)}, responses=use_responses,
            configured_url=configured_base, provider_count=len(entries) if isinstance(entries, list) else 1,
        )
        if api_type != "openai":
            logger.debug(
                "[CAPABILITY_LLM] Request",
                extra={
                    "model": model,
                    "app_id": app_id,
                    "user_id": user_id,
                    "workflow_count": len(workflows or []),
                    "message_count": len(messages),
                    "api_type": api_type,
                },
            )
            return await self._generate_ag2_completion(
                provider=provider,
                messages=messages,
                temperature=temperature,
                extra_payload=extra_payload,
            )

        api_base = (api_base or "https://api.openai.com/v1").rstrip("/")

        headers = {"Authorization": f"Bearer {provider['api_key']}", "Content-Type": "application/json", **journey_headers()}

        if use_responses:
            return await self._generate_responses_completion(
                api_base=api_base,
                headers=headers,
                model=model,
                messages=messages,
                llm_config=provider,
                extra_payload=extra_payload,
                app_id=app_id,
                user_id=user_id,
                ui_context=ui_context,
            )

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        for key in ("max_tokens", "max_completion_tokens", "reasoning_effort"):
            if key in provider:
                payload[key] = provider[key]
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if extra_payload:
            payload.update(extra_payload)

        logger.debug(
            "[CAPABILITY_LLM] Request",
            extra={
                "model": model,
                "app_id": app_id,
                "user_id": user_id,
                "workflow_count": len(workflows or []),
                "message_count": len(messages),
            },
        )

        response = await self._client.post(f"{api_base}/chat/completions", headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()

        content = (
            (data.get("choices", [{}])[0].get("message", {}).get("content", "")).strip()
            if isinstance(data, dict)
            else ""
        )
        usage = data.get("usage", {}) if isinstance(data, dict) else {}

        return {"content": content, "usage": usage}

    async def _generate_ag2_completion(
        self,
        *,
        provider: dict[str, Any],
        messages: list[dict[str, str]],
        temperature: float | None,
        extra_payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Use AG2's native provider clients instead of an OpenAI-shaped request."""
        from ag2.context import ConversationContext
        from ag2.events import BaseEvent, ModelMessage, ModelRequest, ModelResponse
        from ag2.stream import MemoryStream
        from fast_depends.pydantic import PydanticSerializer

        from mozaiksai.core.adapters.llm_fallback import (
            close_ag2_session_http_client,
            llm_config_to_ag2_config,
        )

        config = {**provider, **(extra_payload or {})}
        config["streaming"] = False
        if temperature is not None:
            config["temperature"] = temperature
        if config.get("api_type") == "google":
            # This service owns the shared HTTP client and its timeout; keep
            # that ownership instead of creating an adapter-owned client.
            config["http_client"] = self._client
        model_config = llm_config_to_ag2_config({**config, "config_list": [config]})
        if config.get("api_type") == "ollama":
            model_config = model_config.copy(http_client=self._client)

        try:
            context = ConversationContext(stream=MemoryStream())
            events: list[BaseEvent] = []
            for message in messages:
                role = str(message.get("role") or "user").lower()
                content = str(message.get("content") or "")
                if role in {"system", "developer"}:
                    context.prompt.append(content)
                elif role == "user":
                    events.append(ModelRequest.ensure_request([content]))
                elif role == "assistant":
                    events.append(ModelResponse(ModelMessage(content)))
                else:
                    raise ValueError(f"Unsupported capability message role: {role}")

            response = await model_config.create()(
                events,
                context,
                tools=[],
                response_schema=None,
                serializer=PydanticSerializer(),
            )
            return {
                "content": (response.content or "").strip(),
                "usage": {key: value for key, value in asdict(response.usage).items() if value is not None},
            }
        finally:
            await close_ag2_session_http_client(getattr(model_config, "http_client", None))

    async def _generate_responses_completion(
        self,
        *,
        api_base: str,
        headers: dict[str, str],
        model: str,
        messages: list[dict[str, str]],
        llm_config: dict[str, Any] | None,
        extra_payload: dict[str, Any] | None,
        app_id: str | None,
        user_id: str | None,
        ui_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        instructions, input_payload = self._messages_to_responses_payload(messages)
        payload: dict[str, Any] = {
            "model": model,
            "input": input_payload,
        }
        if instructions:
            payload["instructions"] = instructions
        config = {**(llm_config or {}), **(extra_payload or {})}
        if any(key in config for key in ("max_tokens", "max_completion_tokens")):
            raise ValueError("Responses API requires max_output_tokens for its output token limit")
        for key in ("reasoning", "max_output_tokens", "max_tool_calls", "parallel_tool_calls"):
            if key in config:
                payload[key] = config[key]
        if extra_payload:
            payload.update(extra_payload)
        apply_journey_output_limit(payload)
        payload["store"] = resolve_response_storage(config.get("store"))

        logger.debug(
            "[CAPABILITY_LLM] Request",
            extra={
                "model": model,
                "app_id": app_id,
                "user_id": user_id,
                "workflow_count": 0,
                "message_count": len(messages),
                "api_mode": "responses",
            },
        )

        response = await self._client.post(f"{api_base}/responses", headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
        content = self._extract_responses_text(data)
        usage = data.get("usage", {}) if isinstance(data, dict) else {}
        result = {"content": content, "usage": usage}
        if isinstance(data, dict) and isinstance(data.get("model"), str):
            result["model"] = data["model"]
        return result

    async def generate_json_completion(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        llm_config: dict[str, Any] | None = None,
        temperature: float | None = None,
        app_id: str | None,
        user_id: str | None,
        ui_context: dict[str, Any] | None = None,
        extra_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a chat completion expected to return a JSON object."""
        response = await self.generate_chat_completion(
            messages=[
                {"role": "system", "content": str(system_prompt or "")},
                {"role": "user", "content": str(user_prompt or "")},
            ],
            temperature=temperature,
            llm_config=llm_config,
            app_id=app_id,
            user_id=user_id,
            ui_context=ui_context,
            workflows=[],
            extra_payload=extra_payload,
        )
        content = str(response.get("content") or "").strip()
        parsed = self._parse_json_object(content)
        return {
            "content": content,
            "parsed": parsed,
            "usage": response.get("usage") or {},
        }

    @staticmethod
    def _should_use_responses_api(*, model: str, llm_config: dict[str, Any] | None) -> bool:
        normalized_model = str(model or "").strip().lower()
        if normalized_model.endswith("-codex") or "-codex-" in normalized_model:
            return True
        config = llm_config or {}
        config_mode = str(config.get("api_mode") or "").strip().lower()
        return bool(config.get("use_responses_api", config.get("responses_api", False))) or config_mode == "responses"

    @staticmethod
    def _estimate_required_tokens(
        *,
        messages: list[dict[str, str]],
        llm_config: dict[str, Any] | None,
        extra_payload: dict[str, Any] | None,
    ) -> int:
        text = "\n".join(str(message.get("content") or "") for message in messages)
        input_estimate = max(1, (len(text) + 3) // 4)
        output_limit = 0
        for source in (extra_payload or {}, llm_config or {}):
            for key in ("max_completion_tokens", "max_output_tokens", "max_tokens"):
                try:
                    output_limit = max(output_limit, int(source.get(key) or 0))
                except Exception:
                    continue
        return max(1, input_estimate + output_limit)

    @staticmethod
    def _messages_to_responses_payload(messages: list[dict[str, str]]) -> tuple[str | None, Any]:
        instructions: str | None = None
        items: list[dict[str, Any]] = []
        for message in messages:
            role = str(message.get("role") or "user").strip().lower() or "user"
            content = str(message.get("content") or "")
            if role == "system" and instructions is None:
                instructions = content
                continue
            items.append(
                {
                    "role": role,
                    "content": [{"type": "input_text", "text": content}],
                }
            )
        if len(items) == 1 and items[0].get("role") == "user":
            content_items = items[0].get("content") or []
            if (
                isinstance(content_items, list)
                and len(content_items) == 1
                and isinstance(content_items[0], dict)
                and content_items[0].get("type") == "input_text"
            ):
                return instructions, str(content_items[0].get("text") or "")
        return instructions, items

    @staticmethod
    def _extract_responses_text(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        output_text = data.get("output_text")
        if isinstance(output_text, str) and output_text.strip():
            return output_text.strip()

        chunks: list[str] = []
        for item in data.get("output", []) or []:
            if not isinstance(item, dict):
                continue
            for content in item.get("content", []) or []:
                if not isinstance(content, dict):
                    continue
                text = content.get("text")
                if isinstance(text, str) and text:
                    chunks.append(text)
        return "\n".join(chunk.strip() for chunk in chunks if chunk.strip()).strip()

    @staticmethod
    def _parse_json_object(content: str) -> dict[str, Any]:
        text = str(content or "").strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        if not text:
            raise ValueError("LLM returned empty content; expected a JSON object")
        if text[0] != "{" or text[-1] != "}":
            start = text.find("{")
            end = text.rfind("}")
            if start >= 0 and end > start:
                text = text[start : end + 1]
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"LLM returned invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("LLM JSON response must be an object")
        return parsed

    @staticmethod
    def _provider_settings(entry: dict[str, Any], shared: dict[str, Any]) -> dict[str, Any]:
        settings = {**entry, **shared}
        for key in ("api_version", "thinking_level"):
            if key in entry:
                settings[key] = entry[key]
        return settings

    async def _select_provider(self, llm_config: dict[str, Any] | None = None) -> dict[str, Any]:
        """Select a provider entry with a usable API key."""
        if not llm_config:
            return await self._select_default_provider()

        candidate = {key: value for key, value in llm_config.items() if key != "config_list"}
        config_list = llm_config.get("config_list")
        if isinstance(config_list, list):
            first = next((entry for entry in config_list if isinstance(entry, dict)), None)
            if isinstance(first, dict):
                candidate = self._provider_settings(first, candidate)

        if candidate.get("api_type") and candidate.get("model"):
            from mozaiksai.core.adapters.llm_fallback import (
                DEFAULT_LLM_API_TYPE,
                resolve_model_api_key,
            )

            api_type = str(candidate["api_type"]).strip().lower()
            primary_api_type = os.getenv("LLM_PRIMARY_API_TYPE", DEFAULT_LLM_API_TYPE).strip().lower()
            api_key = resolve_model_api_key(
                api_type, candidate.get("api_key"), include_primary_key=api_type == primary_api_type,
            )
            if not api_key and api_type != "ollama":
                raise RuntimeError("No API key available for the selected capability provider")
            return {**candidate, "api_type": api_type, "api_key": api_key}

        default_provider = await self._select_default_provider()
        if candidate.get("api_type", default_provider.get("api_type")) != default_provider.get("api_type"):
            raise ValueError("An explicit provider override requires its model")
        return {**default_provider, **candidate}

    async def _select_default_provider(self) -> dict[str, Any]:
        """Select the default provider entry with a usable API key."""
        _, llm_config = await get_llm_config(cache=True)
        config_list = llm_config.get("config_list", [])
        if os.getenv("MOZAIKS_JOURNEY_GATEWAY_BASE_URL") is not None and len(config_list) != 1:
            raise ValueError("journey worker requires exactly one configured provider")
        for entry in config_list:
            if entry.get("model") and (entry.get("api_key") or entry.get("api_type") == "ollama"):
                shared = {key: value for key, value in llm_config.items() if key != "config_list"}
                return self._provider_settings(entry, shared)
        raise RuntimeError("No LLM provider available for capability execution")


_service: SimpleLLMCapabilityService | None = None


def get_general_capability_service() -> SimpleLLMCapabilityService:
    """Module-level singleton for the default single-call capability executor."""
    global _service
    if _service is None:
        _service = SimpleLLMCapabilityService()
    return _service


async def close_general_capability_service() -> None:
    """Close the runtime-owned singleton HTTP client during host shutdown."""
    global _service
    service, _service = _service, None
    if service is not None:
        await service.aclose()


__all__ = [
    "SimpleLLMCapabilityService",
    "close_general_capability_service",
    "get_general_capability_service",
]

