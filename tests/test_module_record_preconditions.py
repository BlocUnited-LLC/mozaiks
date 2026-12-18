"""The version an editor saw must survive dispatch, rereads and competing writes."""
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import yaml

from mozaiksai.core.runtime.composition.module_authority import ModuleDispatchAuthority
from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor, ModuleRequest
from mozaiksai.core.runtime.persistence.adapter import PersistencePrincipal
from mozaiksai.core.runtime.persistence.collection_writes import RecordConflictError
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    materialize_module_write_implementations,
)
from tests.test_appgenerator_module_write_actions import (
    MANIFEST,
    MODULE,
    _context,
    _contract,
    _files,
    _import_backend,
    _plan,
    _RawCollection,
)

STAMP = datetime(2099, 1, 1, 12, 0, 0, 123000, tzinfo=UTC)
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["task_id", "expected_updated_at"],
    "properties": {"task_id": {"type": "string"}, "expected_updated_at": {"type": "string"}},
}


@pytest.fixture
def dispatch(monkeypatch):
    storage = _RawCollection()
    storage.rows.append(dict(app_id="app", user_id="alice", task_id="a", updated_at=STAMP, approved=False))
    events = []

    class Actions:
        async def approve(self, ctx, task_id):
            # A handler that rereads the latest row cannot replace the editor's version.
            collection = ctx.persistence.collection(MODULE, "Task")
            current = await collection.find_one({"task_id": task_id})
            await collection.update_one(
                {"task_id": task_id, "approved": False, **({"updated_at": current["updated_at"]} if current else {})},
                {"$set": {"approved": True}},
            )
            events.append("approved")
            return {"ok": True}

        async def revise(self, ctx, **params):
            assert params == {"task_id": "a"}
            await ctx.persistence.collection(MODULE, "tasks").update_one(
                {"task_id": params["task_id"]}, {"$set": {"title": "revision", "updated_at": STAMP}},
            )
            events.append("revised")
            return {"ok": True}

        async def remove(self, ctx, task_id):
            await ctx.persistence.collection(MODULE, "tasks").delete_one({"task_id": task_id})
            events.append("deleted")
            return {"ok": True}

        async def wrong_target(self, ctx, task_id):
            # A faulty repository selected another row after the user chose 'a'.
            await ctx.persistence.collection(MODULE, "tasks").update_one(
                {"task_id": "b"}, {"$set": {"approved": True}},
            )
            events.append("approved")
            return {"ok": True}

    executor = ModuleExecutor(data_contract=_contract(), persistence_client=defaultdict(lambda: defaultdict(lambda: storage)))
    monkeypatch.setattr(executor, "_emit_dispatch_audit", AsyncMock())
    names = ["approve", "revise", "remove", "wrong_target"]
    executor.register(MODULE, Actions(), action_method_map={name: name for name in names},
                      action_schemas={name: {"input": SCHEMA} for name in names})

    async def call(action, user="alice", **params):
        authority = ModuleDispatchAuthority(
            kind="authenticated_user", permission_mode="enforce", reason="test request", actor_id=user,
        )
        request = ModuleRequest(
            module=MODULE, action=action, app_id="app", user_id=user, params={"task_id": "a", **params},
            authority=authority, persistence_principal=PersistencePrincipal(user_id=user),
        )
        return await executor.execute(request)

    return call, storage, events


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["approve", "revise", "remove"])
async def test_stale_tab_cannot_commit_or_emit(dispatch, action):
    call, storage, events = dispatch
    prior = STAMP.isoformat()
    assert (await call("revise", expected_updated_at=prior)).success
    saved = storage.rows[0].copy()
    assert saved["updated_at"] == STAMP + timedelta(milliseconds=1)
    assert (await call(action, expected_updated_at=prior)).error_code == "RECORD_CONFLICT"
    assert storage.rows == [saved] and events == ["revised"]
    fresh = saved["updated_at"].isoformat().replace("+00:00", "Z")
    assert (await call(action, expected_updated_at=fresh)).success
    assert len(events) == 2


