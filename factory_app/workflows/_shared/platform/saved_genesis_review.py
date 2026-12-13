"""Recover the completed bytes of an interrupted first build for owner review."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from anyio import CancelScope

from mozaiksai.core.runtime.persistence.distributed_lock import assert_chat_mutable
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.session.persistence import SessionStateStore


@dataclass
class SavedGenesisReview:
    binding: RunBuildBinding
    current: dict
    source: dict
    registry_record: dict
    published: str | None


# Reopening an empty step is recoverable. Once an owner or agent has done any
# design work, the ordinary review owns that conversation. Use the same guard
# at selection and retirement so a late durable input cannot be discarded.
_UNTOUCHED_DESIGN = {
    "messages.0": {"$exists": False},
    "design_docs_save_attempts": {"$in": [None, 0]},
    "design_docs_review_requested_changes": {"$ne": True},
    "workflow_ui_state.pending_input_request": None,
    "workflow_ui_state.last_artifact": None,
    "workflow_ui_state.tool_calls": {"$in": [None, {}]},
    "workflow_ui_state.feedback_receipts": {"$in": [None, {}]},
    "workflow_ui_state.feedback_render_receipts": {"$in": [None, {}]},
}


async def saved_genesis_review(
    *, app_id: str, user_id: str, chat_id: str, sessions: Any, registry: Any,
) -> SavedGenesisReview | None:
    owner = {"app_id": app_id, "user_id": user_id}
    fields = dict.fromkeys(("created_at", "run_build_binding", "status", "journey_instance_id", "journey_key",
                            "session_router_session_id", "design_docs_artifact_version_id", "artifact_version_id",
                            "saved_genesis_review", "stock_design_scope", "owner_design_review_request",
                            "journey_position", "journey_total_steps"), 1)
    design_scope = {**owner, "workflow_name": "DesignDocs", **_UNTOUCHED_DESIGN}
    current = await sessions.find_one({"_id": chat_id, **design_scope}, fields)
    by_generator = current is None
    if by_generator:
        # Once registered, Project only has the generator chat ID. Use the
        # owner's retirement receipt to restore a dropped workbench response.
        matches = await sessions.find(
            {**design_scope, "status": 2, "saved_genesis_review.source_chat_id": chat_id}, fields,
        ).limit(2).to_list(length=2)
        if len(matches) != 1:
            return None
        current = matches[0]
    if not current or not current.get("run_build_binding"):
        return None
    binding = RunBuildBinding.model_validate(current["run_build_binding"])
    marker = current.get("saved_genesis_review")
    if (binding.phase != "genesis" or current.get("journey_key") != "build"
            or current.get("session_router_session_id") != SessionStateStore.session_id_for_scope(app_id, user_id, binding.target_app_id)
            or not current.get("journey_instance_id")
            or not isinstance(current.get("created_at"), datetime)
            or current.get("design_docs_artifact_version_id") or current.get("artifact_version_id")
            or current.get("stock_design_scope") or current.get("owner_design_review_request")
            or not (current.get("status") == 0 and marker is None or current.get("status") == 2 and isinstance(marker, dict))):
        return None
    record = (await registry.get_app_record(owner_user_id=user_id, build_registry_id=binding.build_registry_id)).get("app") or {}
    run = record.get("current_build_run") or {}
    if (record.get("owner_user_id") != user_id or record.get("chat_app_id") != app_id
            or record.get("app_id") != binding.target_app_id or record.get("build_registry_id") != binding.build_registry_id
            or run.get("build_id") != binding.build_id or run.get("phase") != "genesis"
            or run.get("workflow_sequence") != "build" or record.get("lifecycle_state") != run.get("status")
            or record.get("active_workflow_id") != run.get("active_workflow_id")
            or record.get("active_chat_id") != run.get("active_chat_id")):
        return None
    published = run.get("artifact_version_id")
    if published:
        if (not marker or run["status"] != "review" or run.get("active_workflow_id") != "AppGenerator"
                or marker.get("artifact_version_id") != published or marker.get("source_chat_id") != run.get("active_chat_id")):
            return None
    elif by_generator or (run.get("active_chat_id"), run.get("active_workflow_id"), run.get("status")) != (chat_id, "DesignDocs", "building"):
        return None

    # Select only the immediately preceding step on this build. Never skip a
    # newer failed attempt in search of an older draft whose validation passes.
    previous = await sessions.find(
        {**owner, "run_build_binding": current["run_build_binding"], "_id": {"$ne": current["_id"]}},
        dict.fromkeys(("created_at", "failed_at", "status", "workflow_name", "journey_instance_id", "journey_key",
                       "session_router_session_id", "app_task_batch_status", "app_assembly_status", "app_bundle_acceptance_status",
                       "artifact_version_id", "app_bundle_export_outcome", "journey_position", "journey_total_steps"), 1),
    ).sort("created_at", -1).limit(2).to_list(length=2)
    if not previous:
        return None
    source = previous[0]
    if (source.get("status") != 2 or source.get("workflow_name") != "AppGenerator" or source.get("artifact_version_id")
            or source.get("app_task_batch_status") != "completed" or source.get("app_assembly_status") != "passed"
            or source.get("app_bundle_acceptance_status") != "pending" or source.get("app_bundle_export_outcome") != "blocked"
            or any(source.get(k) != current.get(k) for k in ("journey_instance_id", "journey_key", "session_router_session_id", "journey_total_steps"))
            or not all(type(n) is int for n in (current.get("journey_position"), source.get("journey_position"), current.get("journey_total_steps")))
            or not 0 <= current["journey_position"] < source["journey_position"] < current["journey_total_steps"]
            or not isinstance(source.get("created_at"), datetime) or not isinstance(source.get("failed_at"), datetime)
            or not source["created_at"] <= source["failed_at"] <= current["created_at"]
            or len(previous) > 1 and previous[1]["created_at"] == source["created_at"]
            or marker and marker.get("source_chat_id") != source["_id"]):
        return None
    return SavedGenesisReview(binding, current, source, record, published)


async def finish_saved_genesis_review(
    candidate: SavedGenesisReview, *, app_id: str, user_id: str, sessions: Any, registry: Any, router_store: SessionStateStore,
    load_bundle: Callable[..., Awaitable[dict]],
) -> dict:
    from factory_app.workflows._shared.platform.saved_genesis_workbench import (
        prepare_saved_genesis_workbench,
        publish_saved_genesis_workbench,
    )

    binding, source = candidate.binding, candidate.source
    result = {"artifact_version_id": candidate.published} if candidate.published else await _stage_candidate(
        candidate, app_id=app_id, user_id=user_id, sessions=sessions, router_store=router_store,
    )
    prepared = await prepare_saved_genesis_workbench(
        sessions=sessions, app_id=app_id, user_id=user_id, binding=binding, source_chat_id=source["_id"],
        artifact_version_id=result["artifact_version_id"], load_bundle=load_bundle,
    )
    if not candidate.published:
        await _link_staged_candidate(
            candidate, result, app_id=app_id, user_id=user_id, sessions=sessions, registry=registry, router_store=router_store,
        )
    await publish_saved_genesis_workbench(sessions=sessions, prepared=prepared)
    return {"target_app_id": binding.target_app_id, "build_registry_id": binding.build_registry_id,
            "build_id": binding.build_id, "source_chat_id": source["_id"], "artifact_version_id": result["artifact_version_id"]}


async def _stage_candidate(
    candidate: SavedGenesisReview, *, app_id: str, user_id: str, sessions: Any, router_store: SessionStateStore,
) -> dict:
    from factory_app.workflows.AppGenerator.tools.recover_saved_bundle import (
        stage_saved_genesis_bundle,
    )

    binding, current, source = candidate.binding, candidate.current, candidate.source
    state = await router_store.load(app_id=app_id, user_id=user_id, target_app_id=binding.target_app_id)
    allowed_cursors = {("DesignDocs", current["_id"], current["journey_position"], "active")}
    if current.get("saved_genesis_review"):
        allowed_cursors.add(("AppGenerator", source["_id"], source["journey_position"], "completed"))
    if (not state or state.journey_key != "build" or state.journey_instance_id != current["journey_instance_id"]
            or state.journey_total_steps != current["journey_total_steps"] or state.active_revision_id or state.active_change_request_id
            or state.pending_harness_decision or state.pending_transition_id
            or state.sequence_completed_at or state.sequence_status != "in_progress"
            or (state.current_workflow_id, state.current_chat_id, state.journey_position, state.lifecycle_state) not in allowed_cursors):
        raise ValueError("The active journey no longer matches the saved build")
    scope = {"app_id": app_id, "user_id": user_id, "run_build_binding": current["run_build_binding"]}
    retained = await sessions.find_one({**scope, "_id": source["_id"], "workflow_name": "AppGenerator", "status": 2})
    if not retained:
        raise ValueError("The saved generation is unavailable")
    source_ui = retained.get("workflow_ui_state") or {}
    if source_ui.get("last_artifact") or source_ui.get("pending_input_request") or source_ui.get("tool_calls"):
        raise ValueError("The generation chat already has a saved workbench or an open request")
    return await stage_saved_genesis_bundle(
        source_session=retained, binding=binding, owner_user_id=user_id, execution_app_id=app_id,
    )


async def _link_staged_candidate(
    candidate: SavedGenesisReview, result: dict, *, app_id: str, user_id: str,
    sessions: Any, registry: Any, router_store: SessionStateStore,
) -> None:
    binding, current, source = candidate.binding, candidate.current, candidate.source
    scope = {"app_id": app_id, "user_id": user_id, "run_build_binding": current["run_build_binding"]}
    marker = {"source_chat_id": source["_id"], "artifact_version_id": result["artifact_version_id"]}
    if not marker["artifact_version_id"] or not result.get("bundle_path"):
        raise ValueError("The saved build has no validated archive")
    check = await saved_genesis_review(app_id=app_id, user_id=user_id, chat_id=current["_id"], sessions=sessions, registry=registry)
    if not check or check.source["_id"] != source["_id"] or check.binding != binding:
        raise ValueError("The first build changed during validation")
    with CancelScope(shield=True):
        assert_chat_mutable(app_id=app_id, chat_id=current["_id"])
        if current["status"] == 0:
            retired = await sessions.update_one(
                {**scope, **_UNTOUCHED_DESIGN, "_id": current["_id"], "workflow_name": "DesignDocs",
                 "status": 0, "saved_genesis_review": None, "artifact_version_id": None, "design_docs_artifact_version_id": None},
                {"$set": {"status": 2, "design_reopen_retired": True, "saved_genesis_review": marker}},
            )
            if retired.modified_count != 1:
                raise ValueError("The design step changed before review")
        elif current.get("saved_genesis_review") != marker:
            raise ValueError("The recovered draft changed before review")
        assert_chat_mutable(app_id=app_id, chat_id=current["_id"])
        if not await router_store.restore_saved_stage_cursor(
            app_id=app_id, user_id=user_id, target_app_id=binding.target_app_id, journey_key="build",
            journey_instance_id=current["journey_instance_id"], journey_total_steps=current["journey_total_steps"],
            expected_workflow_id="DesignDocs", expected_chat_id=current["_id"], expected_position=current["journey_position"],
            workflow_id="AppGenerator", chat_id=source["_id"], journey_position=source["journey_position"],
        ):
            raise ValueError("The current Factory conversation changed during validation")
        assert_chat_mutable(app_id=app_id, chat_id=current["_id"])
        linked = await registry.update_build_status(
            owner_user_id=user_id, build_registry_id=binding.build_registry_id, expected_state=check.registry_record,
            active_chat_id=source["_id"], active_workflow_id="AppGenerator", status="review",
            artifact_version_id=marker["artifact_version_id"], bundle_path=result["bundle_path"],
        )
        if not linked["success"]:
            raise ValueError("The saved build no longer owns the review slot")
