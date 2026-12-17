"""Optional app provenance contract for Mozaiks app bundles."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from mozaiksai.core.runtime.app.paths import APP_PROVENANCE_PATH
from mozaiksai.source_revision import (
    RUNTIME_EXTRAS_PATTERN,
    RuntimeRevisionRefused,
    is_index_requirement_line,
    is_runtime_package_requirement_line,
    is_runtime_requirement_line,
    pinned_runtime_extras,
    recorded_runtime_refusal,
)
from mozaiksai.version import __version__

PROVENANCE_SCHEMA_VERSION = "mozaiks.provenance.v1"

AppProvenanceKind = Literal["generated", "imported", "hand_authored", "app_zero"]
AppProvenanceMode = Literal["factory", "cli", "import", "manual", "refinement"]

DEFAULT_APP_CONTRACTS: dict[str, str] = {
    "app": "mozaiks.app.v1",
    "asset_manifest": "mozaiks.asset_manifest.v1",
    "auth": "mozaiks.auth.v2",
    "dashboard": "mozaiks.dashboard.v1",
    "data": "mozaiks.data_contract.v1",
    "module": "mozaiks.module.v1",
    "provenance": PROVENANCE_SCHEMA_VERSION,
    "refinement_harness": "mozaiks.refinement_harness.v1",
    "security": "mozaiks.secrets.v1",
    "subscriptions": "mozaiks.subscriptions.v1",
    "workflow": "mozaiks.workflow.v1",
}

_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@+-]*$")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_VENDORED_RUNTIME_LINE = re.compile(rf"\./(vendor/mozaiks-[^/\\\s\[]+\.whl)(?:{RUNTIME_EXTRAS_PATTERN})?")
REQUIREMENTS_PATH = "requirements.txt"


class AppProvenanceLoadError(ValueError):
    """Raised when app/provenance.yaml is present but invalid."""


def _clean_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("value must be a string")
    text = value.strip()
    return text or None


def _clean_ref(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{field_name} must be non-empty")
    if not _REF_RE.match(text):
        raise ValueError(f"{field_name} contains unsupported characters")
    return text


def _clean_key(value: Any, *, field_name: str) -> str:
    text = _clean_ref(value, field_name=field_name).lower()
    if not _KEY_RE.match(text):
        raise ValueError(
            f"{field_name} must start with a lowercase letter and contain only lowercase "
            "letters, numbers, underscores, dots, or hyphens"
        )
    return text


def _clean_relative_path(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string path")
    raw = value.replace("\\", "/").strip()
    if not raw:
        raise ValueError(f"{field_name} must be a non-empty relative path")
    if raw.startswith("/"):
        raise ValueError(f"{field_name} must be relative, not absolute")
    if "://" in raw:
        raise ValueError(f"{field_name} must be an app-bundle path, not a URL")
    if raw.startswith("./"):
        raw = raw[2:]
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise ValueError(f"{field_name} must not escape the app bundle")
    if path.parts and ":" in path.parts[0]:
        raise ValueError(f"{field_name} must not include a drive or scheme")
    return str(path)


def _clean_unique_refs(value: Any, *, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list")
    result: list[str] = []
    for index, item in enumerate(value):
        ref = _clean_ref(item, field_name=f"{field_name}[{index}]")
        if ref not in result:
            result.append(ref)
    return result


class AppProvenanceRunRef(BaseModel):
    """One factory, CLI, import, manual, or refinement touchpoint."""

    model_config = ConfigDict(extra="forbid")

    mode: AppProvenanceMode
    mozaiks_ref: str | None = None
    workflow: str | None = None
    workflow_sequence: str | None = None
    build_id: str | None = None
    artifact_version_id: str | None = None
    app_context_version_id: str | None = None
    timestamp: str | None = None
    notes: str | None = None

    @field_validator(
        "mozaiks_ref",
        "workflow",
        "workflow_sequence",
        "build_id",
        "artifact_version_id",
        "app_context_version_id",
        "timestamp",
        "notes",
        mode="before",
    )
    @classmethod
    def _optional_text(cls, value: Any) -> str | None:
        return _clean_optional_text(value)


class AppProvenanceArtifactRefs(BaseModel):
    """Optional durable artifact/version references for factory-built apps."""

    model_config = ConfigDict(extra="forbid")

    generated_artifact_ids: list[str] = Field(default_factory=list)
    accepted_artifact_version_ids: list[str] = Field(default_factory=list)
    app_context_version_ids: list[str] = Field(default_factory=list)

    @field_validator(
        "generated_artifact_ids",
        "accepted_artifact_version_ids",
        "app_context_version_ids",
        mode="before",
    )
    @classmethod
    def _refs(cls, value: Any, info: Any) -> list[str]:
        return _clean_unique_refs(value, field_name=f"artifact_refs.{info.field_name}")


class AppProvenanceRuntime(BaseModel):
    """The exact Mozaiks runtime an exported app installs.

    ``pinned`` installs the public archive of ``revision`` from requirements.txt;
    ``vendored`` installs a wheel built from that revision and shipped in the bundle.
    """

    model_config = ConfigDict(extra="forbid")

    revision: str
    source: Literal["pinned", "vendored"]

    @field_validator("revision")
    @classmethod
    def _revision(cls, value: str) -> str:
        if not _COMMIT_RE.fullmatch(value):
            raise ValueError("runtime.revision must be a 40-character lowercase Git commit")
        return value


class AppProvenance(BaseModel):
    """Validated contents of ``app/provenance.yaml``."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["mozaiks.provenance.v1"] = "mozaiks.provenance.v1"
    app_kind: AppProvenanceKind = "hand_authored"
    created_with: AppProvenanceRunRef
    last_refined_with: AppProvenanceRunRef | None = None
    last_validated_with: AppProvenanceRunRef | None = None
    runtime: AppProvenanceRuntime | None = None
    contracts: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_APP_CONTRACTS))
    overlays: dict[str, str] = Field(default_factory=dict)
    artifact_refs: AppProvenanceArtifactRefs = Field(default_factory=AppProvenanceArtifactRefs)
    notes: list[str] = Field(default_factory=list)

    @field_validator("contracts", mode="before")
    @classmethod
    def _contracts(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("contracts must be a mapping")
        result: dict[str, str] = {}
        for raw_key, raw_ref in value.items():
            key = _clean_key(raw_key, field_name="contract key")
            result[key] = _clean_ref(raw_ref, field_name=f"contracts.{key}")
        return result

    @field_validator("overlays", mode="before")
    @classmethod
    def _overlays(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("overlays must be a mapping")
        result: dict[str, str] = {}
        for raw_key, raw_path in value.items():
            key = _clean_key(raw_key, field_name="overlay key")
            result[key] = _clean_relative_path(raw_path, field_name=f"overlays.{key}")
        return result

    @field_validator("notes", mode="before")
    @classmethod
    def _notes(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("notes must be a list")
        result: list[str] = []
        for index, item in enumerate(value):
            text = _clean_optional_text(item)
            if text is None:
                raise ValueError(f"notes[{index}] must be a non-empty string")
            result.append(text)
        return result


def current_mozaiks_package_ref() -> str:
    """Return a stable package-version provenance reference."""

    return f"package:{__version__}"


def resolve_build_timestamp(value: str | datetime | None = None) -> str:
    """Return one canonical UTC timestamp for generated build provenance."""

    if value is None:
        resolved = datetime.now(tz=UTC)
    elif isinstance(value, datetime):
        resolved = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("build_timestamp must be a non-empty ISO-8601 timestamp")
        try:
            resolved = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("build_timestamp must be a valid ISO-8601 timestamp") from exc
    else:
        raise ValueError("build_timestamp must be an ISO-8601 string or datetime")
    if resolved.tzinfo is None or resolved.utcoffset() is None:
        raise ValueError("build_timestamp must include a timezone offset")
    return resolved.astimezone(UTC).isoformat()


def build_default_app_provenance(
    *,
    app_kind: AppProvenanceKind = "hand_authored",
    created_mode: AppProvenanceMode = "cli",
    mozaiks_ref: str | None = None,
    workflow: str | None = None,
    workflow_sequence: str | None = None,
    build_id: str | None = None,
    artifact_version_id: str | None = None,
    app_context_version_id: str | None = None,
    timestamp: str | datetime | None = None,
    contracts: Mapping[str, str] | None = None,
    overlays: Mapping[str, str] | None = None,
    artifact_refs: Mapping[str, Any] | None = None,
    notes: list[str] | None = None,
) -> AppProvenance:
    """Build the default provenance document for a scaffolded or generated app."""

    merged_contracts = dict(DEFAULT_APP_CONTRACTS)
    if contracts:
        merged_contracts.update(dict(contracts))

    return cast(
        AppProvenance,
        AppProvenance.model_validate(
            {
                "schema_version": PROVENANCE_SCHEMA_VERSION,
                "app_kind": app_kind,
                "created_with": {
                    "mode": created_mode,
                    "mozaiks_ref": mozaiks_ref or current_mozaiks_package_ref(),
                    "workflow": workflow,
                    "workflow_sequence": workflow_sequence,
                    "build_id": build_id,
                    "artifact_version_id": artifact_version_id,
                    "app_context_version_id": app_context_version_id,
                    "timestamp": resolve_build_timestamp(timestamp),
                },
                "contracts": merged_contracts,
                "overlays": dict(overlays or {}),
                "artifact_refs": dict(artifact_refs or {}),
                "notes": notes or [],
            }
        ),
    )


def resolve_app_provenance_path(app_root: str | Path) -> Path:
    """Resolve the app-root-relative provenance path."""

    return Path(app_root) / APP_PROVENANCE_PATH


def dump_app_provenance_yaml(provenance: AppProvenance | Mapping[str, Any]) -> str:
    """Serialize app provenance to deterministic YAML."""

    model = (
        provenance
        if isinstance(provenance, AppProvenance)
        else AppProvenance.model_validate(dict(provenance))
    )
    payload = model.model_dump(mode="json", exclude_none=True)
    return cast(str, yaml.safe_dump(payload, allow_unicode=False, sort_keys=False))


def write_app_provenance(
    app_root: str | Path,
    provenance: AppProvenance | Mapping[str, Any],
) -> Path:
    """Write ``provenance.yaml`` under an app root."""

    path = resolve_app_provenance_path(app_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_app_provenance_yaml(provenance), encoding="utf-8")
    return path


def _parse_app_provenance_text(text: str) -> AppProvenance:
    try:
        raw = yaml.safe_load(text)
    except Exception as exc:
        raise AppProvenanceLoadError(f"Failed to read {APP_PROVENANCE_PATH}: {exc}") from exc

    if not isinstance(raw, dict):
        raise AppProvenanceLoadError(f"{APP_PROVENANCE_PATH} must be a YAML object")

    try:
        return cast(AppProvenance, AppProvenance.model_validate(raw))
    except ValidationError as exc:
        raise AppProvenanceLoadError(f"Invalid {APP_PROVENANCE_PATH}: {exc}") from exc


def load_app_provenance(app_root: str | Path, *, required: bool = False) -> AppProvenance | None:
    """Load optional ``provenance.yaml`` from an app root."""

    path = resolve_app_provenance_path(app_root)
    if not path.exists():
        if required:
            raise AppProvenanceLoadError(f"{APP_PROVENANCE_PATH} not found")
        return None

    try:
        text = path.read_text(encoding="utf-8")
    except Exception as exc:
        raise AppProvenanceLoadError(f"Failed to read {APP_PROVENANCE_PATH}: {exc}") from exc
    return _parse_app_provenance_text(text)


def set_app_provenance_runtime(text: str, runtime: AppProvenanceRuntime | None) -> str:
    """Return ``provenance.yaml`` text recording ``runtime``, or without one when ``None``.

    Text that already records exactly ``runtime`` is returned unchanged.
    Raises :class:`AppProvenanceLoadError` when ``text`` is not valid provenance.
    """

    provenance = _parse_app_provenance_text(text)
    if provenance.runtime == runtime:
        return text
    return dump_app_provenance_yaml(provenance.model_copy(update={"runtime": runtime}))


def _bundle_text(files: Mapping[str, str | bytes], path: str) -> str | None:
    value = files.get(path)
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return value if isinstance(value, str) else None


def read_bundle_runtime(files: Mapping[str, str | bytes]) -> AppProvenanceRuntime:
    """Return the runtime an app bundle installs, refused unless its files agree.

    ``files`` maps app-root-relative paths to contents. The bundle must record
    ``runtime`` in provenance.yaml, and requirements.txt must install exactly
    that runtime: the archive line of a pinned revision, or the one shipped
    wheel of a vendored one, either with optional extras such as ``[azure]``.
    Every other line must install a package by name from the package index
    and must not name a package that is part of Mozaiks itself, such as
    ``mozaiksai``. This limits where the app's packages come from; it does not
    stop an index package from writing into Mozaiks files, or the app's own
    code from changing Mozaiks once imported. A build that could not pin a
    runtime is refused with the reason it recorded in requirements.txt.
    """

    requirements = _bundle_text(files, REQUIREMENTS_PATH)
    recorded = recorded_runtime_refusal(requirements) if requirements is not None else None
    text = _bundle_text(files, APP_PROVENANCE_PATH)
    if text is None:
        if recorded is not None:
            raise recorded
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the bundle has no provenance.yaml")
    try:
        runtime = _parse_app_provenance_text(text).runtime
    except AppProvenanceLoadError as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "provenance.yaml is invalid") from exc
    if runtime is None:
        if recorded is not None:
            raise recorded
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_UNKNOWN", "the bundle records no runtime revision", reason="built_before_pinning",
        )
    if requirements is None:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the bundle has no requirements.txt")
    outside = [
        line.strip() for line in requirements.splitlines()
        if not is_runtime_requirement_line(line) and not is_index_requirement_line(line)
    ]
    if outside:
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_UNKNOWN", f"requirements.txt installs from outside the package index: {outside[0]}",
            reason="requirement_outside_index",
        )
    shadowing = [line.strip() for line in requirements.splitlines() if is_runtime_package_requirement_line(line)]
    if shadowing:
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_UNKNOWN", f"requirements.txt names a Mozaiks package: {shadowing[0]}",
            reason="requirement_names_runtime_package",
        )
    lines = [line.strip() for line in requirements.splitlines() if is_runtime_requirement_line(line)]
    if runtime.source == "pinned":
        if len(lines) != 1 or pinned_runtime_extras(lines[0], runtime.revision) is None:
            raise RuntimeRevisionRefused(
                "RUNTIME_REVISION_UNKNOWN", "requirements.txt does not install the recorded runtime revision",
            )
        return runtime
    match = _VENDORED_RUNTIME_LINE.fullmatch(lines[0]) if len(lines) == 1 else None
    if match is None:
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_UNKNOWN", "requirements.txt does not install one vendored runtime wheel",
        )
    if match.group(1) not in files:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the vendored runtime wheel is missing")
    return runtime


__all__ = [
    "DEFAULT_APP_CONTRACTS",
    "PROVENANCE_SCHEMA_VERSION",
    "AppProvenance",
    "AppProvenanceArtifactRefs",
    "AppProvenanceKind",
    "AppProvenanceLoadError",
    "AppProvenanceMode",
    "AppProvenanceRunRef",
    "AppProvenanceRuntime",
    "REQUIREMENTS_PATH",
    "build_default_app_provenance",
    "current_mozaiks_package_ref",
    "dump_app_provenance_yaml",
    "load_app_provenance",
    "read_bundle_runtime",
    "resolve_app_provenance_path",
    "set_app_provenance_runtime",
    "write_app_provenance",
]
