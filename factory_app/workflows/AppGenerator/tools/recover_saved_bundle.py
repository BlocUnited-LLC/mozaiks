"""Finish validation and stage an owner's retained genesis build without running a workflow."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import mkdtemp
from typing import Any

from factory_app.workflows._shared.artifact_bundle import read_artifact_bundle
from factory_app.workflows._shared.export_inputs import (
    load_pinned_input_record,
    verify_subscription_design_input,
)
from factory_app.workflows._shared.pack_selection import validate_reviewed_pack_choices
from factory_app.workflows._shared.workflow_integration import (
    workflow_integration_metadata_from_artifact,
)
from factory_app.workflows.AppGenerator.tools.app_validation import (
    validate_materialized_app_bundle,
    validation_files_digest,
)
from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map
from factory_app.workflows.AppGenerator.tools.export_app_code import resolve_export_gate
from factory_app.workflows.AppGenerator.tools.generate_and_download import (
    _register_app_bundle_artifact_version,
    _resolve_app_output_dir,
    apply_runtime_pin,
    archive_bundle,
    write_bundle_files,
)
from factory_app.workflows.AppGenerator.tools.studio_validation import finish_studio_validation
from factory_app.workflows.AppGenerator.tools.task_integrity import settled_task_snapshot
from factory_app.workflows.DesignDocs.tools.save_design_doc import (
    _experience_spec_to_yaml,
    verified_design_summary,
    verify_design_projections,
)
from mozaiksai.control_plane.contracts import safe_artifact_relpath
from mozaiksai.core.artifacts import get_artifact_store
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge


def _saved_files(session: dict[str, Any], binding: RunBuildBinding, owner: str, host: str) -> dict[str, str]:
    if (binding.phase != "genesis" or session.get("run_build_binding") != binding.model_dump()
            or not owner or session.get("user_id") != owner or not host or session.get("app_id") != host
            or not session.get("_id") or session.get("chat_id") != session["_id"]
            or session.get("workflow_name") != "AppGenerator" or session.get("status") != 2
            or session.get("artifact_version_id") or session.get("app_plan_outcome") != "ready"
            or session.get("app_assembly_status") != "passed" or session.get("app_task_batch_status") != "completed"):
        raise ValueError("Saved source must be the owner's failed, assembled genesis AppGenerator run")
    settled_task_snapshot(session)
    files = session.get("generated_files")
    if (not isinstance(files, dict) or "app.json" not in files
            or any(not isinstance(path, str) or safe_artifact_relpath(path) != path or not isinstance(body, str)
                   for path, body in files.items())
            or len(files) != len({path.casefold() for path in files})
            or (session.get("app_validation_fingerprint") or {}).get("bundle") != validation_files_digest(files)
            or files != admitted_app_file_map(session)):
        raise ValueError("Saved files differ from the original materialized validation snapshot")
    if json.loads(files["app.json"]).get("appId") != binding.target_app_id:
        raise ValueError("Saved app manifest is outside this registered build")
    return files


async def _saved_context(session: dict[str, Any], binding: RunBuildBinding, owner: str, store: Any) -> ContextVariablesBridge:
    workflow_id = session.get("workflow_bundle_artifact_version_id")
    integration = session.get("workflow_integration_metadata") or {}
    if not workflow_id or workflow_id != integration.get("source_artifact_version_id"):
        raise ValueError("Saved AppGenerator source has no pinned workflow bundle")
    workflow = await store.get_build_record(app_id=binding.target_app_id, build_record_id=workflow_id)
    if (workflow is None or workflow.id != workflow_id or workflow.app_id != binding.target_app_id
            or workflow.build_family != "workflow_bundle" or workflow.source_workflow != "AgentGenerator"
            or workflow.commit_metadata.author_user_id != owner or workflow.lifecycle_status not in {"current", "draft"}
            or any(workflow.commit_metadata.metadata.get(k) != v for k, v in binding.model_dump().items())
            or workflow_integration_metadata_from_artifact(workflow) != integration):
        raise ValueError("Saved workflow bundle does not match its owner, build or integration catalog")
    refs = workflow.canonical_inputs_version
    design_id, subscription_id = refs.get("design_docs"), refs.get("subscription_contract")
    if not design_id or not subscription_id:
        raise ValueError("Saved workflow lacks pinned design and subscription inputs")
    for family, record_id in (("design_docs", design_id), ("subscription_contract", subscription_id)):
        if session.get(f"{family}_artifact_version_id") not in (None, record_id):
            raise ValueError(f"Saved AppGenerator and workflow {family} inputs differ")
    inputs = {"artifact_store": store, "app_id": binding.target_app_id, "user_id": owner}
    design = await load_pinned_input_record(family="design_docs", record_id=design_id, **inputs)
    subscription = await load_pinned_input_record(family="subscription_contract", record_id=subscription_id, **inputs)
    verify_subscription_design_input(subscription, design.id)
    await verify_design_projections(design, user_id=owner, build_id=binding.build_id)
    summary = verified_design_summary(design, user_id=owner, build_id=binding.build_id)
    # Cross-workflow read-only projections are not persisted as session context.
    # Rehydrate only from the exact inputs recorded by the upstream workflow.
    context = ContextVariablesBridge({
        **session,
        "design_docs_artifact_version_id": design.id,
        "design_docs_build_artifact": design.model_dump(mode="json", by_alias=True),
        "backend_design_document": summary["backend_markdown"],
        "experience_spec_document": _experience_spec_to_yaml(
            summary["experience_spec"], summary["surface_map"], summary.get("ownership_normalizations"),
        ),
        "design_surface_map": summary["surface_map"],
        "data_contract": summary["data_contract"],
        "subscription_contract_artifact_version_id": subscription.id,
        "subscription_contract": verified_summary_payload(subscription),
    })
    validate_reviewed_pack_choices(context, session["app_build_plan"].get("capability_packs") or [])
    return context


async def stage_saved_genesis_bundle(
    *, source_session: dict[str, Any], binding: RunBuildBinding, owner_user_id: str, execution_app_id: str,
) -> dict[str, str]:
    """Stage a draft under the caller's owner/current-run lease. Never move the registry cursor here."""
    files = dict(_saved_files(source_session, binding, owner_user_id, execution_app_id))
    store = get_artifact_store()
    ctx = await _saved_context(source_session, binding, owner_user_id, store)
    # A recovered draft carries the same exact runtime pin as a normal build,
    # written before validation so the gates cover the bytes that are staged.
    runtime_revision = await apply_runtime_pin(files, context_variables=ctx)
    validation = await validate_materialized_app_bundle(
        files, request={"validation_strategy": "docker", "start_dev_server": False}, context_variables=ctx,
    )
    await finish_studio_validation(validation, ctx)
    gate = resolve_export_gate(ctx, files=files)
    if validation.get("status") != "success" or not gate["allow_export"]:
        reason = (validation.get("app_bundle_acceptance_result") or {}).get("skipped_checks") or []
        detail = [str(check["id"]) for check in reason if isinstance(check, dict) and check.get("id")]
        raise ValueError("Saved build has not passed Factory validation. " + " ".join(gate["reasons"] + detail))
    chat_id = source_session["_id"]
    drafts = await store.list_build_records(
        app_id=binding.target_app_id, build_family="app_bundle", build_key="app_bundle", source_chat_id=chat_id, limit=2,
    )
    result = validation["app_bundle_acceptance_result"]
    root = _resolve_app_output_dir(app_id=binding.target_app_id, build_id=binding.build_id).parent / "saved-drafts"
    if drafts:
        draft = drafts[0]
        metadata = draft.commit_metadata.metadata
        inputs = draft.canonical_inputs_version
        if (len(drafts) != 1 or draft.lifecycle_status != "draft" or draft.validation_status != "passed"
                or draft.source_workflow != "AppGenerator" or draft.source_chat_id != chat_id
                or draft.commit_metadata.author_user_id != owner_user_id
                or any(metadata.get(k) != v for k, v in binding.model_dump().items())
                or inputs != {k: ctx.get(f"{k}_artifact_version_id") for k in ("design_docs", "workflow_bundle", "subscription_contract")}
                or (metadata.get("app_bundle_acceptance") or {}).get("snapshot_digest") != result["snapshot_digest"]
                or (metadata.get("app_validation_result") or {}).get("sandbox_image_id")
                != validation["app_validation_result"].get("sandbox_image_id")):
            raise ValueError("A different draft already exists for this saved source")
        saved, diagnostics = await read_artifact_bundle(draft, retain_svg_text=True)
        workspace = Path(metadata.get("workspace_dir") or "").resolve()
        if diagnostics or saved != files or not workspace.is_relative_to(root.resolve()) or not workspace.is_dir():
            raise ValueError("Previously staged draft no longer identifies the saved validated files")
        paths = [p for p in workspace.rglob("*") if p.is_file() or p.is_symlink()]
        if (any(p.is_symlink() for p in paths)
                or {p.relative_to(workspace).as_posix() for p in paths} != files.keys()
                or any((workspace / name).read_bytes() != body.encode("utf-8") for name, body in files.items())):
            raise ValueError("Previously staged workspace differs from its validated archive")
        return {"artifact_version_id": draft.id, "bundle_path": str(workspace)}

    root.mkdir(parents=True, exist_ok=True)
    app_dir = Path(mkdtemp(prefix="validated-", dir=root)) / "app"
    written = write_bundle_files(app_dir, files, {})
    bundle_name = binding.target_app_id
    archive = archive_bundle(app_dir, bundle_name, written)
    draft = await _register_app_bundle_artifact_version(
        app_id=binding.target_app_id, user_id=owner_user_id, workflow_name="AppGenerator", chat_id=chat_id,
        bundle_name=bundle_name, zip_path=archive, app_dir=app_dir, written_paths=written,
        # Recovery can establish only the historical inputs above. A newer theme may be current today.
        context_variables=ctx, artifact_store=store, include_current_theme=False,
        runtime_revision=runtime_revision,
    )
    return {"artifact_version_id": draft.id, "bundle_path": str(app_dir.resolve())}
