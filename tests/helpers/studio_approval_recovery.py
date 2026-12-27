"""Signed-in Studio recovery on the disposable Mongo and Keycloak test services.

Run python -m tests.helpers.studio_approval_recovery from an isolated checkout.
Seeded tool cases and one real AG2 workflow with scripted provider HTTP.
Default: graceful restart. Use --ask-return or --crash for independent recovery cases.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import traceback
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

live = import_module("examples.canonical-apps.community.scripts.live_environment")
FACTORY = live.REPO / "factory_app"
STUDIO = {
    "MOZAIKS_HOST": "studio",
    "MOZAIKS_FACTORY_APP_PATH": str(FACTORY),
    "MOZAIKS_WORKFLOWS_PATH": str(FACTORY / "workflows"),
}
WORKFLOW = "RuntimeUIPrimitiveSmoke"
TOOL = "request_acceptance_approval"


async def review(root: Path, server) -> None:
    from mozaiksai.core.workflow.context.adapter import create_context_container
    from mozaiksai.core.workflow.context.derived import DerivedContextManager
    from mozaiksai.core.workflow.context.schema import load_context_variables_config
    from mozaiksai.core.workflow.ui_tools import use_ui_tool
    from mozaiksai.core.workflow.workflow_manager import workflow_manager
    from mozaiksai.hosts import runtime

    while not server.started or not (root / "session.json").exists():
        await asyncio.sleep(0.1)
    session = json.loads((root / "session.json").read_text())
    chat, app = session["chat_id"], session["app_id"]
    assert app == "mozaiks-factory" and session["workflow_name"] == WORKFLOW
    scope = {"chat_id": chat, "app_id": app}
    pm = runtime.persistence_manager
    coll = await pm._coll()
    assert await coll.find_one({
        "_id": chat, "app_id": app, "user_id": session["user_id"],
        "workflow_name": WORKFLOW, "client_request_id": session["review_id"],
    }, {"_id": 1})
    record = workflow_manager.get_ui_tool_record(TOOL)
    assert record["workflow_name"] == WORKFLOW and record["component"] == "ApprovalCard"

    # Observe the same declarative response hook in both processes. Never deduplicate the log.
    context = create_context_container(initial={})
    context._mozaiks_context_definitions = load_context_variables_config({
        "definitions": {"approved": {"type": "boolean", "source": {
            "type": "state", "default": False,
            "triggers": [{"type": "ui_response", "tool": TOOL, "response_key": "approved"}],
        }}}, "agents": {},
    }).definitions
    manager = DerivedContextManager(WORKFLOW, {}, context)

    def count(change):
        with (root / "invocations").open("a") as log:
            print(json.dumps(change), file=log)

    manager.add_listener(count)
    transport = runtime.simple_transport
    transport._derived_context_managers[chat] = manager
    saved = root / "saved.json"
    review_id = session["review_id"]
    outcome = f"Approved review {review_id}"
    cold = saved.exists()
    if cold:
        # No new waiter or tool emission in this process.
        live.write_json(root / "restarted.json", {"pid": os.getpid()})
        while not (root / "retry-finished").exists():
            await asyncio.sleep(0.1)
        event = json.loads(saved.read_text())["tool_call_id"]
        assert (chat, event) not in transport.pending_tool_call_responses
        assert (chat, event) not in transport._buffered_tool_call_responses
    else:
        # A nonempty history suppresses empty-chat agent startup. No assistant turn
        # yet, so the pending card must be restored by standalone tool replay.
        assert not await pm.load_run_history(**scope)
        await pm.append_run_user_message(**scope, content=f"Review {review_id}")
        assert len(await pm.load_run_history(**scope)) == 1
        (root / "seeded").touch()
        while not (root / "connected").exists():
            await asyncio.sleep(0.1)
        connection = transport.connections[chat]
        assert connection["app_id"] == app and connection["user_id"] == session["user_id"]
        assert connection["workflow_name"] == WORKFLOW
        async def observe_pending():
            while not (root / "held.json").exists():
                await asyncio.sleep(0.1)
            event_id = json.loads((root / "held.json").read_text())["event_id"]
            [pending] = await pm.get_workflow_tool_call_states(**scope)
            assert pending["tool_call_id"] == event_id and pending["payload"]["review_id"] == review_id
            assert pending["tool_call_status"] == "pending" and pending["tool_call_completed"] is False
            assert pending["awaiting_response"] is True
            assert not transport.pending_tool_call_responses[chat, event_id].done()
            assert not (root / "invocations").exists()
            (root / "pending").touch()

        async with asyncio.TaskGroup() as group:
            group.create_task(observe_pending())
            response = await use_ui_tool(TOOL, {
                "title": f"Confirm review {review_id}", "review_id": review_id,
                "actions": [{"id": "approve", "label": "Approve", "approved": True,
                             "payload": {"review_id": review_id}}],
            }, chat_id=chat, workflow_name=WORKFLOW, display="inline")
        event = response["ui_event_id"]
        assert response["approved"] is True and response["action"] == "approve"
        assert response["review_id"] == review_id and context.get("approved") is True
        # This is the test's downstream effect, not a generic runtime decision receipt.
        assert await pm.append_run_assistant_message(**scope, content=outcome, agent_name="ReviewAgent")

    [state] = await pm.get_workflow_tool_call_states(**scope)
    assert state["tool_call_id"] == event and state["payload"]["review_id"] == review_id
    assert state["tool_call_completed"] is True and state["tool_call_status"] == "submitted"
    assert state["responded_at"] and state["completed_at"]
    history = await pm.load_run_history(**scope)
    assert [m["content"] for m in history] == [f"Review {review_id}", outcome]
    if cold:
        assert state == json.loads(saved.read_text())
        (root / "verified").touch()
    else:
        live.write_json(saved, state)


def script_provider(root: Path, patch) -> None:
    import httpx

    from tests.test_run_live_workflow_smoke_runtime_host import provider

    # The same HTTP boundary as the real-Mongo AG2 delivery test. No recorded
    # packets, tool events or decisions are injected into Studio or the browser.
    scenario = provider.__wrapped__(patch)
    original = scenario.respond
    replies = {
        "IntakeAgent": "What should we review?",
        "ReviewAgent": json.dumps({"agent_message": "Please review the checkpoint."}),
        "ArtifactAgent": json.dumps({"agent_message": "Preparing the diagram."}),
        "SynthesisAgent": json.dumps({
            "agent_message": "Review complete.", "result": "The approved diagram is ready.",
            "composer_reply_seen": True, "approved": True, "approval_action": "approve",
            "artifact_emitted": True, "surface_component": "DiagramViewer",
        }),
    }

    def respond(request):
        body = original(request).json()
        agent = scenario.agents[-1]
        with (root / "agent-calls").open("a") as log:
            print(json.dumps([os.getpid(), agent]), file=log)
        assert (root / "inline.json").exists()
        body["choices"][0]["message"]["content"] = replies[agent]
        return httpx.Response(200, json=body)

    patch.setattr(scenario, "respond", respond)


def calls(root):
    return [json.loads(line) for line in (root / "agent-calls").read_text().splitlines()]


async def wait_for(path):
    while not path.exists():
        await asyncio.sleep(0.1)
    return json.loads(path.read_text())


async def owned(pm, session):
    doc = await (await pm._coll()).find_one({
        "_id": session["chat_id"], "user_id": session["user_id"],
        "app_id": session["app_id"], "workflow_name": session["workflow_name"],
        "client_request_id": session["nonce"],
    })
    assert doc
    return doc


async def unanswered(pm, transport, session, *, cold):
    chat, app = session["chat_id"], session["app_id"]
    component = "ApprovalCard" if session["workflow_name"] == WORKFLOW else "WorkflowPlanReview"
    [state] = await pm.get_workflow_tool_call_states(chat_id=chat, app_id=app)
    event = state["tool_call_id"]
    assert state["component_type"] == component and event.startswith(component + "_")
    assert state["workflow_name"] == session["workflow_name"]
    assert state["tool_call_status"] == "pending" and state["tool_call_completed"] is False
    assert state["awaiting_response"] is True
    key = (chat, event)
    if cold:
        assert key not in transport.pending_tool_call_responses
        assert key not in transport._buffered_tool_call_responses
        assert key not in transport._ui_tool_metadata
    else:
        assert not transport.pending_tool_call_responses[key].done()
    doc = await owned(pm, session)
    artifact = doc["workflow_ui_state"].get("last_artifact")
    if component == "ApprovalCard":
        assert state["display"] == "inline" and not artifact
    else:
        assert state["display"] == "artifact" and artifact["tool_call_id"] == event
        assert artifact["component_type"] == component and artifact["payload"] == state["payload"]
    return {"state": state, "artifact": artifact}


async def pending_channel(pm, session):
    from ag2.network import ChannelState, Hub

    from mozaiksai.core.adapters.ag2_knowledge_store import MongoAG2KnowledgeStore
    from mozaiksai.core.adapters.ag2_workflow_view import WorkflowHistoryAdapter

    chat, app = session["chat_id"], session["app_id"]
    assert await pm.chat_has_resumable_run(chat, app, WORKFLOW)
    store = MongoAG2KnowledgeStore(chat_id=chat, app_id=app, read_only=True)
    # Inspect durable state only. No clients, timers, registration or replay.
    hub = Hub(store, ttl_sweep_interval=0, expectation_sweep_interval=0)
    hub.register_adapter(WorkflowHistoryAdapter())
    try:
        await hub.hydrate()
        [channel] = await hub.list_channels(state=ChannelState.ACTIVE)
        assert channel.labels["workflow_name"] == WORKFLOW
        agent = hub.find_agent_id("ReviewAgent")
        assert agent and agent != channel.creator_id
        [turn] = await hub.pending_turns_for(agent)
        assert turn.channel_id == channel.channel_id
        wal = await store.read(f"/channels/{channel.channel_id}/wal.jsonl")
        assert wal
        [trigger] = [event for line in wal.splitlines()
                     if (event := json.loads(line))["event_type"] == "ag2.msg.text"
                     and event["event_data"]["text"] == session["intake"]]
        assert trigger["sender_id"] == channel.creator_id
        assert trigger["envelope_id"] == turn.triggering_envelope_id
        return {
            "channel": channel.channel_id, "agent": agent, "wal": wal,
            "trigger": turn.triggering_envelope_id,
        }
    finally:
        await hub.close()


def human_turns(wal):
    return [event["event_data"]["text"] for line in wal.splitlines()
            if (event := json.loads(line))["event_type"] == "ag2.msg.text"]


async def wait_out_orphan(root, pm, transport, session, before):
    assert (await wait_for(root / "crash-refused"))["chat_id"] == session["chat_id"]
    await observe_inline_lease(root, "crash-refused")
    orphan = await wait_for(root / "orphan.json")

    async def unchanged():
        saved = await unanswered(pm, transport, session, cold=True)
        assert saved == {key: before[key] for key in saved}
        assert await pending_channel(pm, session) == before["run"]
        assert calls(root) == before["calls"]

    await unchanged()
    # Never delete the row or advance the clock. A TTL sweep may remove it after expiry.
    async with asyncio.timeout(70):
        while time.time() <= orphan["expiry"]:
            await asyncio.sleep(0.1)
    await unchanged()
    (root / "retry-ready").touch()


async def resume_inline(root, pm, transport, session, before):
    from ag2.network import EV_PACKET

    from mozaiksai.core.adapters.ag2_knowledge_store import MongoAG2KnowledgeStore
    from mozaiksai.core.data.models import WorkflowStatus

    chat, app = session["chat_id"], session["app_id"]
    scope = {"chat_id": chat, "app_id": app}
    earlier = before["state"]
    if (root / "crash-request.json").exists():
        await wait_out_orphan(root, pm, transport, session, before)
    while not (root / "fresh-visible").exists():
        if (root / "lock-refused").exists():
            assert (await wait_for(root / "lock-refused"))["chat_id"] == chat
            await observe_inline_lease(root, "refused")
            return  # Browser fails on this exact refusal. Never retry the input.
        await asyncio.sleep(0.1)
    states = await pm.get_workflow_tool_call_states(**scope)
    assert len(states) == 2 and earlier in states
    [fresh] = [state for state in states if state != earlier]
    event = fresh["tool_call_id"]
    assert event != earlier["tool_call_id"] and event.startswith("ApprovalCard_")
    assert fresh["workflow_name"] == WORKFLOW and fresh["component_type"] == "ApprovalCard"
    assert fresh["tool_call_status"] == "pending" and fresh["awaiting_response"] is True
    assert not transport.pending_tool_call_responses[chat, event].done()
    assert (chat, earlier["tool_call_id"]) not in transport.pending_tool_call_responses
    assert calls(root) == before["calls"] + [[os.getpid(), "ReviewAgent"]]
    fresh_turn = transport._background_tasks[chat]
    assert not fresh_turn.done()
    await observe_inline_lease(root, "fresh")
    live.write_json(root / "fresh.json", {"event": event})
    await wait_for(root / "terminal")
    async with asyncio.timeout(10):
        # Wait for this exact input handler to return its own lease, not for TTL.
        await asyncio.shield(fresh_turn)
        await observe_inline_lease(root, "settled")
        while (doc := await owned(pm, session))["status"] != WorkflowStatus.COMPLETED:
            await asyncio.sleep(0.1)
    states = await pm.get_workflow_tool_call_states(**scope)
    assert len(states) == 2 and earlier in states
    [done] = [state for state in states if state["tool_call_id"] == event]
    assert done["tool_call_completed"] is True and done["responded_at"] and done["completed_at"]
    assert doc["workflow_ui_state"]["last_artifact"]["component_type"] == "DiagramViewer"
    store = MongoAG2KnowledgeStore(**scope, read_only=True)
    channel = before["run"]["channel"]
    assert await store.list("/channels") == [channel + "/"]
    wal = await store.read(f"/channels/{channel}/wal.jsonl")
    # Recovery settles the interrupted turn before delivery of the new
    # message. Terminal recovery must not also admit a second human turn.
    assert wal and human_turns(wal) == human_turns(before["run"]["wal"])
    # Exactly one native review reply must refer to the original WAL trigger.
    [reply] = [event for line in wal.splitlines()
               if (event := json.loads(line))["event_type"] == EV_PACKET
               and event["sender_id"] == before["run"]["agent"]]
    assert reply["causation_id"] == before["run"]["trigger"]
    assert json.loads((root / "native-resume.json").read_text()) == {
        "agent": before["run"]["agent"], "count": 1,
    }
    (root / "resumed").touch()


async def prepare_plan(root, pm):
    from mozaiksai.core.session import create_routed_chat_session

    # An owned predecessor session supplies a genuine build binding. Its
    # workflow never runs and this fixture does not claim a generated build.
    draft = await wait_for(root / "draft.json")
    source = await create_routed_chat_session(
        workflow_id="ValueEngine", app_id=draft["chat_app_id"], user_id=draft["owner_user_id"],
        context_variables={}, trigger_meta={"trigger_source": "chat"},
        build_registry_id=draft["build_registry_id"], persistence_manager=pm,
    )
    live.write_json(root / "source.json", {"chat": source})


async def plan_review(root, pm, session):
    from factory_app.workflows.AgentGenerator.tools.mermaid_sequence_diagram import (
        mermaid_sequence_diagram,
    )
    from factory_app.workflows.AgentGenerator.tools.pattern_selection import (
        pattern_selection,
        selection_fingerprint,
        validate_selection,
    )
    from mozaiksai.core.workflow.context.adapter import create_context_container
    from mozaiksai.core.workflow.workflow_manager import workflow_manager

    chat, app = session["chat_id"], session["app_id"]
    assert session["workflow_name"] == "AgentGenerator"
    record = workflow_manager.get_ui_tool_record("WorkflowPlanReview")
    assert record["workflow_name"] == "AgentGenerator" and record["agent"] == "ProjectOverviewAgent"
    assert record["fn"] == "mermaid_sequence_diagram" and record["mode"] == "artifact"
    binding = (await owned(pm, session))["run_build_binding"]
    draft = await wait_for(root / "draft.json")
    source = await (await pm._coll()).find_one({
        "_id": (await wait_for(root / "source.json"))["chat"], "app_id": app,
        "user_id": session["user_id"], "workflow_name": "ValueEngine",
    })
    assert source["run_build_binding"] == binding and binding["build_id"]
    assert binding["build_registry_id"] == draft["build_registry_id"]
    assert binding["target_app_id"] == draft["app_id"] and binding["phase"] == "genesis"
    scope = {"chat_id": chat, "app_id": app}
    assert not await pm.load_run_history(**scope)
    await pm.append_run_user_message(**scope, content="Review the triage workflow.")
    assert len(await pm.load_run_history(**scope)) == 1
    (root / "plan-seeded").touch()
    await wait_for(root / "plan-connected")
    ctx = create_context_container(initial={
        **scope, "user_id": session["user_id"], "workflow_name": "AgentGenerator",
        "run_build_binding": binding, "coding_participation": "collaborative",
    })
    selection = {
        "pack_name": "Support Triage", "is_multi_workflow": False,
        "pack_partition_reason": "Triage classifies support requests.",
        "workflows": [{
            "name": "Triage", "role": "primary", "description": "Classify requests.",
            "pattern_id": 1, "pattern_name": "Pipeline", "initial_agent": "WorkflowBundleBuilderAgent",
            "initial_message": "Classify user requests.", "depends_on": [],
        }],
    }
    assert pattern_selection(PatternSelection=selection, context_variables=ctx) == {
        "outcome": "selected", "workflow_count": 1,
    }
    fingerprint = selection_fingerprint(validate_selection(selection, ctx))
    task = asyncio.create_task(mermaid_sequence_diagram(
        MermaidSequenceDiagram={
            "workflow_name": "Triage", "legend": [], "notes": None,
            "diagram": "sequenceDiagram\n    participant Owner\n    participant Triage\n\n    Owner->>Triage: Classify request",
            "agent_message": "Review the triage workflow.",
        },
        context_variables=ctx,
    ))
    try:
        while not (root / "plan-visible").exists():
            if task.done():
                raise AssertionError("Plan review ended without an answer") from task.exception()
            await asyncio.sleep(0.1)
        from mozaiksai.hosts import runtime

        snapshot = await unanswered(pm, runtime.simple_transport, session, cold=False)
        review = ctx.get("workflow_plan_review")
        assert review["status"] == "pending" and review["selection_hash"] == fingerprint
        assert review["review_id"].startswith("workflow_review_")
        assert review["review_id"] == snapshot["state"]["payload"]["review_id"]
        live.write_json(root / "plan-before.json", {**snapshot, "binding": binding, "fingerprint": fingerprint})
        while not (root / "host-stop").exists():
            if task.done():
                raise AssertionError("Plan review ended without an answer") from task.exception()
            await asyncio.sleep(0.1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled() and ctx.get("workflow_plan_review")["status"] == "pending"


async def observe_inline_lease(root, phase):
    """Read only the test chat's lease. Never release it or wait out its expiry."""
    from datetime import UTC, datetime
    from hashlib import sha256

    from mozaiksai.core.runtime.persistence import distributed_lock as locks

    session = await wait_for(root / "inline.json")
    key = locks.chat_lock_resource(session["app_id"], session["chat_id"])
    assert locks.get_chat_lock_mode() is locks.ChatLockMode.REQUIRED
    collection = locks._get_lock_collection()
    assert collection is not None
    row = await collection.find_one({"resource": key}, {"holder_id": 1, "expires_at": 1})
    now = datetime.now(UTC).timestamp()
    digest = sha256(row["holder_id"].encode()).hexdigest() if row else None
    expiry = row["expires_at"].replace(tzinfo=UTC).timestamp() if row else None
    local = locks._process_leases.get(key)
    matches = bool(local and not local.lost and row and local.holder_id == row["holder_id"])
    if phase == "held":
        assert matches and expiry > now
        live.write_json(root / "held-lease.json", {"digest": digest, "expiry": expiry})
        return
    held = await wait_for(root / "held-lease.json")
    if (root / "crash-request.json").exists():
        if phase == "reopened":
            # A final renewal can race generation one's last observation.
            assert row and digest == held["digest"] and expiry >= held["expiry"], "Missing previous lease"
            live.write_json(root / "orphan.json", {"digest": digest, "expiry": expiry})
        held = await wait_for(root / "orphan.json")
        if phase in {"reopened", "before-resume", "crash-refused"}:
            assert row and digest == held["digest"] and local is None, "Expected the previous process's lease"
            assert expiry == held["expiry"] and now < expiry, "Missed the unmodified orphan lease window"
    live.write_json(root / f"lease-{phase}.json", {
        "before_expiry": now < held["expiry"], "row_present": row is not None,
        "same_holder": digest == held["digest"], "row_live": bool(row and expiry > now),
        "local_holder": local is not None, "local_matches_row": matches,
    })


