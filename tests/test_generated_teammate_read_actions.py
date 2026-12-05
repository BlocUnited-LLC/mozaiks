"""A reviewed app-owned action grants read access to one original record."""

from __future__ import annotations

import ast
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml
from motor.motor_asyncio import AsyncIOMotorClient

from mozaiksai.core.profile import identity
from mozaiksai.core.runtime import ModuleRecordNotFoundError
from mozaiksai.core.runtime.app.module_loader import ModuleDefinition
from mozaiksai.core.runtime.persistence.adapter import PersistencePrincipal
from mozaiksai.core.runtime.persistence.mongo import MongoPersistenceContext
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    materialize_module_actions,
    materialize_module_write_implementations,
    module_write_implementation_ownership,
)
from tests.test_appgenerator_module_write_actions import (
    BACKEND,
    MANIFEST,
    MODULE,
    _contract,
    _files,
    _import_backend,
    _plan,
)

GRANT, REVOKE = "grant_task_read", "revoke_task_read"
EVENT = "domain.tasks.access_changed"


def compiled_files(operations=(GRANT, REVOKE), *, opted_in=True, candidate=True):
    contract = _contract()
    if opted_in:
        contract["surfaces"][0]["collections"][0]["read_grant"] = "verified_teammate"
    surface = {"surface_id": MODULE, "surface_kind": "module", "owner": "app", "primary_entities": ["Task"],
               "owned_mutations": list(operations), "events_emitted": [EVENT] if candidate else []}
    args = {"data_contract": contract, "app_build_plan": _plan(), "design_surface_map": {"surfaces": [surface]}}
    files = _files(contract)
    if candidate:
        manifest = yaml.safe_load(files[MANIFEST])
        manifest["actions"].append({"id": GRANT, "handler_method": GRANT, "permissions": [], "emits": [EVENT],
                                    "api_surface": None, "input_schema": {"type": "object"}, "output_schema": {"type": "object"}})
        files[MANIFEST] = yaml.safe_dump(manifest)
        files[f"modules/{MODULE}/contracts/events.yaml"] = yaml.safe_dump({"schema_version": "mozaiks.events.v1", "events": [{
            "type": EVENT, "producer": MODULE, "version": 1, "description": "A task was shared.",
            "payload_schema": {"type": "object", "properties": {"recipient": {"type": "string"}}, "required": ["recipient"]},
        }]})
        files[f"{BACKEND}/service.py"] += f"\nasync def {GRANT}(ctx, task_id, reader_user_id):\n    return {{'pretend': True}}\n"
        files[f"{BACKEND}/repo.py"] += f"\nasync def {GRANT}(ctx, task_id, reader_user_id):\n    return await update_task(ctx, task_id, {{'duplicate_reader': reader_user_id}})\n"
    files.update(materialize_module_actions(files, **args))
    files.update(materialize_module_write_implementations(files, **args))
    return args, files


def test_reviewed_grant_and_revoke_have_closed_contracts_and_native_implementations():
    args, files = compiled_files()
    manifest = yaml.safe_load(files[MANIFEST])
    actions = {a.id: a for a in ModuleDefinition.model_validate(manifest).actions}
    for name, fields, receipt in [(GRANT, ["task_id", "reader_user_id"], "granted"), (REVOKE, ["task_id"], "revoked")]:
        action = actions[name]
        assert action.input_schema == {"type": "object", "properties": {key: {"type": "string"} for key in fields},
                                       "required": fields, "additionalProperties": False}
        assert action.output_schema == {"type": "object", "properties": {receipt: {"type": "boolean"}},
                                        "required": [receipt], "additionalProperties": False}
        assert action.api_surface is None and action.ask_context_safe is False
    assert set((GRANT, REVOKE)) <= set(module_write_implementation_ownership(MODULE, manifest, **args)["code_owned"])
    assert "pretend" not in files[f"{BACKEND}/service.py"] and "duplicate_reader" not in files[f"{BACKEND}/repo.py"]
    assert materialize_module_actions(files, **args) == {}
    assert materialize_module_write_implementations(files, **args) == {}


