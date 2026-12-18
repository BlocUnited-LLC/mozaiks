"""Review and commit one offline task replacement in a stopped local Studio.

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

from ag2.network import EV_CONTEXT_SET, EV_PACKET, ChannelState, Envelope, Hub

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
    complete_interrupted_task,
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


async def _check_owner(context, app_id, chat_id, build_id):
    binding = RunBuildBinding.model_validate(context["run_build_binding"])
    if (binding.build_id != build_id or binding.phase != "genesis" or context.get("app_id") != app_id
            or context.get("chat_id") != chat_id or context.get("workflow_name") != WORKFLOW
            or not isinstance(context.get("user_id"), str) or not context["user_id"]):
        raise ValueError("wrong workflow, chat or build")
    db = get_mongo_client()[SYSTEM_DATABASE]
    session = await db[RuntimeCollections.CHAT_SESSIONS].find_one({
        "_id": chat_id, "app_id": app_id, "user_id": context["user_id"],
        "workflow_name": WORKFLOW, "status": WorkflowStatus.IN_PROGRESS,
    }, {"run_build_binding": 1})
    if not session or session.get("run_build_binding") != binding.model_dump():
        raise ValueError("chat no longer owns the build")
    active = await db["AppRegistryRecords"].find_one({
        "_id": binding.build_registry_id, "app_id": binding.target_app_id, "chat_app_id": app_id,
        "owner_user_id": context["user_id"], "lifecycle_state": "building",
        "active_chat_id": chat_id, "active_workflow_id": WORKFLOW,
        "current_build_run.build_id": build_id, "current_build_run.phase": binding.phase,
        "current_build_run.status": "building", "current_build_run.active_chat_id": chat_id,
        "current_build_run.active_workflow_id": WORKFLOW,
    }, {"_id": 1})
    if not active:
        raise ValueError("the current build changed")


async def recover(*, app_id: str, chat_id: str, build_id: str, task_id: str,
                  submission: dict[str, Any], approve: str | None = None) -> dict[str, Any]:
    """A dry run binds approval to the precise WAL tail, inputs and admitted output."""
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
            state = hub.adapter_state(cid)
            ctx = state.context_vars
            planner = hub.find_agent_id("AppPlanAgent")
            tail = (await hub.read_wal(cid))[-1]
            if (not planner or state.expected_next_speaker != planner or tail.sender_id != planner
                    or tail.event_type != EV_CONTEXT_SET or not state.last_envelope_id
                    or ctx.get("app_plan_outcome") != "ready" or ctx.get("app_plan_ready") is not True
                    or "admitted_batch" in channel.labels):
                raise ValueError("no interrupted planner checkpoint on this channel")
            await _check_owner(ctx, app_id, chat_id, build_id)
            config = load_task_batches_config(WORKFLOW)
            batch, = config.batches
            if (batch.id != "app_build_tasks" or batch.trigger_agent != "AppPlanAgent"
                    or tail.event_data["set"].get(batch.result.context_key) != ctx[batch.result.context_key]):
                raise ValueError("stale planner checkpoint")
            wf = workflow_manager.get_config(WORKFLOW)
            policy = build_context_authority_policy(
                workflow_name=WORKFLOW, definitions=wf["context_variables"]["definitions"],
                transition_rules=wf["transition_graph"]["transition_rules"],
                task_batch_context_keys=task_batch_written_context_keys(config),
            )
            _require_current_build_context(saved=ctx, policy=policy)
            owners = {task["task_id"]: task for task in approved_task_inventory(ctx)}
            owner = owners.get(task_id, {})
            if (owner.get("initial_agent") != "ServiceAgent" or owner.get("task_type") != "business_services"
                    or not isinstance(submission, dict) or submission.get("deleted_files")):
                raise ValueError("expected the approved business services task with no deletions")
            paths = [item["path"] for item in submission["python_files"]]
            if not paths or len(set(paths)) != len(paths) or not set(paths) <= set(owner["owned_paths"]):
                raise ValueError("replacement paths must be unique and owned by the interrupted task")
            output = await complete_interrupted_task(
                workflow_name=WORKFLOW, batch=batch, context=ctx, chat_id=chat_id,
                app_id=app_id, user_id=ctx["user_id"], channel_id=cid, task_id=task_id,
                submission=submission, policy=policy,
            )
            updates = {batch.result.context_key: output, batch.result.status_key: "completed"}
            for key in updates:
                policy.require_can_write(key, writer_id=TASK_BATCH_WRITER, operation="set")
            settled_task_snapshot({**ctx, **updates})
            # The crash preceded the parent reply. One native packet commits the
            # batch and moves the cursor together. No agents are connected here.
            event = Envelope(
                channel_id=cid, sender_id=planner, audience=[], causation_id=state.last_envelope_id,
                event_type=EV_PACKET, event_data={
                    "body": _plan_reply(ctx["app_build_plan"]), "routing": {"kind": "text"},
                    "context_updates": {"set": updates, "delete": []},
                },
            )
            projected = hub.adapter_for(cid).fold(event, state)
            successor = hub.find_agent_id("AdminRegistryAgent")
            if not successor or projected.expected_next_speaker != successor or projected.pending_close_reason:
                raise ValueError("unexpected continuation after the batch")
            report = {
                "app_id": app_id, "chat_id": chat_id, "build_id": build_id, "channel_id": cid,
                "checkpoint": tail.envelope_id, "task_id": task_id, "previous_outcome": "unknown",
                "source": "operator_supplied", "next_agent": "AdminRegistryAgent",
                "preserved": ctx[batch.result.context_key]["_meta"]["completed_tasks"],
                "files": [entry["filename"] for entry in output[task_id]["code_files"]],
                "approval": task_evidence_digest([app_id, chat_id, build_id, cid, tail.envelope_id, event.event_data]),
                "committed": False,
            }
            if approve is not None:
                if approve != report["approval"]:
                    raise ValueError("reviewed checkpoint or local replacement changed")
                await _check_owner(ctx, app_id, chat_id, build_id)
                assert_chat_mutable(app_id=app_id, chat_id=chat_id)
                await hub.post_envelope(event)
                report["committed"] = True
            return report
        finally:
            await hub.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for flag in ("app-id", "chat-id", "build-id", "task-id"):
        parser.add_argument(f"--{flag}", required=True)
    parser.add_argument("--submission", required=True, type=Path, help="Reviewed worker output JSON")
    parser.add_argument("--approve", help="Commit only this exact dry-run approval digest")
    args = vars(parser.parse_args())
    configure_chat_lock(ChatLockMode.REQUIRED)
    try:
        args["submission"] = json.loads(args["submission"].read_bytes())
        print(json.dumps(asyncio.run(recover(**args)), indent=2))
    finally:
        close_mongo_client()


if __name__ == "__main__":
    main()