async def pending_reviews(root, cold):
    from mozaiksai.hosts import runtime

    pm, transport = runtime.persistence_manager, runtime.simple_transport
    inline = await wait_for(root / "inline.json")
    assert inline["workflow_name"] == WORKFLOW
    if not cold:
        await wait_for(root / "inline-visible")
        snapshot = await unanswered(pm, transport, inline, cold=False)
        run = await pending_channel(pm, inline)
        assert calls(root) == [[os.getpid(), "IntakeAgent"], [os.getpid(), "ReviewAgent"]]
        live.write_json(root / "inline-before.json", {**snapshot, "run": run, "calls": calls(root)})
        await prepare_plan(root, pm)
        await plan_review(root, pm, await wait_for(root / "plan.json"))
        return

    before = await wait_for(root / "inline-before.json")
    for name in ("plan", "inline"):
        session = await wait_for(root / f"{name}.json")
        original = await wait_for(root / f"{name}-before.json")
        await wait_for(root / f"{name}-denied")
        saved = await unanswered(pm, transport, session, cold=True)
        assert saved == {key: original[key] for key in saved}
        assert calls(root) == before["calls"]
        if name == "plan":
            assert (await owned(pm, session))["run_build_binding"] == original["binding"]
        else:
            assert await pending_channel(pm, inline) == before["run"]
            await observe_inline_lease(root, "before-resume")
        (root / f"{name}-unchanged").touch()
    await resume_inline(root, pm, transport, inline, before)


