"""Operator configuration behind Studio's fixed model choices.

Studio offers the model ids ``gemini`` and ``openai``. Builds, chats and
workspace policies store only those ids. The environment decides which provider
model, label and request options each id uses:

``MOZAIKS_STUDIO_GEMINI_MODEL`` / ``MOZAIKS_STUDIO_OPENAI_MODEL``
    Provider model id (``gemini-3.8-flash`` / ``gpt-6-luna``).
``MOZAIKS_STUDIO_GEMINI_LABEL`` / ``MOZAIKS_STUDIO_OPENAI_LABEL``
    Optional display label. Without it, known model ids have a built-in label
    and any other model shows its id.
``MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API``
    ``true`` or ``false``; selects OpenAI's Responses API.
``MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT``
    ``none``, ``low``, ``medium``, ``high``, ``xhigh`` or ``max``.

Request options default per model: ``gpt-6-luna`` is a reasoning model, so it
uses the Responses API with ``medium`` effort and no temperature. Other models
have no default options. Each variable overrides its own default.

Settings are read on every call, so a stored run bound to ``openai`` resumes
with the model ``openai`` names when it resumes. An invalid value fails closed:
the runtime refuses to start (see ``mozaiksai.core.startup.validation``) and
any call that resolves the model raises :class:`StudioModelConfigError`. A
setting is never replaced by its default once the operator has set it.
"""

from __future__ import annotations

import os
import re
from typing import Any, TypedDict, get_args

from mozaiksai.core.adapters.llm_fallback import require_active_model
from mozaiksai.core.session.build_binding import RefinementModel

_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REASONING_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
_DEFAULTS: dict[str, tuple[str, str]] = {
    "gemini": ("google", "gemini-3.8-flash"),
    "openai": ("openai", "gpt-6-luna"),
}
# Label and default request settings, written as their variables' values.
_KNOWN_MODELS: dict[str, tuple[str, dict[str, str]]] = {
    "gemini-3.8-flash": ("Gemini 3.8 Flash", {}),
    "gpt-6-luna": ("GPT-6 Luna", {"USE_RESPONSES_API": "true", "REASONING_EFFORT": "medium"}),
}


class StudioModelSpec(TypedDict):
    api_type: str
    model: str
    label: str
    options: dict[str, Any]


class StudioModelConfigError(ValueError):
    """An operator setting for a Studio model is invalid.

    Messages name the variable, never its value, in case a credential was
    pasted into the wrong setting.
    """


def _setting(name: str) -> str:
    return os.environ.get(name, "").strip()


def _openai_options(prefix: str, defaults: dict[str, str]) -> dict[str, Any]:
    # Same keys as stored LLMConfig provider entries and the LLM_* environment.
    # No temperature: OpenAI reasoning models reject it.
    def value(name: str) -> str:
        return (_setting(f"{prefix}_{name}") or defaults.get(name, "")).lower()

    options: dict[str, Any] = {}
    responses = value("USE_RESPONSES_API")
    if responses:
        if responses not in {"true", "false", "1", "0"}:
            raise StudioModelConfigError(f"{prefix}_USE_RESPONSES_API must be true or false.")
        options["use_responses_api"] = responses in {"true", "1"}
    effort = value("REASONING_EFFORT")
    if effort:
        if effort not in _REASONING_EFFORTS:
            raise StudioModelConfigError(
                f"{prefix}_REASONING_EFFORT must be one of {', '.join(_REASONING_EFFORTS)}."
            )
        if options.get("use_responses_api"):
            options["reasoning"] = {"effort": effort}
        else:
            options["reasoning_effort"] = effort
    return options


def studio_model_spec(model_id: RefinementModel) -> StudioModelSpec:
    """Resolve the provider, model, label and request options behind a Studio id."""
    if model_id not in _DEFAULTS:
        raise ValueError("Unknown refinement model")
    api_type, default_model = _DEFAULTS[model_id]
    prefix = f"MOZAIKS_STUDIO_{model_id.upper()}"
    model = _setting(f"{prefix}_MODEL") or default_model
    if not _MODEL_ID.fullmatch(model):
        raise StudioModelConfigError(
            f"{prefix}_MODEL must be a model id of at most 128 letters, digits, '.', '_', ':' or '-', "
            "starting with a letter or digit."
        )
    try:
        require_active_model(model)
    except ValueError as exc:
        raise StudioModelConfigError(f"{prefix}_MODEL: {exc}") from exc
    label, defaults = _KNOWN_MODELS.get(model, (model, {}))
    return {
        "api_type": api_type,
        "model": model,
        "label": _setting(f"{prefix}_LABEL") or label,
        "options": _openai_options(prefix, defaults) if api_type == "openai" else {},
    }


def validate_studio_model_settings() -> None:
    """Raise :class:`StudioModelConfigError` when any Studio model setting is invalid."""
    for model_id in get_args(RefinementModel):
        studio_model_spec(model_id)


__all__ = [
    "StudioModelConfigError",
    "StudioModelSpec",
    "studio_model_spec",
    "validate_studio_model_settings",
]
