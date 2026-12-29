"""Standard probes for the first generated module must preserve caller intent and authority."""

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.app_build_plan import batch_item_for_plan_task
from factory_app.workflows.AppGenerator.tools.task_integrity import initial_fixture_owner
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
    SCHEMA_VERSION,
    complete_generated_fixtures,
    load_module_smoke_fixtures,
    parse_module_smoke_fixtures,
    resolve_fixture_params,
)
from mozaiksai.core.workflow.generator_support.module_write_actions import close_module_actions
from mozaiksai.core.workflow.task_batches import task_evidence_digest, task_inventory_digest
from tests.test_app_runtime_smoke import MODULE_YAML, _by_check, _good, _smoke
from tests.test_app_runtime_smoke import mongo as _mongo
from tests.test_business_services_handler_split import MODULE, _service_context
from tests.test_generated_role_grants import _arguments, _closed
from tests.test_module_smoke_fixtures import _literal, _response, _schema

PATH = f"modules/{MODULE}/contracts/fixtures.yaml"
mongo = _mongo


def _candidate():
    candidate = _closed()
    action = next(a for a in candidate["module_contract"]["module_yaml"]["actions"] if a["id"] == "list_tasks")
    action.update(api_surface="public_readonly", input_schema=_schema(page="integer", page_size="integer", search="string"))
    return candidate, action


def _document(*params):
    return {"schema_version": SCHEMA_VERSION, "fixtures": [
        {"action": "list_tasks", "roles": [], "setup": [], "params": list(params)},
    ]}


@pytest.mark.parametrize("size", [None, 13])
def test_complete_first_page_and_load_actual_fixture_without_changing_action(size):
    candidate, action = _candidate()
    if size:
        candidate["module_contract"]["fixtures_yaml"] = _document(_literal("page_size", size))
    before = deepcopy(candidate)
    closed = close_module_actions(candidate, fixture_owner=MODULE, **_arguments())
    assert candidate == before
    assert action in closed["module_contract"]["module_yaml"]["actions"]
    files = extract_code_file_map_from_payload(closed)
    fixture = load_module_smoke_fixtures(files)[MODULE, "list_tasks"]
    assert not fixture.roles and not fixture.setup
    assert resolve_fixture_params(
        fixture.params, responses={}, actor_subject="test", record=None, now=datetime(2026, 1, 1, tzinfo=UTC),
    ) == {"page": 1, "page_size": size or 20, "search": ""}
    again = close_module_actions(closed, fixture_owner=MODULE, **_arguments())
    assert extract_code_file_map_from_payload(again)[PATH] == files[PATH]


@pytest.mark.asyncio
async def test_compiled_first_page_probes_the_actual_owner_and_another_reader(mongo):
    files = _good()
    manifest = yaml.safe_load(files[MODULE_YAML])
    action = next(a for a in manifest["actions"] if a["id"] == "list_tasks")
    action["input_schema"]["required"] = ["page", "page_size", "search"]
    files[MODULE_YAML] = yaml.safe_dump(manifest)
    bundle = {"module_id": MODULE, "module_yaml": manifest}
    contract = json.loads(files["data/contract.json"])
    surface = next(item for item in contract["surfaces"] if item["surface_id"] == MODULE)
    complete_generated_fixtures(bundle, surface["collections"], {})
    files[PATH] = extract_code_file_map_from_payload({"module_contract": bundle})[PATH]

    result = await _smoke(files, mongo.uri)
    assert result["passed"], result["failed_tests"]
    checks = _by_check(result)
    for check in ("a_list", "b_list_isolated", "b_update_denied", "b_delete_denied"):
        assert checks[f"crud.{MODULE}.tasks.{check}"]["status"] == "passed"


@pytest.mark.parametrize("owner,existing", [(None, False), ("elsewhere", False), (MODULE, True)])
def test_unassigned_and_retained_artifacts_keep_strict_admission(owner, existing):
    candidate, _ = _candidate()
    with pytest.raises(ValueError, match="list_tasks.*observer default"):
        close_module_actions(
            candidate, fixture_owner=owner, companion_files={PATH: "retained"} if existing else {}, **_arguments(),
        )