async def host(root: Path, port: int) -> None:
    def local_only(event, args):
        if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] not in {"127.0.0.1", "::1"}:
            (root / "unexpected-egress").touch()
            raise RuntimeError("Only loopback services are admitted in the recovery test")

    sys.addaudithook(local_only)
    import pytest

    os.environ.update(STUDIO)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENAI_API_KEY", "test-only")
        patch.setenv("OPENAI_BASE_URL", "https://provider.invalid/v1")
        script_provider(root, patch)
        if (root / "restart-requested").exists():
            from ag2.network import AgentClient

            native_resume = AgentClient.resume_pending_turns

            async def observe_resume(client):
                count = await native_resume(client)
                with (root / "native-resume.json").open("x") as receipt:
                    json.dump({"agent": client.agent_id, "count": count}, receipt)
                return count

            patch.setattr(AgentClient, "resume_pending_turns", observe_resume)
        await serve(root, port)


def child_identity(state):
    return {key: state[key] for key in ("run_id", "api_generation", "api_pid", "owner_pid")}


def crash_owned_child(root):
    """Exit only this disposable API child at the owner's restart barrier."""
    state = json.loads((root / "environment.json").read_text())
    request = json.loads((root / "crash-request.json").read_text())
    if (
        sys.argv[1:3] != ["_host", "--evidence-dir"] or evidence_path(sys.argv[3]) != root
        or state["status"] != "restarting" or state["api_generation"] != 1
        or state["owner_pid"] != os.getppid() or state["api_pid"] != os.getpid()
        or not (root / "host-stop").is_file() or not (root / "restart-requested").is_file()
        or request != child_identity(state)
    ):
        raise RuntimeError("Crash request does not match the owned disposable API")
    live.write_json(root / "crash-entered.json", request)
    os._exit(73)  # Deliberately bypass ASGI shutdown and lease release in generation one.


