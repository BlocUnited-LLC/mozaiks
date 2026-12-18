"""Review and commit offline task replacements in a stopped local Studio.

Run with python -m scripts.recover_app_task. There is no network listener or
model client. Treat the supplied JSON as trusted source code for the target app.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from ag2.network import EV_CONTEXT_SET, EV_PACKET, ChannelState, Envelope, Hub, WorkflowState
from pydantic import JsonValue

from factory_app.workflows.AppGenerator.tools.task_integrity import (
    approved_task_inventory,
    settled_task_snapshot,
)
from mozaiksai.core.adapters.ag2_knowledge_store import MongoAG2KnowledgeStore
from mozaiksai.core.adapters.ag2_network_runner import _require_current_build_context
from mozaiksai.core.adapters.ag2_workflow_view import WorkflowHistoryAdapter
from mozaiksai.core.core_config import close_mongo_client, get_mongo_client
from mozaiksai.core.data.models import WorkflowStatus
from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE, RuntimeCollections
from mozaiksai.core.runtime.app.provenance import resolve_build_timestamp
from mozaiksai.core.runtime.persistence.distributed_lock import (
    ChatLockMode,
    assert_chat_mutable,
    chat_execution_lease,
    configure_chat_lock,
)
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.workflow.context.authority import (
    TASK_BATCH_WRITER,
    build_context_authority_policy,
    task_batch_written_context_keys,
)
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from mozaiksai.core.workflow.task_batches import (
    complete_offline_tasks,
    load_task_batches_config,
    task_evidence_digest,
)
from mozaiksai.core.workflow.workflow_manager import workflow_manager

WORKFLOW = "AppGenerator"


def _plan_reply(plan: dict[str, Any]) -> str:
    """Project the persisted, normalized plan back to the declared planner wire type."""
    from factory_app.workflows.AppGenerator.tools.app_plan_review import strip_reviewed_plan_fields

    wire = deepcopy(plan)
    strip_reviewed_plan_fields(wire)
    for item in wire["build_tasks"]:
        variables = item.get("context_variables")
        if isinstance(variables, dict):
            item["context_variables"] = [
                {"key": key, "value_type": "json", "value": json.dumps(value, allow_nan=False)}
                for key, value in variables.items()
            ]
    for pack in wire.get("capability_packs") or []:
        # Factory resolution stamps these fields after the planner's reply.
        for name in ("capabilities", "digest", "version"):
            pack.pop(name, None)
    _, registry = load_workflow_structured_outputs(WORKFLOW)
    return registry["AppPlanAgent"].model_validate({"AppBuildPlan": wire}).model_dump_json()


async def _check_owner(
    context: dict[str, Any], app_id: str, chat_id: str, build_id: str, *, failed_batch: bool = False,
) -> None:
    binding = RunBuildBinding.model_validate(context["run_build_binding"])
    if (binding.build_id != build_id or binding.phase != "genesis" or context.get("app_id") != app_id
            or context.get("chat_id") != chat_id or context.get("workflow_name") != WORKFLOW
            or not isinstance(context.get("user_id"), str) or not context["user_id"]):
        raise ValueError("wrong workflow, chat or build")
    db = get_mongo_client()[SYSTEM_DATABASE]
    lifecycle = "needs_revision" if failed_batch else "building"
    session = await db[RuntimeCollections.CHAT_SESSIONS].find_one({
        "_id": chat_id, "app_id": app_id, "user_id": context["user_id"],
        "workflow_name": WORKFLOW, "status": WorkflowStatus.FAILED if failed_batch else WorkflowStatus.IN_PROGRESS,
    }, {"run_build_binding": 1, "app_task_batch_status": 1, "app_task_batch_results": 1})
    if not session or session.get("run_build_binding") != binding.model_dump():
        raise ValueError("chat no longer owns the build")
    if failed_batch and (
        session.get("app_task_batch_status") != "partial"
        or session.get("app_task_batch_results") != context["app_task_batch_results"]
    ):
        raise ValueError("failed session no longer matches the planner checkpoint")
    active = await db["AppRegistryRecords"].find_one({
        "_id": binding.build_registry_id, "app_id": binding.target_app_id, "chat_app_id": app_id,
        "owner_user_id": context["user_id"], "lifecycle_state": lifecycle,
        "active_chat_id": chat_id, "active_workflow_id": WORKFLOW,
        "current_build_run.build_id": build_id, "current_build_run.phase": binding.phase,
        "current_build_run.status": lifecycle, "current_build_run.active_chat_id": chat_id,
        "current_build_run.active_workflow_id": WORKFLOW,
    }, {"_id": 1})
    if not active:
        raise ValueError("the current build changed")


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field in recovery submission")
    return fields


def _check_submissions(ctx: dict[str, Any], submissions: dict[str, Any], *, failed_batch: bool) -> None:
    owners = {task["task_id"]: task for task in approved_task_inventory(ctx)}
    if not isinstance(submissions, dict) or not submissions:
        raise ValueError("expected a map of failed task IDs to worker outputs")
    for key, value in submissions.items():
        owner = owners.get(key, {})
        if not isinstance(value, dict) or value.get("deleted_files"):
            raise ValueError("expected a worker output without deletions")
        worker = owner.get("initial_agent"), owner.get("task_type")
        if worker == ("ServiceAgent", "business_services"):
            files = value.get("python_files")
        elif failed_batch and worker == ("AppSchemaAgent", "page_bundle"):
            bundle = value.get("custom_route_bundle")
            files = bundle.get("page_files") if isinstance(bundle, dict) else None
        else:
            raise ValueError("expected an approved service or failed custom page task")
        if not isinstance(files, list) or not files or not all(isinstance(f, dict) for f in files):
            raise ValueError("missing replacement files")
        paths = [item.get("path") for item in files]
        if (not all(isinstance(path, str) for path in paths)
                or len(set(paths)) != len(paths) or not set(paths) <= set(owner["owned_paths"])):
            raise ValueError("replacement paths must be unique and owned by the task")


async def recover(*, app_id: str, chat_id: str, build_id: str, task_id: str | None,
                  submission: dict[str, Any], approve: str | None = None) -> dict[str, Any]:
    """A dry run binds approval to the precise WAL tail, inputs and admitted output."""
    failed_batch = task_id is None
    submissions = submission if task_id is None else {task_id: submission}
    async with chat_execution_lease(app_id=app_id, chat_id=chat_id) as lease:
        if lease.mode is not ChatLockMode.REQUIRED:
            raise ValueError("recovery requires the distributed chat lease")
        store = MongoAG2KnowledgeStore(app_id=app_id, chat_id=chat_id, read_only=approve is None)
        hub = Hub(store, ttl_sweep_interval=0, expectation_sweep_interval=0)
        hub.register_adapter(WorkflowHistoryAdapter())
        try:
            await hub.hydrate()
            channels = await hub.list_channels(state=ChannelState.ACTIVE)
            if len(channels) != 1 or channels[0].labels.get("workflow_name") != WORKFLOW:
                raise ValueError("expected one active AppGenerator channel")
            channel = channels[0]
            cid = channel.channel_id
            state = hub.adapter_state(cid, WorkflowState)
            if state is None:
                raise ValueError("missing AppGenerator workflow state")
            ctx = state.context_vars
            plan = ctx.get("app_build_plan")
            user_id = ctx.get("user_id")
            planner = hub.find_agent_id("AppPlanAgent")
            successor = hub.find_agent_id("AdminRegistryAgent")
            tail = (await hub.read_wal(cid))[-1]
            if (not planner or not successor or tail.sender_id != planner or not state.last_envelope_id
                    or state.expected_next_speaker != (successor if failed_batch else planner)
                    or tail.event_type != (EV_PACKET if failed_batch else EV_CONTEXT_SET)
                    or state.pending_close_reason or (failed_batch and state.last_envelope_id != tail.envelope_id)
                    or ctx.get("app_plan_outcome") != "ready" or ctx.get("app_plan_ready") is not True
                    or not isinstance(plan, dict) or not isinstance(user_id, str)
                    or "admitted_batch" in channel.labels):
                raise ValueError("no interrupted planner checkpoint on this channel")
            await _check_owner(ctx, app_id, chat_id, build_id, failed_batch=failed_batch)
            config = load_task_batches_config(WORKFLOW)
            if config is None:
                raise ValueError("missing AppGenerator task batch configuration")
            batch, = config.batches
            checkpoint = tail.event_data.get("context_updates") if failed_batch else tail.event_data
            saved = checkpoint.get("set") if isinstance(checkpoint, dict) else None
            previous = ctx.get(batch.result.context_key)
            metadata = previous.get("_meta") if isinstance(previous, dict) else None
            if (batch.id != "app_build_tasks" or batch.trigger_agent != "AppPlanAgent"
                    or ctx.get(batch.result.status_key) != ("partial" if failed_batch else "running")
                    or not isinstance(saved, dict) or not isinstance(metadata, dict)
                    or saved.get(batch.result.context_key) != previous):
                raise ValueError("stale planner checkpoint")
            wf = workflow_manager.get_config(WORKFLOW)
            policy = build_context_authority_policy(
                workflow_name=WORKFLOW, definitions=wf["context_variables"]["definitions"],
                transition_rules=wf["transition_graph"]["transition_rules"],
                task_batch_context_keys=task_batch_written_context_keys(config),
            )
            _require_current_build_context(saved=ctx, policy=policy)
            _check_submissions(ctx, submissions, failed_batch=failed_batch)
            output = await complete_offline_tasks(
                workflow_name=WORKFLOW, batch=batch, context=ctx, chat_id=chat_id,
                app_id=app_id, user_id=user_id, channel_id=cid, submissions=submissions, policy=policy,
                checkpoint_timestamp=resolve_build_timestamp(tail.created_at),
            )
            updates: dict[str, JsonValue] = {batch.result.context_key: output, batch.result.status_key: "completed"}
            for key in updates:
                policy.require_can_write(key, writer_id=TASK_BATCH_WRITER, operation="set")
            settled_task_snapshot({**ctx, **updates})
            # A partial batch already has a planner reply. Correct the context
            # atomically without manufacturing a second reply or advancing again.
            delta: dict[str, JsonValue] = {"set": updates, "delete": []}
            event = Envelope(
                channel_id=cid, sender_id=planner, audience=[], causation_id=state.last_envelope_id,
                event_type=EV_CONTEXT_SET if failed_batch else EV_PACKET, event_data=delta if failed_batch else {
                    "body": _plan_reply(plan), "routing": {"kind": "text"},
                    "context_updates": delta,
                },
            )
            projected = hub.adapter_for(cid).fold(event, state)
            if (projected.expected_next_speaker != successor or projected.pending_close_reason
                    or projected.context_vars[batch.result.context_key] != output):
                raise ValueError("unexpected continuation after the batch")
            report = {
                "app_id": app_id, "chat_id": chat_id, "build_id": build_id, "channel_id": cid,
                "checkpoint": tail.envelope_id, "task_id": task_id, "previous_outcome": "unknown",
                "source": "operator_supplied", "next_agent": "AdminRegistryAgent",
                "preserved": metadata["completed_tasks"],
                "files": [entry["filename"] for key in sorted(submissions) for entry in output[key]["code_files"]],
                "approval": task_evidence_digest([app_id, chat_id, build_id, cid, tail.envelope_id, event.event_data]),
                "committed": False,
            }
            if failed_batch:
                report["resolved"] = sorted(submissions)
            if approve is not None:
                if approve != report["approval"]:
                    raise ValueError("reviewed checkpoint or local replacement changed")
                await _check_owner(ctx, app_id, chat_id, build_id, failed_batch=failed_batch)
                assert_chat_mutable(app_id=app_id, chat_id=chat_id)
                await hub.post_envelope(event)
                report["committed"] = True
            return report
        finally:
            await hub.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for flag in ("app-id", "chat-id", "build-id"):
        parser.add_argument(f"--{flag}", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--task-id", help="Sole interrupted service task")
    mode.add_argument("--failed-batch", action="store_true", help="Submit a JSON map for all failed tasks")
    parser.add_argument("--submission", required=True, type=Path, help="Reviewed worker output JSON")
    parser.add_argument("--approve", help="Commit only this exact dry-run approval digest")
    args = vars(parser.parse_args())
    args.pop("failed_batch")
    configure_chat_lock(ChatLockMode.REQUIRED)
    try:
        args["submission"] = json.loads(args["submission"].read_bytes(), object_pairs_hook=_unique_fields)
        print(json.dumps(asyncio.run(recover(**args)), indent=2))
    finally:
        close_mongo_client()


if __name__ == "__main__":
    main()