@pytest.mark.parametrize("reason", [
    "optional", "role", "gate", "subscription", "internal", "no_create", "filter", "nonstandard", "rows",
    "invalid_type", "preserve_search", "preserve_page", "float_page", "preserve_size", "setup", "actor", "complete",
])
def test_never_guess_or_overwrite_domain_inputs(reason):
    candidate, action = _candidate()
    bundle = candidate["module_contract"]
    gates = {}
    if reason == "optional":
        action["input_schema"]["required"] = []
    elif reason == "role":
        action["permissions"] = ["tasks.read"]
    elif reason == "gate":
        action["entitlement_gate"] = "pro"
    elif reason == "subscription":
        gates["list_tasks"] = "pro"
    elif reason == "internal":
        action["api_surface"] = "internal"
    elif reason == "no_create":
        bundle["module_yaml"]["actions"] = [action]
    elif reason == "filter":
        action["input_schema"]["properties"]["category"] = {"type": "string"}
    elif reason == "nonstandard":
        action["id"] = "lookup_tasks"
    elif reason == "rows":
        action["output_schema"] = _schema(items="string", total="integer")
    elif reason == "invalid_type":
        action["input_schema"]["properties"]["page"]["type"] = "string"
    elif reason == "preserve_search":
        bundle["fixtures_yaml"] = _document(_literal("search", "home"))
    elif reason == "preserve_page":
        bundle["fixtures_yaml"] = _document(_literal("page", 2))
    elif reason == "float_page":
        bundle["fixtures_yaml"] = _document(_literal("page", 1.0))
    elif reason == "preserve_size":
        bundle["fixtures_yaml"] = _document(_literal("page_size", 101))
    elif reason == "complete":
        bundle["fixtures_yaml"] = _document(_literal("page", 3), _literal("page_size", 8), _literal("search", "local"))
    else:
        doc = bundle["fixtures_yaml"] = _document()
        if reason == "setup":
            doc["fixtures"][0]["setup"] = [_step("seed")]
        else:
            doc["fixtures"][0]["roles"] = ["visitor"]
    before = deepcopy(bundle)
    complete_generated_fixtures(bundle, [{"name": "tasks", "entity": "Task"}], gates)
    assert bundle == before


def _step(label):
    return {"id": label, "module": MODULE, "action": "create_task", "roles": [], "params": [_literal("title", "seed-task")]}


def _setup_candidate():
    candidate, _ = _candidate()
    doc = _document(_literal("page", 1), _literal("page_size", 20), _literal("search", ""))
    doc["fixtures"].append({
        "action": "check_task", "roles": [], "setup": [
            _step("seed-task"),
            {**_step("copy-task"), "params": [_response("title", "seed-task", ["title"])]},
        ], "params": [_response("title", "copy-task", ["title"])],
    })
    candidate["module_contract"]["fixtures_yaml"] = doc
    return candidate, doc["fixtures"][-1]


def test_setup_ids_and_only_their_exact_references_change_together():
    candidate, _ = _setup_candidate()
    before = deepcopy(candidate)
    with pytest.raises(ValueError):
        parse_module_smoke_fixtures(candidate["module_contract"]["fixtures_yaml"])
    closed = close_module_actions(candidate, fixture_owner=MODULE, **_arguments())
    assert candidate == before
    fixture = yaml.safe_load(extract_code_file_map_from_payload(closed)[PATH])["fixtures"][-1]
    first, second = fixture["setup"]
    assert first == _step("seed_task")
    assert second["id"] == "copy_task" and second["params"] == [_response("title", "seed_task", ["title"])]
    assert fixture["params"] == [_response("title", "copy_task", ["title"])]


@pytest.mark.parametrize("conflict", ["collision", "forward", "self", "dangling", "foreign", "invalid", "leading"])
def test_local_label_cannot_retarget_a_binding(conflict):
    candidate, fixture = _setup_candidate()
    if conflict == "collision":
        fixture["setup"].append(_step("seed_task"))
    elif conflict in {"forward", "self"}:
        fixture["setup"][0]["params"] = [_response("title", "copy-task" if conflict == "forward" else "seed-task", ["title"])]
    elif conflict == "dangling":
        fixture["params"][0]["step_id"] = "copy_task"
    elif conflict == "foreign":
        fixture["setup"][0]["module"] = "other-module"
    elif conflict == "leading":
        fixture["setup"][0]["id"] = "-bad"
    else:
        fixture["setup"][0]["id"] = "invalid.label"
    with pytest.raises(ValueError):
        close_module_actions(candidate, fixture_owner=MODULE, **_arguments())


def test_fixture_dispatch_requires_exact_reviewed_initial_ownership():
    ctx = _service_context()
    ctx.update(app_plan_ready=True, build_mode="initial")
    plan = ctx["app_build_plan"]

    def register():
        tasks = ctx["app_task_batch_items"] = [batch_item_for_plan_task(row) for row in plan["build_tasks"]]
        ctx["app_task_batch_results"] = {"_meta": {
            "task_inventory_digest": task_inventory_digest(tasks),
            "input_digests": {"app_build_plan": task_evidence_digest(plan)},
        }}
        return tasks[0]

    owner = register()
    assert initial_fixture_owner(owner, ctx) == MODULE
    assert initial_fixture_owner(owner, {**ctx, "app_task_batch_results": {}}) is None
    assert initial_fixture_owner(owner, {**ctx, "build_mode": "revision"}) is None
    assert initial_fixture_owner(owner, {**ctx, "app_plan_ready": False}) is None
    assert initial_fixture_owner({**owner, "task_id": "foreign"}, ctx) is None
    plan["build_tasks"][1]["owned_paths"].append(PATH)
    owner = register()
    assert initial_fixture_owner(owner, ctx) is None