async def serve(root: Path, port: int) -> None:
    import uvicorn

    from mozaiksai.hosts.studio import app

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="on", access_log=False))

    cold = (root / "restart-requested").exists()

    async def exercise():
        assert cold == (root / "saved.json").exists()
        if cold:
            while not server.started:
                await asyncio.sleep(0.1)
            await observe_inline_lease(root, "reopened")
        await review(root, server)
        await pending_reviews(root, cold)

    async def watch():
        task = asyncio.create_task(exercise())
        try:
            while not (root / "host-stop").exists():
                if task.done():
                    task.result()
                await asyncio.sleep(0.1)
            if not cold and (root / "restart-requested").exists():
                await observe_inline_lease(root, "held")
                if (root / "crash-request.json").exists():
                    crash_owned_child(root)
        finally:
            server.should_exit = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if not task.cancelled():
                task.result()

    watcher = asyncio.create_task(watch())
    try:
        await server.serve()
        assert server.started
        if watcher.done():
            watcher.result()
        assert (root / "host-stop").exists()
        await watcher
        (root / f"stopped-{os.getpid()}").touch()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def run(root: Path, scenario: str = "graceful") -> None:
    from scripts.generated_ui_acceptance import bundle_digest

    for folder in (live.REPO, live.REPO / "web_shell"):
        if any((folder / name).exists() for name in (".env", ".env.local", ".env.production", ".env.production.local")):
            raise RuntimeError("Use a clean acceptance checkout without dotenv files")
    digest = bundle_digest(FACTORY / "app")
    config = root / "environment.json"
    owner = subprocess.Popen(
        [sys.executable, "-m", "tests.helpers.studio_approval_recovery", "owner", str(root)],
        env=live.clean_environment(dict(os.environ), {"PYTHON_DOTENV_DISABLED": "1"}),
    )
    try:
        deadline = time.monotonic() + 180
        while not config.exists() or json.loads(config.read_text())["status"] != "ready":
            if owner.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("Studio owner failed readiness")
            time.sleep(0.25)
        state = json.loads(config.read_text())
        if scenario == "crash":
            assert state["owner_pid"] == owner.pid and state["api_generation"] == 1
            live.write_json(root / "crash-request.json", child_identity(state))
        state["frontend_env"].update(STUDIO)
        state["bundle_sha256"] = digest
        with live.frontend_preview(state, root, dict(os.environ)) as preview:
            browser = subprocess.run([
                "node", "playwright/studio/approval-recovery.mjs", str(root), str(live.__file__), scenario,
            ], cwd=live.REPO / "web_shell", env=preview["env"], timeout=325 if scenario == "crash" else 250, check=False)
    finally:
        try:
            if owner.poll() is None:
                if config.exists() and json.loads(config.read_text())["status"] == "ready":
                    live.request_action("stop", root)
                else:
                    owner.send_signal(signal.SIGINT)
        finally:
            owner.wait(timeout=120)
            if (root / "host-error.json").exists():
                print("Studio child failure:", (root / "host-error.json").read_text(), flush=True)
            if (root / "agent-calls").is_file():
                known = {"IntakeAgent", "ReviewAgent", "ArtifactAgent", "SynthesisAgent"}
                print("Scripted requests:", [a if a in known else "other" for _, a in calls(root)], flush=True)
            for phase in ("reopened", "before-resume", "crash-refused", "refused", "fresh", "settled"):
                evidence = root / f"lease-{phase}.json"
                if evidence.exists():
                    print("Inline chat lease", phase, json.loads(evidence.read_text()), flush=True)
            final = json.loads(config.read_text())
            assert final["cleanup_status"] == "complete" and not final.get("forced_api_stop")
            print("Studio cleanup complete", flush=True)
            assert owner.returncode == 0 and not (root / "unexpected-egress").exists()
    if not (root / "verified").is_file():
        browser.check_returncode()
    assert final["api_generation"] == 2 and final["api_pid"] != state["api_pid"]
    assert final["containers"] == state["containers"]
    if scenario == "crash":
        assert json.loads((root / "crash-entered.json").read_text()) == child_identity(state)
        assert not (root / f"stopped-{state['api_pid']}").exists()
    else:
        assert (root / f"stopped-{state['api_pid']}").is_file()
    assert (root / f"stopped-{final['api_pid']}").is_file()
    assert (root / "verified").is_file()
    assert [json.loads(line) for line in (root / "invocations").read_text().splitlines()] == [
        {"variable": "approved", "value": True, "tool": TOOL},
    ]
    print("Studio processes:", state["api_pid"], final["api_pid"], "one approval hook", flush=True)
    browser.check_returncode()
    assert (root / "resumed").is_file()
    if scenario == "crash":
        for phase in ("reopened", "before-resume", "crash-refused"):
            observed = json.loads((root / f"lease-{phase}.json").read_text())
            assert observed["before_expiry"] and observed["row_live"] and observed["same_holder"]
            assert observed["row_present"] and not observed["local_holder"]
    for phase in (("settled",) if scenario == "crash" else ("reopened", "before-resume", "settled")):
        observed = json.loads((root / f"lease-{phase}.json").read_text())
        assert not observed["row_present"] and not observed["local_holder"]
        if phase == "reopened":
            assert observed["before_expiry"], "Cold observation came after lease expiry"
    fresh = json.loads((root / "lease-fresh.json").read_text())
    assert fresh["before_expiry"] is (scenario != "crash")
    assert fresh["row_live"] and not fresh["same_holder"] and fresh["local_matches_row"]
    assert calls(root) == [
        [state["api_pid"], "IntakeAgent"], [state["api_pid"], "ReviewAgent"],
        [final["api_pid"], "ReviewAgent"], [final["api_pid"], "ArtifactAgent"],
        [final["api_pid"], "SynthesisAgent"],
    ]
    print("Native AG2 resumed one pending turn. One review packet matched its original trigger.", flush=True)
    print("Scripted AG2 HTTP: intake, interrupted review, fresh review, one artifact, one synthesis.", flush=True)


