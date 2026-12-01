from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mozaiksai.core.auth import UserPrincipal, require_user_scope
from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
from mozaiksai.core.session import launcher
from mozaiksai.core.workflow.workflow_manager import workflow_manager
from mozaiksai.hosts.routers import workflows


def principal():
    return UserPrincipal(user_id="member", app_id="customer-app", email=None, name=None,
                         roles=[], scopes=[], raw_claims={}, auth_provenance="token_validated")


@pytest.fixture
def trigger(monkeypatch):
    app = FastAPI()
    app.include_router(workflows.router)
    app.dependency_overrides[require_user_scope] = principal
    prepare = AsyncMock(return_value=SimpleNamespace(workflow_id="Draft"))
    launch = AsyncMock(return_value=SimpleNamespace(
        chat_id="new-chat", workflow_id="Draft", requested_workflow_id="Draft", journey_id=None,
        websocket_url="/ws/Draft/customer-app/new-chat/member", trigger_source="page",
        routing_explanation="", rerouted_by_dependency=False,
    ))
    monkeypatch.setattr(workflows, "prepare_routed_workflow_launch", prepare)
    monkeypatch.setattr(workflows, "launch_prepared_workflow", launch)
    monkeypatch.setattr(workflow_manager, "get_all_workflow_names", lambda: ["Draft", "Worker"])
    monkeypatch.setattr(workflow_manager, "get_config", lambda name: {
        "workflow_startup_mode": "BackendOnly" if name == "Worker" else "UserDriven",
    })
    return TestClient(app), prepare, launch


def test_page_workflow_action_uses_shared_launcher_and_returns_hook_navigation(trigger):
    client, prepare, launch = trigger
    response = client.post("/api/workflows/trigger", json={
        "workflow_id": "Draft", "trigger_source": "page", "action_id": "create_draft",
        "context_variables": {"record_id": "record-1"}, "app_id": "customer-app", "user_id": "member",
    })
    assert response.status_code == 200
    assert response.json() == {
        "execution_mode": "workflow", "chat_id": "new-chat", "workflow_id": "Draft",
        "requested_workflow_id": "Draft", "journey_id": None,
        "websocket_url": "/ws/Draft/customer-app/new-chat/member", "trigger_source": "page",
        "routing_explanation": "", "rerouted_by_dependency": False,
    }
    prepare.assert_awaited_once_with(
        workflow_id="Draft", app_id="customer-app", user_id="member", trigger_source="page",
        context_variables={"record_id": "record-1"}, journey_id=None,
        extra_trigger_meta={"action_id": "create_draft"},
    )
    launch.assert_awaited_once_with(prepare.return_value)


@pytest.mark.parametrize("overrides", [
    {"app_id": "foreign-app"}, {"user_id": "other-person"},
])
def test_generic_trigger_keeps_authenticated_scope(trigger, overrides):
    client, prepare, launch = trigger
    response = client.post("/api/workflows/trigger", json={"workflow_id": "Draft", **overrides})
    assert response.status_code == 403
    prepare.assert_not_awaited()
    launch.assert_not_awaited()


@pytest.mark.parametrize("overrides", [
    {"trigger_source": "refinement"}, {"retry_failed": True}, {"settings_selection": {}},
    {"trigger_payload": {"refinement_request": {}}},
    {"build_registry_id": "untrusted-build"}, {"workflow_id": None},
])
def test_generic_trigger_does_not_accept_studio_management_requests(trigger, overrides):
    client, prepare, launch = trigger
    response = client.post("/api/workflows/trigger", json={"workflow_id": "Draft", **overrides})
    assert response.status_code == 422
    prepare.assert_not_awaited()
    launch.assert_not_awaited()


@pytest.mark.parametrize("name,status", [("Missing", 404), ("Worker", 403), ("../Draft", 400)])
def test_generic_trigger_requires_loaded_user_reachable_workflow(trigger, name, status):
    client, prepare, launch = trigger
    response = client.post("/api/workflows/trigger", json={"workflow_id": name})
    assert response.status_code == status
    prepare.assert_not_awaited()
    launch.assert_not_awaited()


