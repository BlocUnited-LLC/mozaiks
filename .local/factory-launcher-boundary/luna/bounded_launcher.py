"""Preflight for the isolated, explicitly capped Factory launcher.

This module is used by the qualification carrier only. Studio's ordinary
resolver does not infer a budget policy from model-provider configuration.
"""
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class BoundedChatProfile:
    model: str
    base_url: str
    output_tokens: int
    reasoning_effort: str | None = None

    def __post_init__(self):
        url = urlsplit(self.base_url)
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username is not None or url.password is not None
                or url.query or url.fragment or url.path.rstrip("/") != "/v1"
                or not self.model or type(self.output_tokens) is not int or self.output_tokens <= 0):
            raise ValueError("Invalid bounded Chat Completions profile")


def _check_route(profile, label, options):
    entries = options.get("config_list")
    if entries is not None:
        if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
            raise ValueError(f"{label}: bounded route requires exactly one provider")
        entry = entries[0]
    else:
        entry = options

    if (entry.get("api_type") != "openai" or entry.get("model") != profile.model
            or any(config.get(key, False) is not False
                   for config in (options, entry) for key in ("use_responses_api", "responses_api"))):
        raise ValueError(f"{label}: bounded route requires the pinned Chat Completions model")
    if entry.get("base_url") != profile.base_url:
        raise ValueError(f"{label}: bounded route requires the explicit gateway endpoint")
    if entries is not None and "base_url" in options and options["base_url"] != profile.base_url:
        raise ValueError(f"{label}: conflicting gateway endpoint")

    layers = (options, entry) if entries is not None else (entry,)
    for key, expected in (("max_completion_tokens", profile.output_tokens), ("max_retries", 0)):
        values = [layer[key] for layer in layers if key in layer]
        if not values or any(type(value) is not int or value != expected for value in values):
            raise ValueError(f"{label}: bounded route has an invalid {key}")
    if profile.reasoning_effort is not None and entry.get("reasoning_effort", options.get("reasoning_effort")) != profile.reasoning_effort:
        raise ValueError(f"{label}: bounded route requires the pinned reasoning effort")
    if any(key in layer for layer in layers for key in ("max_tokens", "max_output_tokens")):
        raise ValueError(f"{label}: bounded route has multiple or incompatible output limits")


async def launch_with_preflight(profile, *, build, scope, coding, launch):
    """Validate all resolved lanes before invoking the supplied launch callback."""
    if profile is not None:
        for label, options in (("build", build), ("scope", scope), ("coding", coding)):
            _check_route(profile, label, options)
    return await launch()
