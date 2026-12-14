"""Runtime module failures retain their source and repair owner through real validation."""

from __future__ import annotations

import os
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools import app_runtime_smoke as smoke
from factory_app.workflows.AppGenerator.tools.app_plan_review import review_app_build_plan
from factory_app.workflows.AppGenerator.tools.app_runtime_load_probe import probe_app_root
from factory_app.workflows.AppGenerator.tools.app_validation import (
    _write_files_to_dir,
    validate_module_implementation_contract,
)
from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair
from factory_app.workflows.AppGenerator.tools.task_integrity import (
    RepairOwnershipError,
    planned_artifact_diagnostics,
    validate_repair_candidate,
)
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.task_batches import task_evidence_digest, task_inventory_digest
from tests.test_app_plan_managed_facade_repair import _plan_and_context
from tests.test_continuous_deterministic_materialization import _load_models
from tests.test_offline_generated_build_acceptance import _generated_build_files

MODULE_PATH = "modules/orders/module.yaml"
EVENT_PATH = "modules/orders/contracts/events.yaml"
EVENT_TYPE = "domain.orders.order_created"


def _event_files():
    files = _generated_build_files()
    module = yaml.safe_load(files[MODULE_PATH])
    module["actions"][1]["emits"] = [EVENT_TYPE]
    files[MODULE_PATH] = yaml.safe_dump(module, sort_keys=False)
    return files


async def _trusted_fixture_load(files):
    with TemporaryDirectory(prefix="mozaiks-event-contract-test-") as temporary:
        app_root = Path(temporary) / "app"
        _write_files_to_dir(app_root, files)
        return await probe_app_root(app_root)


def _context(files, *, companion_owner=None):
    tasks = [
        {"task_id": "orders.contract", "task_type": "module_contract",
         "capability_pack_id": "orders", "initial_agent": "ConfigMiddlewareAgent",
         "owned_paths": [MODULE_PATH], "depends_on": []},
        {"task_id": "orders.service", "task_type": "business_services",
         "capability_pack_id": "orders", "initial_agent": "ServiceAgent",
         "owned_paths": ["modules/orders/backend/handler.py"], "depends_on": ["orders.contract"]},
    ]
    if companion_owner:
        tasks.append(companion_owner)
    plan = {"build_tasks": deepcopy(tasks)}
    results = {
        task["task_id"]: {"code_files": [
            {"filename": path, "content": files[path]}
            for path in task["owned_paths"] if path in files
        ]} for task in tasks
    }
    results["_meta"] = {
        "evidence_version": 1, "task_inventory_digest": task_inventory_digest(tasks),
        "input_digests": {"app_build_plan": task_evidence_digest(plan)},
        "accepted_output_digests": {
            task["task_id"]: task_evidence_digest(results[task["task_id"]]) for task in tasks
        },
    }
    return ContextVariablesBridge({
        "app_build_plan": plan, "app_task_batch_items": deepcopy(tasks),
        "app_task_batch_results": results, "generated_files": deepcopy(files),
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [
    "contracts/reactions.yaml", "contracts/notifications.yaml", "runtime_extensions.yaml",
])
@pytest.mark.parametrize("explicit", [False, True])
async def test_malformed_manifest_routes_to_approved_owner_only(relative, explicit):
    path = f"modules/orders/{relative}"
    files = _generated_build_files()
    files[path] = "malformed: [\n"
    owner = {
        "task_id": "orders.companion", "task_type": "module_contract",
        "capability_pack_id": "orders", "initial_agent": "ConfigMiddlewareAgent",
        "owned_paths": [path], "depends_on": [],
    }
    context = _context(files, companion_owner=owner if explicit else None)
    before = deepcopy(detach(context.get("app_task_batch_results")))
    runtime = await _trusted_fixture_load(files)
    diagnostic, = runtime["failed_tests"]
    assert diagnostic["path"] == path
    repair = prepare_bundle_repair({"passed": False, "diagnostics": [diagnostic]}, context)
    assert repair["active"]["task_id"] == ("orders.companion" if explicit else "orders.contract")
    assert path in repair["active"]["allowed_paths"]
    with pytest.raises(RepairOwnershipError, match="outside owned_paths"):
        validate_repair_candidate(context, {"modules/orders/backend/handler.py": "foreign change"})
    assert detach(context.get("app_task_batch_results")) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "test", "path", "task_id"), [
    ("create order", "module_action_handler_method_invalid", MODULE_PATH, "orders.contract"),
    ("class", "module_action_handler_method_invalid", MODULE_PATH, "orders.contract"),
    ("__debug__", "module_action_handler_method_invalid", MODULE_PATH, "orders.contract"),
    ("submit_order", "module_action_handler_method_missing", "modules/orders/backend/handler.py", "orders.service"),
])
async def test_method_repair_agrees_across_implementation_and_load(method, test, path, task_id):
    files = _generated_build_files()
    files[MODULE_PATH] = files[MODULE_PATH].replace("handler_method: create_order", f"handler_method: {method}")
    implementation = validate_module_implementation_contract(files)
    diagnostic, = [item for item in implementation["failed_tests"] if item["test"] == test]
    if path == MODULE_PATH:
        assert "async def" not in diagnostic["fix_suggestion"]
    runtime = await _trusted_fixture_load(files)
    failure, = runtime["failed_tests"]
    assert diagnostic["path"] == failure["path"] == path
    repair = prepare_bundle_repair({"passed": False, "diagnostics": [diagnostic, failure]}, _context(files))
    assert repair["active"]["task_id"] == task_id


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_absent_or_unparseable_handler_does_not_blame_manifest(missing):
    files = _generated_build_files()
    path = "modules/orders/backend/handler.py"
    if missing:
        del files[path]
    else:
        files[path] = "class OrdersModule(\n"
    implementation = validate_module_implementation_contract(files)
    diagnostic, = implementation["failed_tests"]
    assert diagnostic["test"] == ("module_handler_file_exists" if missing else "backend_python_syntax")
    failure, = (await _trusted_fixture_load(files))["failed_tests"]
    assert diagnostic["path"] == failure["path"] == path