def test_grant_requires_the_specific_reviewed_action_and_opted_in_collection():
    _, files = compiled_files([GRANT], candidate=False)
    assert REVOKE not in {a.id for a in ModuleDefinition.model_validate(yaml.safe_load(files[MANIFEST])).actions}
    assert f"async def {REVOKE}" not in files[f"{BACKEND}/service.py"]
    with pytest.raises(ValueError, match="missing approved mutation"):
        compiled_files([REVOKE])
    _, files = compiled_files([], opted_in=False, candidate=False)
    assert "set_read_grantee" not in files[f"{BACKEND}/repo.py"]


@pytest.mark.parametrize("layer", ["handler", "service", "repo"])
def test_compiler_rejects_two_definitions_of_the_same_owned_method(layer):
    args, files = compiled_files()
    path = f"{BACKEND}/{layer}.py"
    source = files[path]
    original = next(
        node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.AsyncFunctionDef) and node.name == GRANT
    )
    assert original.end_lineno is not None
    lines = source.splitlines(keepends=True)
    duplicate = lines[original.lineno - 1:original.end_lineno]
    lines[original.end_lineno:original.end_lineno] = ["\n", *duplicate]
    files[path] = "".join(lines)
    with pytest.raises(ValueError, match=f"duplicate definition of compiler-owned method '{GRANT}'"):
        materialize_module_write_implementations(files, **args)


def test_compiler_rejects_duplicate_handler_class():
    args, files = compiled_files()
    path = f"{BACKEND}/handler.py"
    files[path] += "\nclass TaskManagementHandler:\n    pass\n"
    with pytest.raises(ValueError, match="duplicate definition of handler class 'TaskManagementHandler'"):
        materialize_module_write_implementations(files, **args)


def test_grant_preserves_reviewed_action_permissions_and_subscription_gate():
    from mozaiksai.core.workflow.generator_support.module_action_inventory import (
        authored_module_actions,
    )
    from mozaiksai.core.workflow.generator_support.module_entitlement_gates import (
        approved_subscription_gates,
        compile_module_entitlement_gates,
    )
    from tests.appgenerator_subscription_fixture import subscription_contract

    args, files = compiled_files()
    manifest = yaml.safe_load(files[MANIFEST])
    grant = next(action for action in manifest["actions"] if action["id"] == GRANT)
    grant.update(permissions=["tasks.share"], api_surface="admin_internal")
    manifest["permissions"] = [{"id": "tasks.share", "description": "Share own tasks."}]
    files[MANIFEST] = yaml.safe_dump(manifest)
    files.update(materialize_module_actions(files, **args, declared_auth_scopes=frozenset({"tasks.share"})))
    approved = {MODULE: authored_module_actions(args["design_surface_map"]["surfaces"][0], args["data_contract"])}
    ungated = {MODULE: ["get_tasks", "list_tasks"]}
    gates = approved_subscription_gates(subscription_contract(MODULE, GRANT), approved_actions=approved,
                                       ungated_actions=ungated, approved_workflows=[])
    gated = compile_module_entitlement_gates(files, gates_by_module=gates, approved_actions=approved, ungated_actions=ungated)
    actions = {a.id: a for a in ModuleDefinition.model_validate(yaml.safe_load(gated[MANIFEST])).actions}
    assert actions[GRANT].permissions == ["tasks.share"] and actions[GRANT].api_surface == "admin_internal"
    assert actions[GRANT].entitlement_gate == f"feature.module.{MODULE}.{GRANT}"
    assert actions[REVOKE].entitlement_gate is None
    grant.update(api_surface="public")
    files[MANIFEST] = yaml.safe_dump(manifest)
    with pytest.raises(ValueError, match="requires an authenticated owner"):
        materialize_module_actions(files, **args, declared_auth_scopes=frozenset({"tasks.share"}))


