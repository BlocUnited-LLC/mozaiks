"""Custom mutations must run against saved records in the same smoke as canonical CRUD."""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools import app_runtime_smoke as smoke
from factory_app.workflows.AppGenerator.tools.app_validation import _write_files_to_dir
from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import SCHEMA_VERSION
from tests.test_app_runtime_smoke import MODULE_YAML, SERVICE, _by_check, _good, _smoke
from tests.test_app_runtime_smoke import mongo as _mongo

mongo = _mongo
MODULE = "task_management"
VERSION = "expected_updated_at"


def _bundle(*, broken=False):
    files = _good()
    module = yaml.safe_load(files[MODULE_YAML])
    create = module["actions"][0]
    for name, change in (("sign_off", "{'status': 'completed'}"), ("rename", "{'title': values['title']}")):
        props = {k: {"type": "string"} for k in ("task_id", VERSION)}
        if name == "rename":
            props["title"] = {"type": "string"}  # optional on the wire, required for an observable edit
        module["actions"].append({
            "id": name, "handler_method": name, "description": name, "permissions": [], "emits": [],
            "input_schema": {"type": "object", "properties": props,
                             "additionalProperties": False, "required": ["task_id", VERSION]},
            "output_schema": create["output_schema"],
        })
        files[SERVICE.replace("service.py", "handler.py")] += f"""
    async def {name}(self, ctx, **values):
        return await service.{name}(ctx, values)
"""
        operation = f"repo.update_task(ctx, values['task_id'], {change})"
        if broken:
            operation = ("repo.load_task(ctx, values['task_id'])" if name == "rename"
                         else "repo.load_task(ctx, values['expected_updated_at'])")
        files[SERVICE] += f"""
async def {name}(ctx, values):
    record = await {operation}
    return {{'item': schemas.serialize_task(record)}}
"""
    files[MODULE_YAML] = yaml.safe_dump(module)
    return files


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [True, False])
async def test_live_smoke_requires_both_custom_actions_to_change_storage(mongo, broken):
    result = await _smoke(_bundle(broken=broken), mongo.uri)
    checks = _by_check(result)
    decision, edit = (checks[f"mutation.{MODULE}.{name}"] for name in ("sign_off", "rename"))
    if broken:
        assert not result["passed"]
        assert decision["status"] == "failed" and "500" in decision["message"]
        assert edit["status"] == "failed" and "without a stored change" in edit["message"]
    else:
        assert result["passed"], result["failed_tests"]
        assert decision["status"] == edit["status"] == "passed"


@pytest.mark.asyncio
async def test_role_and_plan_gated_mutation_uses_declared_setup_and_proves_both_denials(mongo):
    files = _bundle()
    auth = yaml.safe_load(files["config/auth.yaml"])
    auth["schema_version"] = "mozaiks.auth.v2"
    auth["authorization"] = {"roles": [{"id": "reviewer", "permissions": ["tasks.review"]}]}
    files["config/auth.yaml"] = yaml.safe_dump(auth)
    module = yaml.safe_load(files[MODULE_YAML])
    module["permissions"] = [{"id": "tasks.review", "description": "Review tasks"}]
    actions = {action["id"]: action for action in module["actions"]}
    actions["sign_off"].update(permissions=["tasks.review"], entitlement_gate=actions["update_task"]["entitlement_gate"])
    files[MODULE_YAML] = yaml.safe_dump(module)
    files[f"modules/{MODULE}/contracts/fixtures.yaml"] = yaml.safe_dump({
        "schema_version": SCHEMA_VERSION, "fixtures": [{
            "action": "sign_off", "roles": ["reviewer"],
            "setup": [{"id": "new", "module": MODULE, "action": "create_task", "roles": [], "params": [
                {"field": "title", "source": "literal", "value_json": '"Review this"'},
                {"field": "status", "source": "literal", "value_json": '"pending"'},
            ]}],
            "params": [{"field": key, "source": "response", "step_id": "new", "response_path": ["item", field]}
                       for key, field in (("task_id", "task_id"), (VERSION, "updated_at"))],
        }],
    })
    result = await _smoke(files, mongo.uri)
    assert result["passed"], result["failed_tests"]
    checks = _by_check(result)
    for scope, check in (("role", "non_holder_denied"), ("role", "holder_allowed"),
                         ("entitlement", "default_plan_denied"), ("entitlement", "entitled_allowed")):
        assert checks[f"{scope}.{MODULE}.sign_off.{check}"]["status"] == "passed"
    assert checks[f"mutation.{MODULE}.sign_off"]["status"] == "passed"