@pytest.mark.asyncio
async def test_version_cannot_override_owner_or_domain_guards(dispatch):
    call, storage, events = dispatch
    version = STAMP.isoformat()
    assert not (await call("approve", user="bob", expected_updated_at=version)).success
    assert not storage.rows[0]["approved"] and not events
    assert (await call("approve", expected_updated_at="2099-01-01T07:00:00.123-05:00")).success
    current = storage.rows[0]["updated_at"].isoformat()
    assert (await call("approve", expected_updated_at=current)).error_code == "RECORD_CONFLICT"
    assert events == ["approved"]


@pytest.mark.asyncio
async def test_handler_cannot_switch_records_even_if_the_timestamps_match(dispatch):
    call, storage, events = dispatch
    storage.rows.append({**storage.rows[0], "task_id": "b"})
    result = await call("wrong_target", task_id="a", expected_updated_at=STAMP.isoformat())
    assert result.error_code == "RECORD_CONFLICT"
    assert not any(row["approved"] for row in storage.rows) and not events


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [
    {}, {"expected_updated_at": None}, {"expected_updated_at": "not a timestamp"},
    {"expected_updated_at": "2099-01-01T12:00:00.123"}, {"expected_updated_at": "2099-01-01T12:00:00.123001Z"},
    {"expected_updated_at": "2099-01-01T12:00:00+00:99"}, {"expected_updated_at": "9999-12-31T23:59:59.999Z"},
    {"expected_updated_at": {"$ne": None}},
])
async def test_missing_or_malformed_version_fails_before_dispatch(dispatch, params):
    call, storage, events = dispatch
    assert (await call("approve", **params)).error_code == "INVALID_PARAMS"
    assert storage.rows[0]["updated_at"] == STAMP and not events


@pytest.mark.asyncio
async def test_canonical_update_invalidates_custom_approval_even_when_clock_moves_back(dispatch, tmp_path, monkeypatch):
    call, storage, events = dispatch
    files = _files()
    manifest = yaml.safe_load(files[MANIFEST])
    manifest["actions"].append({"id": "approve", "handler_method": "approve", "input_schema": SCHEMA})
    files[MANIFEST] = yaml.safe_dump(manifest)
    files.update(materialize_module_write_implementations(files, app_build_plan=_plan(), data_contract=_contract()))
    handler, _ = _import_backend(tmp_path, monkeypatch, files, "versioned_writes")
    ctx = _context(storage, "alice")
    storage.rows[0].update(title="First", created_at=STAMP, priority="normal", is_completed=False)
    updated = await handler.TaskManagementHandler().update_task(ctx, task_id="a", title="Second")
    assert updated["item"]["updated_at"] == STAMP + timedelta(milliseconds=1)
    assert (await call("approve", expected_updated_at=STAMP.isoformat())).error_code == "RECORD_CONFLICT"
    from versioned_writes import repo

    with pytest.raises(RecordConflictError):
        await repo.update_task(ctx, "a", {"title": "Stale"}, previous=STAMP)
    assert storage.rows[0]["title"] == "Second" and not events and not storage.rows[0]["approved"]


@pytest.mark.asyncio
@pytest.mark.parametrize("unrelated", [False, True])
async def test_action_without_owned_storage_keeps_its_business_parameter(monkeypatch, unrelated):
    class Business:
        async def schedule(self, ctx, task_id, expected_updated_at):
            return {"when": expected_updated_at}

    contract = _contract()
    contract["surfaces"][0]["surface_id"] = "other"
    contract["surfaces"][0]["collections"][0]["ownership"]["surface_id"] = "other"
    executor = ModuleExecutor(data_contract=contract if unrelated else None)
    monkeypatch.setattr(executor, "_emit_dispatch_audit", AsyncMock())
    executor.register(MODULE, Business(), action_method_map={"schedule": "schedule"},
                      action_schemas={"schedule": {"input": SCHEMA}})
    result = await executor.execute(ModuleRequest(
        module=MODULE, action="schedule", app_id="app", user_id="alice",
        params={"task_id": "a", "expected_updated_at": "next week"},
        authority=ModuleDispatchAuthority(kind="authenticated_user", permission_mode="enforce",
                                          reason="test request", actor_id="alice"),
    ))
    assert result.success and result.data == {"when": "next week"}
