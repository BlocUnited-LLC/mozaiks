from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

_IMAGE_GENERATION_TOOL_PARAMS = {
    "quality",
    "size",
    "background",
    "output_format",
    "output_compression",
    "partial_images",
}


def _agent_media_config(agent_config: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(agent_config, Mapping):
        return {}
    raw = agent_config.get("image_generation")
    if isinstance(raw, Mapping):
        return dict(raw)
    if raw is True:
        return {}
    return {}


def image_generation_enabled(agent_config: Mapping[str, Any] | None) -> bool:
    if not isinstance(agent_config, Mapping):
        return False
    if bool(agent_config.get("image_generation_enabled")):
        return True
    return "image_generation" in agent_config and agent_config.get("image_generation") is not None


def provider_api_type(llm_config: Mapping[str, Any] | None) -> str:
    config_list = (llm_config or {}).get("config_list")
    if isinstance(config_list, list) and config_list and isinstance(config_list[0], Mapping):
        return str(config_list[0].get("api_type") or "openai").strip().lower()
    return "openai"


def prepare_llm_config_for_media(
    agent_config: Mapping[str, Any] | None,
    llm_config: dict[str, Any],
) -> dict[str, Any]:
    """Return an AG2 llm_config copy adjusted for declared media generation."""

    prepared = copy.deepcopy(llm_config or {})
    if not image_generation_enabled(agent_config):
        return prepared

    api_type = provider_api_type(prepared)
    if api_type == "openai":
        prepared["use_responses_api"] = True
        return prepared
    if api_type == "google":
        prepared.setdefault("response_modalities", ["TEXT", "IMAGE"])
        generation_config = _agent_media_config(agent_config)
        image_config = generation_config.get("image_config")
        if image_config is not None:
            prepared["image_config"] = image_config
        return prepared
    return prepared


def build_ag2_image_generation_tools(
    agent_config: Mapping[str, Any] | None,
    llm_config: Mapping[str, Any] | None,
    *,
    logger: Any | None = None,
    agent_name: str | None = None,
) -> list[Any]:
    """Return provider-appropriate AG2 image generation tools for an agent."""

    if not image_generation_enabled(agent_config):
        return []

    api_type = provider_api_type(llm_config)
    if api_type == "google":
        return []
    if api_type != "openai":
        if logger is not None:
            logger.warning(
                "[MEDIA] image_generation_enabled ignored for agent=%s provider=%s",
                agent_name or "<unknown>",
                api_type,
            )
        return []

    try:
        from ag2.tools import ImageGenerationTool
    except Exception as exc:
        if logger is not None:
            logger.warning(
                "[MEDIA] ImageGenerationTool unavailable for agent=%s: %s",
                agent_name or "<unknown>",
                exc,
            )
        return []

    tool_kwargs = {
        key: value
        for key, value in _agent_media_config(agent_config).items()
        if key in _IMAGE_GENERATION_TOOL_PARAMS and value is not None
    }
    return [ImageGenerationTool(**tool_kwargs)]


__all__ = [
    "build_ag2_image_generation_tools",
    "image_generation_enabled",
    "prepare_llm_config_for_media",
    "provider_api_type",
]
