"""Signed-in Studio recovery on the disposable Mongo and Keycloak test services.

Run python -m tests.helpers.studio_approval_recovery from an isolated checkout.
A seeded user turn and a real UI tool replace generation. No model is called.
"""

from __future__ import annotations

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


async def host(root: Path, port: int) -> None:
    import uvicorn

    def local_only(event, args):
        if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] not in {"127.0.0.1", "::1"}:
            (root / "unexpected-egress").touch()
            raise RuntimeError("Only loopback services are admitted in the recovery test")

    sys.addaudithook(local_only)
    os.environ.update(STUDIO)
    from mozaiksai.hosts.studio import app

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="on", access_log=False))

    async def watch():
        task = asyncio.create_task(review(root, server))
        try:
            while not (root / "host-stop").exists():
                if task.done():
                    task.result()
                await asyncio.sleep(0.1)
        finally:
            server.should_exit = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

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


def run(root: Path) -> None:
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
        state["frontend_env"].update(STUDIO)
        state["bundle_sha256"] = digest
        with live.frontend_preview(state, root, dict(os.environ)) as preview:
            browser = subprocess.run([
                "node", "playwright/studio/approval-recovery.mjs", str(root), str(live.__file__),
            ], cwd=live.REPO / "web_shell", env=preview["env"], timeout=250, check=False)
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
            final = json.loads(config.read_text())
            assert final["cleanup_status"] == "complete" and not final.get("forced_api_stop")
            print("Studio cleanup complete", flush=True)
            assert owner.returncode == 0 and not (root / "unexpected-egress").exists()
    if not (root / "verified").is_file():
        browser.check_returncode()
    assert final["api_generation"] == 2 and final["api_pid"] != state["api_pid"]
    assert final["containers"] == state["containers"]
    assert (root / f"stopped-{state['api_pid']}").is_file()
    assert (root / f"stopped-{final['api_pid']}").is_file()
    assert (root / "verified").is_file()
    assert [json.loads(line) for line in (root / "invocations").read_text().splitlines()] == [
        {"variable": "approved", "value": True, "tool": TOOL},
    ]
    print("Studio processes:", state["api_pid"], final["api_pid"], "one approval hook", flush=True)
    browser.check_returncode()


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
        live.EVIDENCE_ROOT.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=live.EVIDENCE_ROOT) as tmp:
            run(Path(tmp) / "studio")
