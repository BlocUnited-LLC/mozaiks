"""Exact, read-only provenance of a stock Factory full rebuild. Never grants a launch."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from factory_app.workflows._shared.workflow_integration import (
    is_approved_empty_workflow_partition,
    require_workflow_bundle_provenance,
)
from factory_app.workflows.AgentGenerator.tools.pack_metadata import registry_sha256
from factory_app.workflows.DesignDocs.tools.save_design_doc import verified_design_summary
from mozaiksai.core.artifacts.models import BuildRecord, resolve_canonical_bundle_entry
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.validation.compilation_inputs import record_build_binding
from mozaiksai.core.workflow.context.frozen import detach

Load = Callable[..., Awaitable[BuildRecord | None]]
_PRODUCERS = {
    "concept": "ValueEngine", "theme_capture": "ThemeCapture", "design_docs": "DesignDocs",
    "subscription_contract": "SubscriptionContractDesigner", "workflow_bundle": "AgentGenerator",
    "app_bundle": "AppGenerator",
}


@dataclass(frozen=True)
class RebuildInputs:
    refs: tuple[tuple[str, str], ...]
    absent: tuple[str, ...]
    sha256: str


async def _owned(load: Load, binding: RunBuildBinding, owner: str, family: str, key: str | None) -> BuildRecord:
    if not owner or not isinstance(key, str) or not key.strip():
        raise ValueError(f"Missing exact {family} input")
    row = await load(app_id=binding.target_app_id, build_record_id=key)
    if (row is None or row.id != key or row.app_id != binding.target_app_id or row.build_family != family
            or (family != "workflow_bundle" and row.build_key != family)
            or row.lifecycle_status not in {"draft", "current"} or row.stale_at or row.invalidation_reason
            or row.invalidated_by_build_record_id or row.validation_status == "failed"
            or not row.source_chat_id or row.commit_metadata.source_chat_id != row.source_chat_id
            or row.source_workflow != _PRODUCERS[family] or row.commit_metadata.source_workflow != row.source_workflow
            or row.commit_metadata.author_user_id != owner or record_build_binding(row) != binding):
        raise ValueError(f"Invalid {family} rebuild provenance")
    return row


async def approved_concept(
    load: Load, binding: RunBuildBinding, owner: str, key: str | None,
) -> tuple[BuildRecord, dict[str, Any]]:
    concept = await _owned(load, binding, owner, "concept", key)
    approved = verified_summary_payload(concept)
    if (approved.get("status") != "approved" or not approved.get("review_id")
            or approved.get("app_id") != binding.target_app_id or approved.get("build_id") != binding.build_id
            or approved.get("build_registry_id") != binding.build_registry_id or concept.canonical_inputs_version):
        raise ValueError("Concept does not carry this build's approval")
    return concept, approved


async def reviewed_generator_inputs(
    load: Load, binding: RunBuildBinding, owner: str, *, design_id: str | None, subscription_id: str | None,
) -> tuple[BuildRecord, BuildRecord, BuildRecord]:
    """Read the same immutable inputs at retry admission and final rebuild verification."""
    design = await _owned(load, binding, owner, "design_docs", design_id)
    verified_design_summary(design, user_id=owner, build_id=binding.build_id)
    concept, _ = await approved_concept(load, binding, owner, design.canonical_inputs_version.get("concept"))
    subscription = await _owned(load, binding, owner, "subscription_contract", subscription_id)
    verified_summary_payload(subscription)
    if (design.canonical_inputs_version != {"concept": concept.id}
            or subscription.canonical_inputs_version != {"concept": concept.id, "design_docs": design.id}):
        raise ValueError("Rebuild inputs do not share the approved concept and design")
    return concept, design, subscription


async def _chain(load: Load, binding: RunBuildBinding, owner: str, refs: dict[str, str], *,
                 archive_sha256: str, source_chat_id: str, theme_absent: bool,
                 export_context: Any = None) -> tuple[dict[str, str], str]:
    """Follow the reviewed design, then require every redundant edge to agree."""
    concept, design, subscription = await reviewed_generator_inputs(
        load, binding, owner, design_id=refs.get("design_docs"), subscription_id=refs.get("subscription_contract"),
    )
    workflow = await _owned(load, binding, owner, "workflow_bundle", refs.get("workflow_bundle"))
    require_workflow_bundle_provenance(workflow)
    workflow_meta = workflow.commit_metadata.metadata
    review = workflow_meta.get("workflow_plan_review")
    registry = workflow_meta.get("workflow_registry")
    if (not isinstance(review, dict) or not review.get("review_id") or not review.get("selection_hash")
            or workflow_meta.get("workflow_name") != workflow.build_key):
        raise ValueError("Missing workflow plan review")
    if not is_approved_empty_workflow_partition(workflow):
        if (review.get("status") != "approved" or not workflow.files_manifest
                or not isinstance(registry, dict) or not registry.get("workflows")
                or registry_sha256(registry) != workflow_meta.get("workflow_registry_sha256")):
            raise ValueError("Workflow registry or reviewed plan changed")
    if workflow.canonical_inputs_version != {"design_docs": design.id, "subscription_contract": subscription.id}:
        raise ValueError("Rebuild inputs do not share the approved concept and design")
    rows = [concept, design, subscription, workflow]
    if not theme_absent:
        theme = await _owned(load, binding, owner, "theme_capture", refs.get("theme_capture"))
        payload = verified_summary_payload(theme)
        if (theme.canonical_inputs_version != {"concept": concept.id} or payload.get("app_id") != binding.target_app_id
                or payload.get("build_id") != binding.build_id or payload.get("build_registry_id") != binding.build_registry_id
                or payload.get("chat_id") != theme.source_chat_id or not payload.get("theme_config")):
            raise ValueError("ThemeCapture does not match the reviewed build")
        if export_context is not None and (
            export_context.get("theme_capture_artifact_version_id") != theme.id
            or detach(export_context.get("captured_theme_config")) != payload["theme_config"]
        ):
            raise ValueError("Captured theme differs from its pinned input")
        rows.append(theme)
    pins = {row.build_family: row.id for row in rows}
    if not refs.items() <= pins.items() or not source_chat_id:
        raise ValueError("Rebuild input set differs from the saved graph")
    # Exclude mutable lifecycle/timestamps. The Studio baseline fences them independently.
    content = [binding.model_dump(mode="json"), owner, archive_sha256, source_chat_id, theme_absent, review,
               workflow_meta.get("workflow_registry_sha256"), workflow_meta.get("workflow_integration_metadata"), [
        row.model_dump(mode="json", include={
            "id", "build_family", "build_key", "lineage_root_id", "version_number", "parent_build_record_id",
            "source_chat_id", "canonical_inputs_version", "files_manifest",
        }) for row in rows
    ]]
    raw = json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return pins, hashlib.sha256(raw.encode()).hexdigest()


async def capture_rebuild_inputs(
    context: Any, *, binding: RunBuildBinding, owner: str, source_chat_id: str, archive_sha256: str,
    refs: dict[str, str], load: Load,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Record explicit absence only for both resolved null theme projections."""
    absent = "theme_capture" not in refs
    if absent:
        if (any(context.get(key, False) is not None for key in ("captured_theme_config", "theme_capture_artifact_version_id"))
                or await BuilderArtifactStore().has_theme_capture(app_id=binding.target_app_id)):
            raise ValueError("Missing or ambiguous theme provenance")
    pins, digest = await _chain(load, binding, owner, refs, source_chat_id=source_chat_id,
                                archive_sha256=archive_sha256, theme_absent=absent, export_context=context)
    return pins, {"absent": ["theme_capture"] if absent else [], "sha256": digest}


