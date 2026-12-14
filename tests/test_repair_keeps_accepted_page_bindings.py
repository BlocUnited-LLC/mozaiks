"""A bounded repair keeps the action contracts that accepted pages outside it bind.

Live tool-lending run 42 (mozaiks#1198, 2026-12-06): a contract repair asked
to fix smoke fixtures also rewrote module.yaml and narrowed two read outputs,
dropping returned_at and admin_notes, which accepted pages showed as table
columns. The repair request said to preserve public contracts, but nothing
enforced it: the narrowing was saved, the next gate refused the pages, and the
page task spent its own repair restoring columns the contract repair broke.
"""
from __future__ import annotations

from copy import deepcopy

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.code_file_utils import save_generated_code
from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair
from factory_app.workflows.AppGenerator.tools.task_integrity import (
    RepairOwnershipError,
    validate_repair_candidate,
)
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.page_data_bindings import page_query_binding_errors
from mozaiksai.core.workflow.task_batches import task_evidence_digest, task_inventory_digest
from tests.test_offline_generated_build_acceptance import _generated_build_files

MODULE_PATH = "modules/orders/module.yaml"
PAGE_PATH = "ui/pages/orders.yaml"


def _context(files):
    tasks = [
        {"task_id": "orders.contract", "task_type": "module_contract",
         "capability_pack_id": "orders", "initial_agent": "ConfigMiddlewareAgent",
         "owned_paths": [MODULE_PATH], "depends_on": []},
        {"task_id": "orders.pages", "task_type": "page_bundle",
         "capability_pack_id": "orders", "initial_agent": "AppSchemaAgent",
         "owned_paths": [PAGE_PATH], "depends_on": ["orders.contract"]},
    ]
    plan = {"build_tasks": deepcopy(tasks)}
    results = {
        task["task_id"]: {"code_files": [
            {"filename": path, "content": files[path]} for path in task["owned_paths"] if path in files
        ]} for task in tasks
    }
    results["_meta"] = {
        "evidence_version": 1, "task_inventory_digest": task_inventory_digest(tasks),
        "input_digests": {"app_build_plan": task_evidence_digest(plan)},
        "accepted_output_digests": {
            task["task_id"]: task_evidence_digest(results[task["task_id"]]) for task in tasks
        },
    }
    context = ContextVariablesBridge({
        "app_build_plan": plan, "app_task_batch_items": deepcopy(tasks),
        "app_task_batch_results": results, "generated_files": deepcopy(files),
    })
    repair = prepare_bundle_repair({"passed": False, "diagnostics": [{
        "path": MODULE_PATH, "error": f"{MODULE_PATH} smoke fixture probe failed",
    }]}, context)
    assert repair["active"]["task_id"] == "orders.contract"
    return context


def _module(files, edit):
    module = yaml.safe_load(files[MODULE_PATH])
    edit({action["id"]: action for action in module["actions"]})
    return yaml.safe_dump(module, sort_keys=False)


def _rows(actions):
    return actions["list_orders"]["output_schema"]["properties"]["orders"]["items"]["properties"]


def test_contract_repair_cannot_break_an_explicit_form_without_a_read_endpoint():
    files = _generated_build_files()
    page = yaml.safe_load(files[PAGE_PATH])
    form = next(section for section in page["sections"] if section["primitive"] == "Form")
    form["config"]["submit_action"]["payload"] = {"customer_name": "{form.customer_name}", "status": "new"}
    files[PAGE_PATH] = yaml.safe_dump(page)
    context = _context(files)

    def extra(actions):
        schema = actions["create_order"]["input_schema"]
        schema["properties"]["category"] = {"type": "string"}
        schema["required"].append("category")

    with pytest.raises(RepairOwnershipError, match="required inputs: category"):
        validate_repair_candidate(context, {MODULE_PATH: _module(files, extra)}, existing=files)


def test_contract_repair_cannot_drop_a_column_an_accepted_page_shows():
    files = _generated_build_files()
    context = _context(files)
    narrowed = _module(files, lambda actions: _rows(actions).pop("customer_name"))

    with pytest.raises(RepairOwnershipError) as caught:
        validate_repair_candidate(context, {MODULE_PATH: narrowed}, existing=files)

    message = str(caught.value)
    assert "ui/pages/orders.yaml: " in message
    assert "'customer_name' is not a declared row field in 'orders/list_orders' output_schema" in message
    active = detach(context.get("bundle_repair_result"))["active"]
    assert active["status"] == "rejected"
    assert "customer_name" in active["error"]
    # The rejection wrote nothing; the task's one retry names what to keep.
    retry = prepare_bundle_repair({"passed": False, "diagnostics": [{
        "path": MODULE_PATH, "error": f"{MODULE_PATH} smoke fixture probe failed",
    }]}, context)
    assert retry["active"]["task_id"] == "orders.contract"
    assert "'customer_name' is not a declared row field" in retry["repair_request"]


