"""Canonical app-bundle paths used by runtime, builders, and validators."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import PurePosixPath

APP_DATA_CONTRACT_PATH = "data/contract.json"
APP_DATA_MIGRATIONS_DIR = "data/migrations"
APP_SECURITY_SECRETS_PATH = "security/secrets.yaml"
APP_AUTH_CONFIG_PATH = "config/auth.yaml"
APP_REFINEMENT_POLICY_CONFIG_PATH = "config/refinement_policy.yaml"
APP_METRICS_CONFIG_PATH = "config/metrics.yaml"
APP_JOURNEY_CATALOG_PATH = "config/journeys.json"
APP_PROVENANCE_PATH = "provenance.yaml"

# Non-source bundle files preserved by artifact readers and contained validation.
APP_BINARY_ASSET_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".svg",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".pdf", ".mp3", ".mp4",
})

CANONICAL_APP_CONFIG_FILES = frozenset(
    {
        "config/ai.json",
        APP_AUTH_CONFIG_PATH,
        "config/asset_manifest.json",
        "config/integrations.yaml",
        APP_JOURNEY_CATALOG_PATH,
        APP_METRICS_CONFIG_PATH,
        # Read by the platform's profile-layout endpoint, which resolves
        # app_root / "config" / "profile.yaml" and falls back to "top_nav".
        # AppGenerator is told to write it ("this IS written to the generated
        # app as app/config/profile.yaml"), the runtime consumes it, and the
        # bundle scanner rejected it as noncanonical - failing every bundle
        # that followed the instruction.
        "config/profile.yaml",
        APP_REFINEMENT_POLICY_CONFIG_PATH,
        "config/shell.json",
        "config/subscriptions.yaml",
        "config/targets.json",
    }
)
CANONICAL_APP_ROOT_FILES = frozenset(
    {
        "Dockerfile",
        ".dockerignore",
        ".env.example",
        ".env.production.example",
        ".env.staging.example",
        "__init__.py",
        "app.json",
        APP_PROVENANCE_PATH,
        "deployment.manifest.json",
        "docker-compose.yml",
        "index.html",
        "package-lock.json",
        "package.json",
        "pnpm-lock.yaml",
        "pyproject.toml",
        "requirements.txt",
        "tsconfig.json",
        "vite.config.js",
        "vite.config.ts",
        "yarn.lock",
    }
)
CANONICAL_APP_ROOT_DIRS = frozenset(
    {
        "admin",
        "backend",
        "brand",
        ".github",
        ".mozaiks",  # pack provenance and framework metadata directory
        "config",
        "data",
        "dashboard",
        "modules",
        "refinement_harness",
        "security",
        "services",
        "ui",
    }
)

_CANONICAL_INTEGRATION_CONFIG_SUFFIX = ".yaml"
_SENSITIVE_CONFIG_TOKEN_RE = re.compile(
    r"(?:^|[._/-])(?:api[_-]?keys?|credentials?|passwords?|secrets?|tokens?)(?:[._/-]|$)",
    re.IGNORECASE,
)

DISALLOWED_LEGACY_APP_PATHS = frozenset(
    {
        "config/data.json",
        "config/llm.yaml",
        "config/secrets.yaml",
    }
)
DISALLOWED_LEGACY_APP_DIR_PREFIXES = frozenset(
    {
        "control_plane/",
        "config/data_migrations/",
        "services/data/",
        "services/security/",
    }
)


def normalize_app_path(raw_path: object) -> str:
    s = str(raw_path or "").replace("\\", "/").strip().lstrip("/")
    while s.startswith("./") or s.startswith("../"):
        s = s[3:] if s.startswith("../") else s[2:]
    return s


def is_safe_app_path(raw_path: object) -> bool:
    """Return whether a raw path is relative and contained by the app root."""

    path = str(raw_path or "").replace("\\", "/").strip()
    if not path or path.startswith("/") or "://" in path:
        return False
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part == ".." for part in pure.parts):
        return False
    return not (pure.parts and ":" in pure.parts[0])


def unsafe_app_paths(paths: Iterable[object]) -> list[str]:
    return sorted({str(path) for path in paths if not is_safe_app_path(path)})


def is_disallowed_legacy_app_path(path: str) -> bool:
    normalized = normalize_app_path(path)
    if normalized in DISALLOWED_LEGACY_APP_PATHS:
        return True
    return any(normalized.startswith(prefix) for prefix in DISALLOWED_LEGACY_APP_DIR_PREFIXES)


def is_sensitive_app_config_path(path: str) -> bool:
    normalized = normalize_app_path(path)
    if not normalized.startswith("config/"):
        return False
    return bool(_SENSITIVE_CONFIG_TOKEN_RE.search(normalized))


def is_canonical_app_config_path(path: str) -> bool:
    normalized = normalize_app_path(path)
    if not normalized.startswith("config/"):
        return True
    if is_sensitive_app_config_path(normalized):
        return False
    if normalized in CANONICAL_APP_CONFIG_FILES:
        return True
    if normalized.startswith("config/integrations/") and normalized.endswith(_CANONICAL_INTEGRATION_CONFIG_SUFFIX):
        return True
    return False


def disallowed_legacy_app_paths(paths: Iterable[str]) -> list[str]:
    return sorted({normalize_app_path(path) for path in paths if is_disallowed_legacy_app_path(path)})


def noncanonical_app_config_paths(paths: Iterable[str]) -> list[str]:
    return sorted(
        {
            normalize_app_path(path)
            for path in paths
            if normalize_app_path(path).startswith("config/")
            and not is_canonical_app_config_path(str(path))
        }
    )


def noncanonical_app_root_paths(paths: Iterable[str]) -> list[str]:
    invalid: set[str] = set()
    for path in paths:
        normalized = normalize_app_path(path)
        if not normalized:
            continue
        root = PurePosixPath(normalized).parts[0]
        if root in CANONICAL_APP_ROOT_DIRS:
            continue
        if normalized in CANONICAL_APP_ROOT_FILES:
            continue
        invalid.add(normalized)
    return sorted(invalid)


def page_schema_name(path: str) -> str | None:
    """Return the runtime schema key for a flat or nested app-relative page file."""
    parts = path.split("/")
    if parts[:2] != ["ui", "pages"]:
        return None
    if len(parts) == 3 and path.lower().endswith((".yaml", ".yml")):
        return PurePosixPath(parts[2]).stem
    if len(parts) == 4 and parts[3] in {"page.yaml", "page.yml"}:
        return parts[2]
    return None


def page_schema_sources(paths: Iterable[str]) -> dict[str, list[str]]:
    """Group physical page files by runtime key so collisions stay visible."""
    sources: dict[str, list[str]] = {}
    for path in paths:
        name = page_schema_name(path)
        if name:
            sources.setdefault(name, []).append(path)
    return sources


def app_bundle_workspace_path(path: str) -> str:
    """Map an exported bundle member into the canonical standalone workspace."""
    from mozaiksai.core.runtime.app.layout_registry import (
        ArtifactKind,
        PathScope,
        validate_registered_path,
    )

    if path.startswith(("app/", "workflows/", "build_context/")):
        return path
    try:
        validate_registered_path(path, None, PathScope.DEPLOYMENT_DERIVED)
        return path
    except ValueError:
        pass
    try:
        match = validate_registered_path(path, None, PathScope.APP_BUNDLE_ROOT)
        # The Refinement Engine reads an app's harness beside app/, not inside it.
        if match.family.kind in {ArtifactKind.APP_ROOT_SUPPORT, ArtifactKind.APP_REFINEMENT_HARNESS}:
            return path
    except ValueError:
        pass
    return f"app/{path}"


__all__ = [
    "app_bundle_workspace_path",
    "APP_DATA_CONTRACT_PATH",
    "APP_DATA_MIGRATIONS_DIR",
    "APP_AUTH_CONFIG_PATH",
    "APP_JOURNEY_CATALOG_PATH",
    "APP_PROVENANCE_PATH",
    "APP_REFINEMENT_POLICY_CONFIG_PATH",
    "APP_SECURITY_SECRETS_PATH",
    "CANONICAL_APP_CONFIG_FILES",
    "CANONICAL_APP_ROOT_DIRS",
    "CANONICAL_APP_ROOT_FILES",
    "DISALLOWED_LEGACY_APP_DIR_PREFIXES",
    "DISALLOWED_LEGACY_APP_PATHS",
    "disallowed_legacy_app_paths",
    "is_canonical_app_config_path",
    "is_disallowed_legacy_app_path",
    "is_safe_app_path",
    "is_sensitive_app_config_path",
    "noncanonical_app_config_paths",
    "noncanonical_app_root_paths",
    "normalize_app_path",
    "page_schema_name",
    "page_schema_sources",
    "unsafe_app_paths",
]
