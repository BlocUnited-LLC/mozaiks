from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from .models import (
    BuildRecord,
    BuildRecordStatus,
    BuildRecordValidationStatus,
)
from .store import BuildRecordStore, get_artifact_store

if TYPE_CHECKING:
    from mozaiksai.core.session.build_binding import RunBuildBinding

logger = logging.getLogger(__name__)


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "model_dump"):
        try:
            return value.model_dump(mode="python")
        except Exception as exc:
            logger.warning("ARTIFACT_SUMMARY_SERIALIZE_FAILED type=%s: %s", type(value).__name__, exc)
            return str(value)
    return str(value)


def _summary_bytes(summary_payload: Any) -> bytes:
    return json.dumps(
        summary_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=_json_default,
    ).encode("utf-8")


def extract_summary_payload(artifact: BuildRecord | Mapping[str, Any] | None) -> Any:
    if artifact is None:
        return None
    commit_metadata = getattr(artifact, "commit_metadata", None)
    metadata = getattr(commit_metadata, "metadata", None)
    if isinstance(metadata, dict):
        return metadata.get("summary_payload")
    if isinstance(artifact, Mapping):
        raw_commit = artifact.get("commit_metadata")
        if isinstance(raw_commit, Mapping):
            raw_metadata = raw_commit.get("metadata")
            if isinstance(raw_metadata, Mapping):
                return raw_metadata.get("summary_payload")
    return None


def verified_summary_payload(record: BuildRecord) -> dict[str, Any]:
    """Read a structured summary only when its bytes match the recorded manifest."""
    payload = extract_summary_payload(record)
    if not isinstance(payload, dict) or len(record.files_manifest) != 1:
        raise ValueError("Build record is missing its structured summary or manifest")
    entry = record.files_manifest[0]
    data = _summary_bytes(payload)
    if (entry.path != f"{record.build_key}.json" or entry.size_bytes != len(data)
            or entry.sha256 != hashlib.sha256(data).hexdigest()):
        raise ValueError("Stored summary does not match the build record manifest")
    return payload


async def resolve_latest_artifact_version_refs(
    *,
    app_id: str,
    artifact_kinds: Iterable[str],
    artifact_key_by_kind: Mapping[str, str] | None = None,
    artifact_store: BuildRecordStore | None = None,
) -> dict[str, str]:
    resolved_app_id = str(app_id or "").strip()
    if not resolved_app_id:
        raise ValueError("app_id is required")

    store = artifact_store or get_artifact_store()
    resolved_refs: dict[str, str] = {}
    seen_kinds: set[str] = set()

    for raw_kind in artifact_kinds:
        artifact_kind = str(raw_kind or "").strip()
        if not artifact_kind or artifact_kind in seen_kinds:
            continue
        seen_kinds.add(artifact_kind)

        artifact_key = str((artifact_key_by_kind or {}).get(artifact_kind) or artifact_kind).strip() or None
        versions = await store.list_build_records(
            app_id=resolved_app_id,
            build_family=artifact_kind,
            build_key=artifact_key,
            lifecycle_status=BuildRecordStatus.CURRENT,
            limit=1,
        )
        if not versions and artifact_key is not None:
            versions = await store.list_build_records(
                app_id=resolved_app_id,
                build_family=artifact_kind,
                lifecycle_status=BuildRecordStatus.CURRENT,
                limit=1,
            )
        if versions:
            resolved_refs[artifact_kind] = versions[0].id
        else:
            logger.debug(
                "[ARTIFACTS] No CURRENT version found for kind=%r app=%s — "
                "canonical input absent (first-run or all versions are DRAFT/STALE).",
                artifact_kind,
                resolved_app_id,
            )

    return resolved_refs


async def persist_summary_artifact(
    *,
    app_id: str,
    artifact_kind: str,
    summary_payload: Any,
    source_workflow: str | None = None,
    source_chat_id: str | None = None,
    author_user_id: str | None = None,
    artifact_key: str | None = None,
    message: str | None = None,
    revision_mode: bool = False,
    draft_only: bool = False,
    parent_version_id: str | None = None,
    resolve_current_parent: bool = True,
    canonical_inputs_version: Mapping[str, str] | None = None,
    input_artifact_kinds: Iterable[str] | None = None,
    build_binding: RunBuildBinding | None = None,
    artifact_store: BuildRecordStore | None = None,
) -> BuildRecord:
    resolved_app_id = str(app_id or "").strip()
    resolved_artifact_kind = str(artifact_kind or "").strip()
    resolved_artifact_key = str(artifact_key or artifact_kind or "").strip()
    if not resolved_app_id:
        raise ValueError("app_id is required")
    if not resolved_artifact_kind:
        raise ValueError("artifact_kind is required")
    if not resolved_artifact_key:
        raise ValueError("artifact_key is required")

    if build_binding is not None and build_binding.target_app_id != resolved_app_id:
        raise ValueError("Build binding does not match summary target")
    store = artifact_store or get_artifact_store()
    resolved_parent_version_id = str(parent_version_id or "").strip() or None
    if not resolved_parent_version_id and resolve_current_parent:
        prior_versions = await store.list_build_records(
            app_id=resolved_app_id,
            build_family=resolved_artifact_kind,
            build_key=resolved_artifact_key,
            lifecycle_status=BuildRecordStatus.CURRENT,
            limit=1,
        )
        if prior_versions:
            resolved_parent_version_id = prior_versions[0].id

    resolved_inputs = await resolve_latest_artifact_version_refs(
        app_id=resolved_app_id,
        artifact_kinds=input_artifact_kinds or (),
        artifact_store=store,
    )
    for input_kind, version_id in dict(canonical_inputs_version or {}).items():
        normalized_kind = str(input_kind or "").strip()
        normalized_version_id = str(version_id or "").strip()
        if normalized_kind and normalized_version_id:
            resolved_inputs[normalized_kind] = normalized_version_id

    summary_bytes = _summary_bytes(summary_payload)
    lifecycle_status = (
        BuildRecordStatus.DRAFT
        if draft_only or (revision_mode and resolved_parent_version_id)
        else BuildRecordStatus.CURRENT
    )
    summary_file_name = f"{resolved_artifact_key}.json"

    return await store.create_build_record(
        app_id=resolved_app_id,
        build_family=resolved_artifact_kind,
        build_key=resolved_artifact_key,
        parent_build_record_id=resolved_parent_version_id,
        canonical_inputs_version=resolved_inputs,
        files_manifest=[
            {
                "path": summary_file_name,
                "sha256": hashlib.sha256(summary_bytes).hexdigest(),
                "size_bytes": len(summary_bytes),
                "content_type": "application/json",
            }
        ],
        source_workflow=source_workflow,
        source_chat_id=source_chat_id,
        lifecycle_status=lifecycle_status,
        validation_status=BuildRecordValidationStatus.SKIPPED,
        commit_metadata={
            "message": message or f"{source_workflow or 'summary'}: {resolved_artifact_kind}",
            "author_user_id": author_user_id,
            "source_workflow": source_workflow,
            "source_chat_id": source_chat_id,
            "metadata": {
                "summary_payload": summary_payload,
                "summary_format": "json",
                **(build_binding.model_dump() if build_binding is not None else {}),
            },
        },
    )


__all__ = [
    "extract_summary_payload",
    "verified_summary_payload",
    "persist_summary_artifact",
    "resolve_latest_artifact_version_refs",
]