async def verify_rebuild_inputs(
    *, binding: RunBuildBinding, owner: str, source_chat_id: str, artifact_version_id: str, load: Load,
) -> RebuildInputs:
    """Recompute from exact IDs at proposal, confirmation and under Studio's transaction."""
    app = await _owned(load, binding, owner, "app_bundle", artifact_version_id)
    meta = app.commit_metadata.metadata
    proof = meta.get("rebuild_inputs")
    acceptance = meta.get("app_bundle_acceptance")
    check = acceptance.get("workflow_integration") if isinstance(acceptance, dict) else None
    if (app.source_chat_id != source_chat_id or app.validation_status != "passed"
            or not isinstance(proof, dict) or proof.get("absent") not in ([], ["theme_capture"])
            or not isinstance(check, dict) or check.get("passed") is not True
            or not isinstance(check.get("metadata"), dict)
            or check["metadata"].get("source_artifact_version_id") != app.canonical_inputs_version.get("workflow_bundle")):
        raise ValueError("Missing stock build provenance")
    archive_sha256 = resolve_canonical_bundle_entry(app).sha256
    if not archive_sha256:
        raise ValueError("Missing stock build archive digest")
    pins, digest = await _chain(load, binding, owner, app.canonical_inputs_version, source_chat_id=source_chat_id,
                                archive_sha256=archive_sha256, theme_absent=bool(proof["absent"]))
    if pins != app.canonical_inputs_version or digest != proof.get("sha256"):
        raise ValueError("Exported rebuild inputs changed")
    return RebuildInputs(tuple(sorted({**pins, "app_bundle": app.id}.items())), tuple(proof["absent"]), digest)