def test_grant_keeps_its_reviewed_event_and_rejects_a_conflicting_shared_event():
    args, files = compiled_files()
    events = yaml.safe_load(files[f"modules/{MODULE}/contracts/events.yaml"])
    entry = next(e for e in events["events"] if e["type"] == EVENT)
    assert entry["payload_schema"] == {"type": "object", "properties": {"task_id": {"type": "string"}},
                                       "required": ["task_id"], "additionalProperties": False}
    manifest = yaml.safe_load(files[MANIFEST])
    next(a for a in manifest["actions"] if a["id"] == "update_task")["emits"].append(EVENT)
    files[MANIFEST] = yaml.safe_dump(manifest)
    with pytest.raises(ValueError, match="conflicting producers"):
        materialize_module_actions(files, **args)


@pytest.mark.asyncio
async def test_no_success_event_or_receipt_when_native_grant_does_not_match(tmp_path, monkeypatch):
    _, files = compiled_files()
    handler = _import_backend(tmp_path, monkeypatch, files, "compiled_grant_failure")[0].TaskManagementHandler()
    native = AsyncMock(return_value=False)
    ctx = SimpleNamespace(persistence=SimpleNamespace(collection=lambda *_: SimpleNamespace(set_read_grantee=native)), emit=AsyncMock())
    with pytest.raises(ModuleRecordNotFoundError):
        await handler.grant_task_read(ctx, task_id="unknown", reader_user_id="reader")
    native.assert_awaited_once_with("unknown", "reader")
    ctx.emit.assert_not_awaited()


@pytest.mark.skipif(os.getenv("MOZAIKS_RUN_REAL_MONGO_TESTS") != "1", reason="requires local Mongo")
@pytest.mark.asyncio
async def test_compiled_handlers_share_one_live_task_read_only(tmp_path, monkeypatch):
    args, files = compiled_files()
    handler = _import_backend(tmp_path, monkeypatch, files, "compiled_grant_mongo")[0].TaskManagementHandler()
    app = f"test_generated_grant_{uuid4().hex}"
    client = AsyncIOMotorClient(os.environ["MONGO_URI"], serverSelectionTimeoutMS=3000)
    monkeypatch.setattr(identity, "SYSTEM_DATABASE", app)

    def context(user):
        principal = PersistencePrincipal(user, tenant_id="team", workspace_id="space")
        return SimpleNamespace(persistence=MongoPersistenceContext(
            app_id=app, client=client, database_name=app, principal=principal, data_contract=args["data_contract"],
        ), emit=AsyncMock())

    owner, reader, other = (context(user) for user in ("owner", "reader", "other"))
    try:
        await identity.account_profile_collection(client).insert_one({
            "_id": identity.account_profile_id(app, "reader"), "app_id": app, "user_id": "reader",
            "verified_workspace": {"tenant_id": "team", "workspace_id": "space"},
        })
        shared = (await handler.create_task(owner, title="Share this"))["item"]["task_id"]
        await handler.create_task(owner, title="Keep private")
        assert await handler.grant_task_read(owner, task_id=shared, reader_user_id="reader") == {"granted": True}
        owner.emit.assert_awaited_with(EVENT, {"task_id": shared})
        assert [r["task_id"] for r in (await handler.list_tasks(reader))["items"]] == [shared]
        assert (await handler.list_tasks(other))["items"] == []
        with pytest.raises(ModuleRecordNotFoundError):
            await handler.update_task(reader, task_id=shared, title="Not the owner")
        with pytest.raises(ModuleRecordNotFoundError):
            await handler.revoke_task_read(reader, task_id=shared)
        await handler.update_task(owner, task_id=shared, title="Owner edited")
        assert (await handler.get_tasks(reader, id=shared))["item"]["title"] == "Owner edited"
        assert await handler.revoke_task_read(owner, task_id=shared) == {"revoked": True}
        assert (await handler.list_tasks(reader))["items"] == []
    finally:
        await client.drop_database(app)
        client.close()