def test_dependency_redirect_cannot_manually_start_backend_worker(trigger):
    client, prepare, launch = trigger
    prepare.return_value.workflow_id = "Worker"
    response = client.post("/api/workflows/trigger", json={"workflow_id": "Draft"})
    assert response.status_code == 403
    prepare.assert_awaited_once()
    launch.assert_not_awaited()


def test_generic_trigger_enforces_existing_platform_prerequisite_hook(trigger, monkeypatch):
    client, _, launch = trigger
    hooks = PlatformHookRegistry()
    hooks.register_bundle({"chat_prereqs": lambda **_: (False, "This member cannot start this workflow")}, source="test")
    monkeypatch.setattr(launcher, "get_platform_hooks", lambda: hooks)
    monkeypatch.setattr(workflows, "prepare_routed_workflow_launch", launcher.prepare_routed_workflow_launch)
    response = client.post("/api/workflows/trigger", json={"workflow_id": "Draft"})
    assert response.status_code == 400
    assert response.json()["detail"] == "This member cannot start this workflow"
    launch.assert_not_awaited()


_HOST_DISPATCH_PROBE = r'''
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from fastapi import HTTPException
from fastapi.testclient import TestClient
from mozaiksai.core.auth import UserPrincipal, require_user_scope
from mozaiksai.core.workflow.workflow_manager import workflow_manager
from mozaiksai.hosts import platform
from mozaiksai.hosts.routers import workflows

member = UserPrincipal(user_id="member", app_id="customer-app", email=None, name=None, roles=[], scopes=[], raw_claims={}, auth_provenance="token_validated")
platform.app.dependency_overrides[require_user_scope] = lambda: member
workflow_manager.get_all_workflow_names = lambda: ["Draft"]
workflow_manager.get_config = lambda _: {"workflow_startup_mode": "UserDriven"}
workflows.prepare_routed_workflow_launch = AsyncMock(return_value=SimpleNamespace(workflow_id="Draft"))
workflows.launch_prepared_workflow = AsyncMock(return_value=SimpleNamespace(chat_id="chat", workflow_id="Draft", requested_workflow_id="Draft", journey_id=None, websocket_url="/ws/Draft/customer-app/chat/member", trigger_source="page", routing_explanation="", rerouted_by_dependency=False))
client = TestClient(platform.app)
ordinary = client.post("/api/workflows/trigger", json={"workflow_id": "Draft", "trigger_source": "page"})
management = client.post("/api/workflows/trigger", json={"trigger_source": "refinement"})
from mozaiksai.hosts import studio
def studio_guard():
    raise HTTPException(status_code=418, detail="studio-handler-selected")
studio.app.dependency_overrides[studio.require_studio_user] = studio_guard
studio_response = TestClient(studio.app).post("/api/workflows/trigger", json={"trigger_source": "refinement"})
print(json.dumps({"ordinary_status": ordinary.status_code, "ordinary": ordinary.json(), "management_status": management.status_code, "studio_status": studio_response.status_code, "studio": studio_response.json()}))
'''


def test_real_platform_dispatches_page_launch_before_studio_import_and_studio_keeps_precedence():
    # A cold process prevents another test's Studio import from adding its route
    # to the shared runtime FastAPI object and hiding a platform-only 404.
    env = {key: value for key, value in os.environ.items() if not key.startswith("COV_CORE_")}
    result = subprocess.run([sys.executable, "-c", _HOST_DISPATCH_PROBE],
                            cwd=Path(__file__).resolve().parents[1], env=env,
                            capture_output=True, text=True, check=True, timeout=60)
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["ordinary_status"] == 200, report
    assert report["ordinary"]["chat_id"] == "chat", report
    assert report["management_status"] == 422, report
    assert report["studio_status"] == 418, report
    assert report["studio"]["detail"] == "studio-handler-selected", report