def evidence_path(value: str) -> Path:
    path = Path(value).resolve()
    if path.parent.parent != live.EVIDENCE_ROOT.resolve() or path.name != "studio":
        raise ValueError("Expected the disposable Studio test directory")
    return path


if __name__ == "__main__":
    if sys.argv[1:2] == ["_host"]:
        root = evidence_path(sys.argv[3])
        if json.loads((root / "environment.json").read_text())["owner_pid"] != os.getppid():
            raise RuntimeError("Only the disposable service owner may launch this host")
        try:
            asyncio.run(host(root, int(sys.argv[5])))
        except Exception as exc:
            frames = [f"{Path(frame.filename).name}:{frame.lineno}" for frame in traceback.extract_tb(exc.__traceback__)]
            live.write_json(root / "host-error.json", {"error": type(exc).__name__, "source": frames[-6:]})
            raise
    elif sys.argv[1:2] == ["owner"]:
        settings = SimpleNamespace(
            workspace=FACTORY, api_port=18443, web_port=14443, oidc_port=28443, mongo_port=27443,
            native_callback=None, client_origin=None,
        )
        live.run(settings, evidence_path(sys.argv[2]), host_driver=Path(__file__))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--crash", action="store_const", dest="scenario", const="crash")
        mode.add_argument("--ask-return", action="store_const", dest="scenario", const="ask-return")
        parser.set_defaults(scenario="graceful")
        args = parser.parse_args()
        live.EVIDENCE_ROOT.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=live.EVIDENCE_ROOT) as tmp:
            run(Path(tmp) / "studio", args.scenario)