def test_contract_repair_cannot_remove_an_action_an_accepted_page_reads():
    files = _generated_build_files()
    context = _context(files)
    module = yaml.safe_load(files[MODULE_PATH])
    module["actions"] = [action for action in module["actions"] if action["id"] != "list_orders"]
    with pytest.raises(RepairOwnershipError, match=r"ui/pages/orders\.yaml: .*'orders/list_orders'"):
        validate_repair_candidate(context, {MODULE_PATH: yaml.safe_dump(module, sort_keys=False)}, existing=files)


def test_contract_repair_that_keeps_every_bound_field_is_admitted():
    files = _generated_build_files()
    context = _context(files)
    widened = _module(files, lambda actions: _rows(actions).update(notes={"type": "string"}))

    assert validate_repair_candidate(context, {MODULE_PATH: widened}, existing=files) == {MODULE_PATH: widened}


def test_a_repair_that_fixes_one_problem_of_a_failing_table_is_not_blamed_for_the_next():
    """Server paging reports one incompatibility at a time (Codex review of #1213)."""
    files = _generated_build_files()
    page = yaml.safe_load(files[PAGE_PATH])
    page["sections"][0]["config"].update(pagination_mode="server", pagination=True, page_size=20, total_key="total")
    files[PAGE_PATH] = yaml.safe_dump(page, sort_keys=False)
    files[MODULE_PATH] = _module(files, lambda actions: actions["list_orders"]["output_schema"]["properties"].update(
        total={"type": "integer"},  # Declared, but not required: still incompatible after the inputs exist.
    ))
    context = _context(files)

    def add_query_inputs(actions):
        actions["list_orders"]["input_schema"]["properties"].update(
            page={"type": "integer"}, page_size={"type": "integer"}, search={"type": "string"},
        )

    repaired = _module(files, add_query_inputs)
    contracts = {
        "before": {"orders/list_orders": next(a for a in yaml.safe_load(files[MODULE_PATH])["actions"] if a["id"] == "list_orders")},
        "after": {"orders/list_orders": next(a for a in yaml.safe_load(repaired)["actions"] if a["id"] == "list_orders")},
    }
    before = page_query_binding_errors(page, contracts["before"])
    after = page_query_binding_errors(page, contracts["after"])
    assert before and after and before != after  # The repair exposes a different, already-present problem.

    assert validate_repair_candidate(context, {MODULE_PATH: repaired}, existing=files) == {MODULE_PATH: repaired}


def test_the_contract_save_rejects_a_repair_that_drops_a_column_an_accepted_page_shows():
    files = _generated_build_files()
    context = _context(files)
    module = yaml.safe_load(files[MODULE_PATH])
    list_orders = next(action for action in module["actions"] if action["id"] == "list_orders")
    list_orders["output_schema"]["properties"]["orders"]["items"]["properties"].pop("customer_name")
    context.set("structured_output", {"module_contract": {"module_id": "orders", "module_yaml": module}})

    result = save_generated_code(context)

    assert result["status"] == "rejected", result
    assert "'customer_name' is not a declared row field in 'orders/list_orders' output_schema" in result["error"]
    assert detach(context.get("generated_files")) == files
    assert not detach(context.get("code_files"))


def test_a_page_error_the_bundle_already_had_is_not_charged_to_the_repair():
    files = _generated_build_files()
    page = yaml.safe_load(files[PAGE_PATH])
    page["sections"][0]["config"]["columns"].append({"key": "ghost", "label": "Ghost"})
    files[PAGE_PATH] = yaml.safe_dump(page, sort_keys=False)
    context = _context(files)
    # Widening changes the "Valid fields" list in the page's existing error message.
    widened = _module(files, lambda actions: _rows(actions).update(notes={"type": "string"}))

    assert validate_repair_candidate(context, {MODULE_PATH: widened}, existing=files) == {MODULE_PATH: widened}
