"""Exercise the rehearsal files through stock loading, permissions, dispatch and record CAS.

The backing collection is in memory. Only the worker rehearsal verifies OIDC,
the browser, MongoDB and export continuity.
"""

from collections import defaultdict
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from factory_app.workflows.AppGenerator.tools.app_validation import (
    validate_module_implementation_contract,
)
from factory_app.workflows.AppGenerator.tools.generated_bundle_scanner import scan_generated_bundle
from mozaiksai.core.auth.dependencies import UserPrincipal
from mozaiksai.core.runtime.app.loader import AppLoader
from mozaiksai.core.runtime.app.module_permissions import resolve_module_permissions
from mozaiksai.core.runtime.composition.module_authority import ModuleDispatchAuthority
from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor, ModuleRequest
from mozaiksai.core.runtime.persistence.adapter import PersistencePrincipal
from scripts.reference_lending.fixture import APP_ID, build_fixture
from tests.test_appgenerator_module_write_actions import _RawCollection


def test_lending_fixture_is_deterministic_and_closed():
    files = build_fixture()
    assert files == build_fixture()
    assert scan_generated_bundle(files) == []
    assert validate_module_implementation_contract(files)["passed"]
    assert not any(path.startswith("workflows/") for path in files)


@pytest.mark.asyncio
async def test_lending_rehearsal_enforces_roles_and_versions(tmp_path, monkeypatch):
    for path, data in build_fixture().items():
        target = tmp_path / "app" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data, encoding="utf-8")
    loaded = await AppLoader.load(str(tmp_path / "app"))
    assert not loaded.failed_module_names
    assert loaded.auth_contract.auth_required
    assert loaded.auth_contract.routes.post_login_default == "/library"
    app = SimpleNamespace(state=SimpleNamespace(auth_contract=loaded.auth_contract))
    raw = _RawCollection()
    executor = ModuleExecutor(data_contract=loaded.data_contract, persistence_client=defaultdict(lambda: defaultdict(lambda: raw)))
    monkeypatch.setattr(executor, "_emit_dispatch_audit", AsyncMock())
    module, = loaded.modules
    executor.register_loaded_module(module)

    async def dispatch(actor, role, action, **params):
        principal = UserPrincipal(actor, None, None, [role], [], {}, auth_provenance="token_validated")
        authority = ModuleDispatchAuthority(
            actor_id=actor, kind="authenticated_user", permission_mode="enforce", reason="rehearsal test",
            permissions=tuple(resolve_module_permissions(principal, app=app)),
        )
        return await executor.execute(ModuleRequest(
            app_id=APP_ID, module="borrowing", action=action, params=params, user_id=actor, authority=authority,
            persistence_principal=PersistencePrincipal.from_authenticated_user(principal),
        ))

    member = ("one", "member")
    peer = ("two", "member")
    reviewer = ("three", "coordinator")
    inputs = {"tool_id": "tool-1", "requested_start_date": "2027-01-04", "requested_duration_days": 2, "reason": "Repair"}
    create, approve, listing = "create_borrow_request", "approve_borrow_request", "list_borrow_requests"
    assert (await dispatch(*reviewer, create, **inputs)).error_code == "PERMISSION_DENIED"
    assert (await dispatch(*member, create, **inputs, status="approved")).error_code == "INVALID_PARAMS"
    assert (await dispatch(*member, create, **inputs, requester_user_id="two")).error_code == "INVALID_PARAMS"
    assert not raw.rows
    result = await dispatch(*member, create, **inputs)
    assert result.success, result
    saved = result.data
    assert saved["requester_user_id"] == "one" and saved["status"] == "pending"
    assert all(saved[key] == value for key, value in inputs.items())
    identity = {"borrow_request_id": saved["borrow_request_id"]}
    version = {"expected_updated_at": saved["updated_at"]}
    before = deepcopy(raw.rows)
    assert (await dispatch(*peer, listing)).data == {"items": [], "can_approve": False}
    assert (await dispatch(*peer, "get_borrow_requests", **identity)).error_code == "RECORD_NOT_FOUND"
    assert (await dispatch(*member, approve, **identity, **version)).error_code == "PERMISSION_DENIED"
    assert (await dispatch(*reviewer, approve, **identity)).error_code == "INVALID_PARAMS"
    stale = await dispatch(*reviewer, approve, **identity, expected_updated_at="2000-01-01T00:00:00Z")
    assert stale.error_code == "RECORD_CONFLICT"
    assert raw.rows == before
    assert (await dispatch(*reviewer, listing)).data == {"items": [saved], "can_approve": True}
    approved = await dispatch(*reviewer, approve, **identity, **version)
    assert approved.success, approved
    assert approved.data["updated_at"] != saved["updated_at"]
    assert approved.data == {**saved, "status": "approved", "updated_at": approved.data["updated_at"]}
    assert (await dispatch(*reviewer, approve, **identity, **version)).error_code == "RECORD_CONFLICT"
    for actor in (member, reviewer):
        assert (await dispatch(*actor, listing)).data["items"] == [approved.data]
