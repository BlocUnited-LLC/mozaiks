from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

APP_VALIDATION_STRATEGIES: tuple[str, str, str] = ("e2b", "docker", "skip")

# Generated apps are checked inside one exact, locally inspected image. A tag
# can move between checks, so only the immutable ID is accepted.
APP_RUNTIME_IMAGE_ENV = "MOZAIKS_APP_RUNTIME_IMAGE_ID"
_APP_RUNTIME_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")

_STRATEGY_LABELS = {
    "e2b": "E2B Sandbox",
    "docker": "Docker Sandbox",
    "skip": "Skip Validation",
}

_STRATEGY_DESCRIPTIONS = {
    "e2b": "Run disposable pre-deploy build validation in E2B. Interactive previews use separate Studio sessions. Not a production hosting runtime.",
    "docker": "Run disposable build validation in Docker. Interactive previews use separate Studio sessions. Requires a running Docker daemon and a pinned local validator image ID.",
    "skip": "Do not execute build validation for this run. The app remains unverified; export and promotion are blocked.",
}


def normalize_app_validation_strategy(raw: Any) -> str | None:
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if not value:
        return None
    if value not in APP_VALIDATION_STRATEGIES:
        return None
    return value


def configured_app_runtime_image_id(env: Mapping[str, str] | None = None) -> str | None:
    """Return the operator's pinned validator image ID when it is well formed.

    This reads configuration only. The validation gates still inspect the
    image in the local Docker daemon before they use it.
    """
    env_map = os.environ if env is None else env
    image_id = str(env_map.get(APP_RUNTIME_IMAGE_ENV, "")).strip()
    return image_id if _APP_RUNTIME_IMAGE_ID.fullmatch(image_id) else None


def app_validation_setup_error(env: Mapping[str, str] | None = None) -> str | None:
    """Name the missing validator image when the operator requires Docker validation.

    Docker build validation and generated-app acceptance both run only in the
    pinned local image, so without it a build can only end unverified. The
    check applies to an explicit operator choice of Docker. Automatic
    resolution needs a daemon probe, and E2B validation runs on hosts that may
    have no local Docker; both keep reporting at validation.
    """
    env_map = os.environ if env is None else env
    if normalize_app_validation_strategy(env_map.get("MOZAIKS_APP_VALIDATION_STRATEGY")) != "docker":
        return None
    if configured_app_runtime_image_id(env_map) is not None:
        return None
    return (
        "The app build cannot continue: Docker validation is selected, but no app test "
        "image is configured, so this app could not be verified or exported. Build "
        "infra/docker/Dockerfile.preview from the Mozaiks source and set "
        f"{APP_RUNTIME_IMAGE_ENV} to its image ID (sha256:...). In a Mozaiks source "
        "checkout on Windows, scripts/run-studio.ps1 does both when it starts Studio."
    )


def docker_app_validation_available() -> bool:
    """Return True if the Docker CLI is installed and the daemon is reachable."""
    from mozaiksai.core.adapters.docker_sandbox import docker_available
    return docker_available()


def default_app_validation_strategy(
    *,
    env: dict[str, str] | None = None,
    docker_available: bool | None = None,
) -> tuple[str, str]:
    # A credential only makes the hosted provider available. It must never
    # silently turn a local build into a billable hosted validation run.
    if docker_available is None:
        docker_available = docker_app_validation_available()
    if docker_available:
        return "docker", "resolved from Docker daemon availability"
    return "skip", "resolved because no sandbox is available"


def resolve_app_validation_strategy(
    *,
    requested: Any = None,
    context_value: Any = None,
    env: dict[str, str] | None = None,
    docker_available: bool | None = None,
) -> tuple[str, str]:
    env_map = os.environ if env is None else env
    env_strategy = str(env_map.get("MOZAIKS_APP_VALIDATION_STRATEGY", "")).strip() or None

    for candidate, source in (
        (env_strategy, "environment"),
        (requested, "tool argument"),
        (context_value, "context variable"),
    ):
        if candidate is None:
            continue
        normalized = normalize_app_validation_strategy(candidate)
        if normalized is None:
            raise ValueError(
                f"Unsupported app validation strategy '{candidate}'. "
                f"Allowed values: e2b | docker | skip."
            )
        return normalized, f"resolved from {source}"

    return default_app_validation_strategy(
        env=env_map,  # type: ignore[arg-type]
        docker_available=docker_available,
    )


def build_app_validation_strategy_summary(
    *,
    env: dict[str, str] | None = None,
    docker_available: bool | None = None,
) -> dict[str, Any]:
    default_value, default_reason = resolve_app_validation_strategy(
        env=env,
        docker_available=docker_available,
    )
    options: list[dict[str, str]] = []
    for value in APP_VALIDATION_STRATEGIES:
        options.append(
            {
                "value": value,
                "label": _STRATEGY_LABELS[value],
                "description": _STRATEGY_DESCRIPTIONS[value],
            }
        )
    return {
        "allowed_values": list(APP_VALIDATION_STRATEGIES),
        "default_value": default_value,
        "default_reason": default_reason,
        "options": options,
    }


__all__ = [
    "APP_RUNTIME_IMAGE_ENV",
    "APP_VALIDATION_STRATEGIES",
    "app_validation_setup_error",
    "build_app_validation_strategy_summary",
    "configured_app_runtime_image_id",
    "default_app_validation_strategy",
    "docker_app_validation_available",
    "normalize_app_validation_strategy",
    "resolve_app_validation_strategy",
]