@pytest.mark.asyncio
async def test_custom_action_without_canonical_create_requires_explicit_setup(tmp_path):
    files = _bundle()
    module = yaml.safe_load(files[MODULE_YAML])
    module["actions"] = module["actions"][-2:]
    module["capabilities"] = []
    files[MODULE_YAML] = yaml.safe_dump(module)
    _write_files_to_dir(tmp_path, files)
    run = smoke._SmokeRun(tmp_path, None, "unused", lambda *_args, **_kwargs: None)
    smoke._probe_contracts(run)
    assert not smoke._contract_entities(run)
    await smoke._exercise_actions(run)
    assert len(run.outcomes) == 2
    assert all(row.passed is False and row.path == f"modules/{MODULE}/contracts/fixtures.yaml" for row in run.outcomes)


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", [
    "stale", "clock_only", "server_error", "wrong_row", "missing", "lost", "declared_delete", "old_values",
    "ignored_edit", "ignored_required_edit", "fixture_ignored_edit", "fixture_normalized", "normalized", None,
])
async def test_observer_uses_each_saved_row_once_with_a_real_edit(tmp_path, monkeypatch, defect):
    files = _bundle()
    module = yaml.safe_load(files[MODULE_YAML])
    ignores_title = defect in {"ignored_edit", "ignored_required_edit", "fixture_ignored_edit"}
    if defect in {"fixture_ignored_edit", "fixture_normalized"}:
        files[f"modules/{MODULE}/contracts/fixtures.yaml"] = yaml.safe_dump({
            "schema_version": SCHEMA_VERSION, "fixtures": [{
                "action": "rename", "roles": [],
                "setup": [{"id": "new", "module": MODULE, "action": "create_task", "roles": [], "params": [
                    {"field": "title", "source": "literal", "value_json": '"First draft"'},
                    {"field": "status", "source": "literal", "value_json": '"pending"'},
                ]}],
                "params": [
                    {"field": "task_id", "source": "response", "step_id": "new", "response_path": ["item", "task_id"]},
                    {"field": VERSION, "source": "response", "step_id": "new", "response_path": ["item", "updated_at"]},
                    {"field": "title", "source": "literal", "value_json": '"Second draft"'},
                ],
            }],
        })
    if defect == "ignored_required_edit":
        module["actions"][-1]["input_schema"]["required"].append("title")
    if defect in {"lost", "declared_delete"}:
        flag = "deleted" if defect == "declared_delete" else "ok"
        for action in module["actions"][-2:]:
            action["output_schema"] = {"type": "object", "properties": {flag: {"type": "boolean"}}, "required": [flag]}
    module["actions"].append({**module["actions"][-1], "id": "worker_only", "api_surface": "internal"})
    files[MODULE_YAML] = yaml.safe_dump(module)
    _write_files_to_dir(tmp_path, files)
    run = smoke._SmokeRun(tmp_path, None, "unused", lambda *_args, **_kwargs: None)
    smoke._probe_contracts(run)
    monkeypatch.setattr(smoke, "_crud", AsyncMock())
    monkeypatch.setattr(smoke, "_entitlements", AsyncMock())
    now = datetime(2026, 1, 1, tzinfo=UTC)
    rows = {}
    titles = set()
    calls = []

    async def stored(_run, entity, key):
        return dict(rows[key]) if key in rows else None

    async def request(method, module, action, principal, params):
        if action == "create_task":
            key = str(len(titles))
            titles.add(params["title"])
            rows[key] = {**params, "task_id": key, "updated_at": now.replace(tzinfo=None)}
            stamp = now - timedelta(seconds=1) if defect == "stale" else now
            return 201, {"item": {**rows[key], "updated_at": stamp.isoformat()}}, "201"
        key = params["task_id"]
        calls.append((action, key))
        assert params[VERSION] == now.isoformat()
        if action == "rename":
            assert params["title"] != rows[key]["title"]
            if defect in {"fixture_ignored_edit", "fixture_normalized"}:
                assert params["title"] == "Second draft"
        else:
            assert action == "sign_off" and set(params) == {"task_id", VERSION}
        if defect == "server_error":
            return 500, {}, "500 Action failed"
        previous = dict(rows[key])
        if ignores_title and action == "rename":
            rows[key]["status"] = "completed"
        elif defect in {"normalized", "fixture_normalized"} and action == "rename":
            rows[key]["title"] = params["title"].upper()
        elif defect != "clock_only":
            rows[key].update({"title": params["title"]} if action == "rename" else {"status": "completed"})
        rows[key]["updated_at"] += timedelta(milliseconds=1)
        output = previous if defect == "old_values" else dict(rows[key])
        output["updated_at"] = rows[key]["updated_at"].replace(tzinfo=UTC).isoformat()
        if defect == "wrong_row":
            output["task_id"] = "different"
        if defect in {"missing", "lost", "declared_delete"}:
            del rows[key]
            if defect != "missing":
                return 200, {flag: True}, "200"
        return 200, {"item": output}, "200"

    monkeypatch.setattr(smoke, "_stored", stored)
    monkeypatch.setattr(run, "_request", request)
    await smoke._exercise_actions(run)
    assert len(titles) == 2
    assert len(rows) == (0 if defect in {"missing", "lost", "declared_delete"} else 2)
    assert [name for name, _ in calls] == ([] if defect == "stale" else ["rename", "sign_off"])
    assert len(set(key for _, key in calls)) == len(calls)
    checks = [row for row in run.outcomes if row.check.startswith("mutation.")]
    assert len(checks) == 2
    if ignores_title:
        assert [row.passed for row in checks] == [False, True]
        assert "edit to title" in checks[0].message
    else:
        assert all(row.passed == (defect in {None, "declared_delete", "normalized", "fixture_normalized"}) for row in checks)


def test_old_observer_cannot_verify_generated_mutations_with_crud_alone():
    from tests.test_app_acceptance_isolation import _observed_pass

    files = _bundle()
    image = "sha256:" + "f" * 64
    result = _observed_pass(files, image)
    issue = smoke.generated_smoke_evidence_issue(result, files, image)
    assert issue and "sign_off" in issue and "rename" in issue
    windows = {path.replace("/", "\\"): source for path, source in files.items()}
    assert smoke.generated_smoke_evidence_issue(result, windows, image) == issue
    for action in ("sign_off", "rename"):
        result["results"].append({"check": f"mutation.{MODULE}.{action}", "status": "passed"})
        result["checks"][0]["details"]["check_count"] += 1
    assert smoke.generated_smoke_evidence_issue(result, files, image) is None
    result["results"][-1]["check"] = ["rename"]
    assert smoke.generated_smoke_evidence_issue(result, files, image)
    result["results"][-1] = {"check": f"mutation.{MODULE}.rename", "status": "not_run"}
    result["checks"][0]["details"].update(check_count=2, not_run_check_count=1)
    pending = smoke.apply_generated_acceptance_scope(result, files, image)
    assert pending["status"] == "pending" and "rename" in pending["skipped_reason"]
