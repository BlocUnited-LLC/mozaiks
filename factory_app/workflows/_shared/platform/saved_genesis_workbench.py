"""Restore the saved app's passive workbench to its original generation chat."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from factory_app.workflows.AppGenerator.tools.app_validation import validation_files_digest
from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest
from mozaiksai.core.data.models import WorkflowUIArtifactState
from mozaiksai.core.runtime.persistence.distributed_lock import assert_chat_mutable
from mozaiksai.core.session.build_binding import RunBuildBinding


@dataclass
class SavedWorkbench:
    source_scope: dict
    view: dict


async def prepare_saved_genesis_workbench(
    *, sessions: Any, app_id: str, user_id: str, binding: RunBuildBinding, source_chat_id: str,
    artifact_version_id: str, load_bundle: Callable[..., Awaitable[dict]],
) -> SavedWorkbench:
    """Use the owner-authorized Studio bundle projection. No tool call or workflow turn is created."""
    bundle = await load_bundle(artifact_version_id=artifact_version_id, build_registry_id=binding.build_registry_id)
    workbench = bundle.get("workbench") or {}
    files = workbench.get("generated_files")
    acceptance = workbench.get("integration_test_result") or {}
    if (binding.phase != "genesis" or bundle.get("app_id") != binding.target_app_id
            or bundle.get("artifact_version_id") != artifact_version_id or bundle.get("source_workflow") != "AppGenerator"
            or bundle.get("workbench_ui") != {"component": "AppWorkbench", "workflow_name": "AppGenerator"}
            or workbench.get("app_id") != app_id or workbench.get("target_app_id") != binding.target_app_id
            or workbench.get("artifact_version_id") != artifact_version_id
            or workbench.get("build_registry_id") != binding.build_registry_id or workbench.get("build_family") != "app_bundle"
            or (bundle.get("review") or {}).get("validation_status") != "passed"
            or workbench.get("app_validation_status") != "passed" or acceptance.get("passed") is not True
            or bundle.get("skipped_files") or not isinstance(files, dict) or "app.json" not in files):
        raise ValueError("The saved workbench does not identify a validated app bundle")

    scope = {"_id": source_chat_id, "app_id": app_id, "user_id": user_id, "workflow_name": "AppGenerator",
             "status": 2, "run_build_binding": binding.model_dump(), "artifact_version_id": None,
             "app_validation_fingerprint.bundle": validation_files_digest(files),
             "workflow_ui_state.pending_input_request": None, "workflow_ui_state.tool_calls": {"$in": [None, {}]}}
    source = await sessions.find_one(scope, dict.fromkeys((
        "app_build_plan", "app_task_batch_items", "app_task_batch_results", "run_build_binding",
    ), 1))
    if not source or artifact_snapshot_digest(source, files) != acceptance.get("snapshot_digest"):
        raise ValueError("Saved workbench differs from the terminal generation snapshot")
    now = datetime.now(UTC)
    view = WorkflowUIArtifactState(
        tool_name="AppWorkbench", component_type="AppWorkbench", display="artifact", workflow_name="AppGenerator",
        payload={**workbench, "artifact_kind": "app_bundle", "artifact_key": bundle["build_key"],
                 "source_chat_id": source_chat_id, "interaction_type": "ui_surface"},
        updated_at=now.isoformat(),
    ).model_dump()
    return SavedWorkbench(scope, view)


async def publish_saved_genesis_workbench(*, sessions: Any, prepared: SavedWorkbench) -> None:
    scope, view = prepared.source_scope, prepared.view
    now = datetime.now(UTC)
    assert_chat_mutable(app_id=scope["app_id"], chat_id=scope["_id"])
    result = await sessions.update_one(
        {**scope, "workflow_ui_state.last_artifact": None},
        {"$set": {"workflow_ui_state.last_artifact": view, "last_updated_at": now}, "$inc": {"session_version": 1}},
    )
    if result.matched_count == 1:
        return
    # A lost acknowledgement may replay after a successful write. Compare the
    # exact passive view (including its files and acceptance digest) in Mongo.
    receipt = await sessions.find_one(scope, {"workflow_ui_state.last_artifact": 1})
    previous = (receipt or {}).get("workflow_ui_state", {}).get("last_artifact")
    if not isinstance(previous, dict) or not isinstance(previous.get("payload"), dict):
        raise ValueError("The original generation chat already contains a different artifact")
    # Studio derives the display title from the editable project name.
    comparable = {**previous, "updated_at": view["updated_at"], "payload": dict(previous["payload"])}
    comparable["payload"].pop("title", None)
    expected = {**view, "payload": dict(view["payload"])}
    expected["payload"].pop("title", None)
    if comparable != expected:
        raise ValueError("The original generation chat already contains a different artifact")