@pytest.mark.parametrize(("original", "replacement"), [
    ("id: orders", "id: other"),
    ("backend.handler:OrdersModule", "backend.*:OrdersModule"),
])
def test_manifest_cannot_redirect_missing_file_repair(original, replacement):
    files = _generated_build_files()
    files[MODULE_PATH] = files[MODULE_PATH].replace(original, replacement)
    failure, = validate_module_implementation_contract(files)["failed_tests"]
    assert failure["path"] == MODULE_PATH


@pytest.mark.asyncio
async def test_handler_lookup_cannot_claim_a_companion_error():
    files = _generated_build_files()
    path = "modules/orders/backend/handler.py"
    files[path] = (
        "from mozaiksai.core.runtime.app.module_loader import ModuleLoadError\n"
        "def __getattr__(name):\n"
        "    raise ModuleLoadError('bad events', source_path='contracts/events.yaml')\n"
    )
    diagnostic, = (await _trusted_fixture_load(files))["failed_tests"]
    assert diagnostic["path"] == path


@pytest.mark.asyncio
async def test_unattributed_module_error_does_not_authorize_a_repair():
    files = _generated_build_files()
    files["modules/orders/contracts/subscriptions.yaml"] = "retired: true\n"
    diagnostic, = (await _trusted_fixture_load(files))["failed_tests"]
    assert diagnostic["path"] is None
    repair = prepare_bundle_repair({"passed": False, "diagnostics": [diagnostic]}, _context(files))
    assert repair["status"] == "blocked"
    assert repair["diagnostics"][0]["block_reason"] == "missing_or_ambiguous_owner"


@pytest.mark.asyncio
async def test_smoke_boot_and_load_probe_report_same_source_before_database_setup(tmp_path):
    files = _generated_build_files()
    path = "modules/orders/contracts/notifications.yaml"
    files[path] = "malformed: [\n"
    diagnostic, = (await _trusted_fixture_load(files))["failed_tests"]
    root = tmp_path / "app"
    _write_files_to_dir(root, files)

    class BootRecorded(Exception):
        pass

    def emit(kind, **payload):
        if kind == "outcome" and payload["check"] == "boot.app_load":
            raise BootRecorded

    run = smoke._SmokeRun(root, None, "unused", emit)
    with pytest.raises(BootRecorded):
        await smoke._boot(run, set(os.environ))
    assert run.outcomes[-1].passed is False
    assert run.outcomes[-1].path == diagnostic["path"] == path


