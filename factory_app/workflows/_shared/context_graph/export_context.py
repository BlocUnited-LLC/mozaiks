"""Publish verified export sources through the existing AppContext index owner."""
from __future__ import annotations

from typing import Any

from factory_app.workflows._shared.artifact_bundle import read_artifact_bundle
from factory_app.workflows._shared.workflow_integration import canonical_workflow_file_map
from mozaiksai.control_plane.app_intelligence import register_app_intelligence_context
from mozaiksai.core.app_context.indexer import index_file_map, merge_app_context_indexes
from mozaiksai.core.app_context.models import AppContextMode, ArtifactRef
from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.validation.compilation_inputs import record_build_binding


def _verified_workflow_identity(record: BuildRecord, app: BuildRecord | None = None) -> None:
    binding = record_build_binding(record)
    if (record.build_family != "workflow_bundle" or record.source_workflow != "AgentGenerator"
            or not record.source_chat_id or record.commit_metadata.source_workflow != record.source_workflow
            or record.commit_metadata.source_chat_id != record.source_chat_id
            or not record.commit_metadata.author_user_id
            or binding.target_app_id != record.app_id
            or record.lifecycle_status not in {"draft", "current", "superseded", "stale"}
            or record.validation_status == "failed"):
        raise ValueError("Workflow context source has no valid export provenance")
    if app is not None:
        app_binding = record_build_binding(app)
        if (app.build_family != "app_bundle" or app.source_workflow != "AppGenerator"
                or not app.source_chat_id or app.commit_metadata.source_workflow != app.source_workflow
                or app.commit_metadata.source_chat_id != app.source_chat_id or record.app_id != app.app_id
                or app_binding.target_app_id != app.app_id
                or record.commit_metadata.author_user_id != app.commit_metadata.author_user_id
                or binding.build_registry_id != app_binding.build_registry_id
                or binding.target_app_id != app_binding.target_app_id):
            raise ValueError("Pinned workflow context belongs to another app, owner or registry")


def _empty_partition(record: BuildRecord) -> bool:
    metadata = record.commit_metadata.metadata
    catalog = metadata.get("workflow_integration_metadata") or {}
    return (not record.files_manifest and metadata.get("workflow_registry") is None and metadata.get("workflow_registry_sha256") is None
            and catalog.get("workflows") == [] and catalog.get("primary_workflow") is None
            and (metadata.get("workflow_plan_review") or {}).get("status") in {"approved", "not_required"})


async def app_bundle_context_sources(app: BuildRecord, artifact_store: Any):
    """Resolve only the workflow version the saved app actually declares as input."""
    pin = getattr(app, "canonical_inputs_version", {}).get("workflow_bundle")
    if not pin:
        return None, []
    record = await artifact_store.get_build_record(app_id=app.app_id, build_record_id=pin)
    if record is None:
        raise ValueError("The exact workflow context input is unavailable")
    workflow = BuildRecord.model_validate(record)
    if workflow.id != pin:
        raise ValueError("The workflow context input ID does not match")
    _verified_workflow_identity(workflow, app)
    files, diagnostics = await read_artifact_bundle(app)
    if any(item.get("blocking") for item in diagnostics):
        raise ValueError("App context archive contains unsupported source entries")
    app_index = index_file_map(app_id=app.app_id, artifact_version_id=app.id, artifact_kind="app_bundle",
                               artifact_key=app.build_key, file_map=files, source="verified_app_export")
    if _empty_partition(workflow):
        return app_index, [ArtifactRef(artifact_kind="workflow_bundle", artifact_key=workflow.build_key,
            artifact_version_id=workflow.id, lifecycle_status=workflow.lifecycle_status.value)]
    mounted = canonical_workflow_file_map(workflow)
    workflow_index = index_file_map(app_id=workflow.app_id, artifact_version_id=workflow.id,
        artifact_kind="workflow_bundle", artifact_key=workflow.build_key, file_map=mounted, source="verified_workflow_export")
    return merge_app_context_indexes(app_index, [workflow_index]), [ArtifactRef(
        artifact_kind="workflow_bundle", artifact_key=workflow.build_key, artifact_version_id=workflow.id,
        lifecycle_status=workflow.lifecycle_status.value, source_ref_id=workflow_index.source_ref.source_ref_id,
    )]


async def publish_workflow_bundle_context(record: BuildRecord, artifact_store: Any):
    """Persist an explicitly partial workflow projection without replacing current app context."""
    record = BuildRecord.model_validate(record)
    _verified_workflow_identity(record)
    if _empty_partition(record):
        return None
    index = index_file_map(app_id=record.app_id, artifact_version_id=record.id, artifact_kind="workflow_bundle",
        artifact_key=record.build_key, file_map=canonical_workflow_file_map(record), source="verified_workflow_export")
    return await register_app_intelligence_context(source_index=index, artifact_store=artifact_store,
        source_workflow=record.source_workflow, source_chat_id=record.source_chat_id, mode=AppContextMode.HYBRID,
        make_current=False, context_version_id=f"workflow_context_{record.id}", additional_artifact_refs=[ArtifactRef(
            artifact_kind="workflow_bundle", artifact_key=record.build_key, artifact_version_id=record.id,
            lifecycle_status=record.lifecycle_status.value, source_ref_id=index.source_ref.source_ref_id,
        )])