@pytest.mark.asyncio
async def test_real_runtime_event_failure_routes_to_contract_owner_without_mutating_evidence():
    files = _event_files()
    context = _context(files)
    before = {key: detach(context.get(key)) for key in (
        "app_build_plan", "app_task_batch_items", "app_task_batch_results", "generated_files",
    )}

    runtime = await _trusted_fixture_load(files)
    assert runtime["passed"] is False
    assert len(runtime["failed_tests"]) == 1
    diagnostic = runtime["failed_tests"][0]
    assert diagnostic["path"] == EVENT_PATH
    assert diagnostic["error"] == (
        f"module.yaml action 'create_order' emits undeclared event '{EVENT_TYPE}'"
    )
    repair = prepare_bundle_repair({"passed": False, "diagnostics": [diagnostic]}, context)

    assert repair["status"] == "needs_revision"
    assert repair["target_agent"] == "ConfigMiddlewareAgent"
    assert repair["active"]["task_id"] == "orders.contract"
    assert repair["active"]["allowed_paths"] == [MODULE_PATH, EVENT_PATH]
    assert EVENT_TYPE in repair["repair_request"]
    assert validate_repair_candidate(context, {EVENT_PATH: "approved event declaration"}) == {
        EVENT_PATH: "approved event declaration",
    }
    for key, value in before.items():
        assert detach(context.get(key)) == value


@pytest.mark.asyncio
async def test_declaring_event_resolves_loader_failure_without_weakening_loader():
    files = _event_files()
    failed = await _trusted_fixture_load(files)
    assert failed["passed"] is False
    files[EVENT_PATH] = yaml.safe_dump({"schema_version": "mozaiks.events.v1", "events": [{
        "type": EVENT_TYPE, "version": 1, "producer": "orders",
        "payload_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
    }]})
    repaired = await _trusted_fixture_load(files)
    assert repaired["passed"] is True, repaired


@pytest.mark.parametrize("foreign_path", [
    "modules/other/contracts/events.yaml", "modules/orders/backend/handler.py",
])
def test_contract_repair_cannot_change_foreign_files(foreign_path):
    context = _context(_event_files())
    prepare_bundle_repair({"passed": False, "diagnostics": [{
        "path": EVENT_PATH, "error": "undeclared event",
    }]}, context)
    with pytest.raises(RepairOwnershipError, match="outside owned_paths"):
        validate_repair_candidate(context, {foreign_path: "foreign change"})


def test_existing_explicit_companion_owner_is_never_overridden():
    owner = {"task_id": "orders.events", "task_type": "module_contract",
             "capability_pack_id": "orders", "initial_agent": "ConfigMiddlewareAgent",
             "owned_paths": [EVENT_PATH], "depends_on": []}
    context = _context(_event_files(), companion_owner=owner)
    repair = prepare_bundle_repair({"passed": False, "diagnostics": [{
        "path": EVENT_PATH, "error": "undeclared event",
    }]}, context)
    assert repair["active"]["task_id"] == "orders.events"
    assert repair["active"]["allowed_paths"] == [EVENT_PATH]


def test_plan_reserves_optional_events_path_without_requiring_zero_event_placeholder():
    _load_models()
    plan, context = _plan_and_context(monetized=False, collapsed=False)
    result = review_app_build_plan(AppBuildPlan=plan, context_variables=context)
    assert result["outcome"] == "ready", result
    cached = detach(context.get("app_build_plan"))
    tasks = cached["build_tasks"]
    contract = next(task for task in tasks if task["task_type"] == "module_contract")
    path = "modules/task_management/contracts/events.yaml"
    assert path in contract["owned_paths"]
    assert [task["task_id"] for task in tasks if path in task["owned_paths"]] == [contract["task_id"]]
    context.set("app_task_batch_results", {
        task["task_id"]: {"code_files": [{"filename": owned, "content": "accepted"}
                                        for owned in task["owned_paths"] if owned != path]}
        for task in tasks
    })
    files = {owned: "accepted" for task in tasks for owned in task["owned_paths"] if owned != path}
    assert not [item for item in planned_artifact_diagnostics(context, files) if item["path"] == path]


def test_unaccepted_contract_stays_blocked_even_for_its_optional_events():
    context = _context(_event_files())
    results = detach(context.get("app_task_batch_results"))
    del results["orders.contract"]
    context.set("app_task_batch_results", results)
    repair = prepare_bundle_repair({"passed": False, "diagnostics": [{
        "path": EVENT_PATH, "error": "undeclared event",
    }]}, context)
    assert repair["status"] == "blocked"
    assert repair["diagnostics"][0]["block_reason"] == "missing_accepted_task_evidence"
