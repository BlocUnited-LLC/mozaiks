"""Pages compile only against real module responses and supplied workflows."""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from factory_app.workflows._shared.pack_selection import selected_pack_rows
from factory_app.workflows.AppGenerator.tools.hook_primitive_catalog import inject_primitive_catalog
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge, _workflow_tool_invocation
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from mozaiksai.core.workflow.generator_support.module_read_actions import close_module_read_actions
from mozaiksai.core.workflow.generator_support.page_plan_utils import (
    DATA_TABLE_DEFAULT_PAGE_SIZE,
    compile_page_data_sources,
    module_action_index,
    module_action_index_from_context,
    normalize_planned_page_content,
)
from tests.reviewed_pack_fixture import registered_pack_fixture, reviewed_pack_fixture


def _files():
    return {"modules/tasks/module.yaml": yaml.safe_dump({
        "module": {"id": "tasks"}, "actions": [
            {"id": "list_tasks", "output_schema": {"type": "object", "properties": {
                "items": {"type": "array", "items": {"type": "object", "properties": {
                    "id": {"type": "string"}, "title": {"type": "string"}, "done": {"type": "boolean"},
                }}}, "total": {"type": "integer"},
            }}},
            {"id": "summarize_tasks", "output_schema": {"type": "object", "properties": {
                "tasks_completed": {"type": "integer"}, "total_tasks": {"type": "integer"},
            }}},
            {"id": "update_task", "entitlement_gate": "task.edit", "input_schema": {
                "type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
            }, "output_schema": {"type": "object", "properties": {"updated": {"type": "boolean"}}}},
        ],
    })}


def _declare_server_contract(action):
    action["input_schema"] = {"type": "object", "properties": {
        "page": {"type": "integer"}, "page_size": {"type": "integer"}, "search": {"type": "string"},
    }}
    action["output_schema"]["required"] = ["items", "total"]


def _dashboard():
    return {"name": "dashboard", "sections": [
        {"id": "summary", "primitive": "SummaryStrip", "config": {
            "data_source": {"module_id": "tasks", "action_id": "summarize_tasks"},
            "items": [{"label": "Completed tasks", "value_key": "tasks_completed"}],
        }},
        {"id": "tasks", "primitive": "ResourceTable", "config": {
            "data_source": {"module_id": "tasks", "action_id": "list_tasks"},
            "data_key": "tasks", "columns": [{"key": "title", "label": "Task"}],
        }},
    ]}


def test_live_kpi_mismatch_rejects_with_real_field_choices_and_no_semantic_rename():
    page = _dashboard()
    metric = page["sections"][0]["config"]["items"][0]
    metric["value_key"] = "completed_tasks"
    with pytest.raises(ValueError, match="completed_tasks.*Valid fields: tasks_completed, total_tasks"):
        compile_page_data_sources(page, module_action_index(_files()), reject_api_endpoints=True)
    assert metric["value_key"] == "completed_tasks"
    assert page["sections"][1]["config"]["data_key"] == "items"


@pytest.mark.parametrize("primitive,mode", [("ResourceTable", "client"), ("DataTable", "client"), ("DataTable", "server")])
def test_compiler_fills_declared_canonical_list_envelope_in_every_table_mode(primitive, mode):
    page = _dashboard()
    table = page["sections"][1]
    table["primitive"] = primitive
    table["config"]["pagination_mode"] = mode
    if mode == "server":
        table["config"].update(pagination=True, page_size=20, total_key="task_count")
    index = module_action_index(_files())
    if mode == "server":
        _declare_server_contract(index["tasks"]["list_tasks"])
    compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert table["config"]["data_key"] == "items"
    assert table["config"].get("total_key") == ("total" if mode == "server" else None)
    unchanged = deepcopy(page)
    assert compile_page_data_sources(page, index) == 0
    assert page == unchanged


def test_table_columns_are_checked_against_item_properties_before_materialization():
    page = _dashboard()
    page["sections"][1]["config"]["columns"] = [{"key": "task_title"}]
    with pytest.raises(ValueError, match="task_title.*Valid fields: done, id, title"):
        normalize_planned_page_content(yaml.safe_dump(page), modules=module_action_index(_files()))


def test_compiler_does_not_guess_between_multiple_returned_arrays():
    index = module_action_index(_files())
    output = index["tasks"]["list_tasks"]["output_schema"]
    output["properties"]["archived_items"] = deepcopy(output["properties"]["items"])
    with pytest.raises(ValueError, match="data_key.*tasks.*Valid fields: archived_items, items, total"):
        compile_page_data_sources(_dashboard(), index)


def test_compiler_preserves_explicit_nested_table_response_paths():
    index = module_action_index(_files())
    _declare_server_contract(index["tasks"]["list_tasks"])
    output = index["tasks"]["list_tasks"]["output_schema"]
    output["required"] = ["archive"]
    output["properties"]["archive"] = {"type": "object", "required": ["items", "total"], "properties": {
        "items": deepcopy(output["properties"]["items"]), "total": {"type": "integer"},
    }}
    page = _dashboard()
    page["sections"][1]["primitive"] = "DataTable"
    config = page["sections"][1]["config"]
    config.update(data_key="archive.items", total_key="archive.total", pagination_mode="server",
                  pagination=True, page_size=20)
    compile_page_data_sources(page, index)
    assert config["data_key"] == "archive.items"
    assert config["total_key"] == "archive.total"


def test_dependency_inventory_and_prompt_preserve_output_fields_and_paid_actions():
    files = _files()
    context = ContextVariablesBridge({"dependency_task_outputs": {"tasks-module": {
        "code_files": [{"filename": path, "content": content} for path, content in files.items()],
    }}})
    index = module_action_index_from_context(context)
    assert index == module_action_index(files)
    agent = SimpleNamespace(name="AppSchemaAgent", system_message="", context_variables=context)
    agent.update_system_message = lambda message: setattr(agent, "system_message", message)
    inject_primitive_catalog(agent, [])
    assert "tasks_completed:" in agent.system_message
    assert "entitlement_gate: task.edit" in agent.system_message
    assert "title:" in agent.system_message
    assert "[AVAILABLE PAGE WORKFLOWS]\n" in agent.system_message
    assert "[]" in agent.system_message


@pytest.mark.parametrize(("auth_strategy", "tenancy", "told", "auth_mode"), [
    ("public", "app_wide", True, None),
    (None, None, True, None),
    ("public", "per_user", False, None),
    ("basic-login", "app_wide", False, None),
    ("public", "app_wide", False, "public_self_signup"),
])
def test_page_author_is_told_when_the_app_has_no_sign_in(auth_strategy, tenancy, told, auth_mode):
    """Live run 20 (2026-12-04): a no-sign-in app's page omitted meta.requiresAuth and could not open."""
    contract = None if tenancy is None else {"version": "1", "shared_collections": [], "surfaces": [{
        "surface_id": "notes", "surface_kind": "module", "collections": [{
            "name": "notes", "entity": "Note", "scope": "app", "tenancy": tenancy,
            "owner_field": None if tenancy == "app_wide" else "created_by",
            "fields": [{"name": "created_by", "type": "string", "required": True}],
            "ownership": {"surface_id": "notes", "surface_kind": "module"},
        }],
    }]}
    context = ContextVariablesBridge({
        "app_build_plan": {"auth_strategy": auth_strategy, "roles": [], "auth_mode": auth_mode},
        "data_contract": contract,
    })
    agent = SimpleNamespace(name="AppSchemaAgent", system_message="", context_variables=context)
    agent.update_system_message = lambda message: setattr(agent, "system_message", message)
    inject_primitive_catalog(agent, [])
    assert ("[APP SIGN-IN]" in agent.system_message) is told
    if told:
        assert "Every page you write must declare meta: {requiresAuth: false}." in agent.system_message


@pytest.mark.parametrize(("auth_strategy", "tenancy", "packs", "told"), [
    ("public", "app_wide", [], True),
    ("public", "per_user", [], False),
    ("basic-login", "app_wide", [], False),
    ("public", "app_wide", [{"pack_id": "messaging"}], False),
])
def test_module_contract_author_is_told_when_the_app_has_no_sign_in(monkeypatch, auth_strategy, tenancy, packs, told):
    """F18 (live runs 21-28a): the module author marked the canonical create public in a no-sign-in app.

    A reviewed reusable pack may add owner-scoped data, so with one selected
    the app is not certainly without sign-in and no hint is given.
    """
    from factory_app.workflows._shared import design_access_policy as hooks

    monkeypatch.setattr(hooks, "resolve_reviewed_pack_selection", lambda _context: packs)
    contract = {"version": "1", "shared_collections": [], "surfaces": [{
        "surface_id": "notes", "surface_kind": "module", "collections": [{
            "name": "notes", "entity": "Note", "scope": "app", "tenancy": tenancy,
            "owner_field": None if tenancy == "app_wide" else "created_by",
            "fields": [{"name": "created_by", "type": "string", "required": True}],
            "ownership": {"surface_id": "notes", "surface_kind": "module"},
        }],
    }]}
    context = ContextVariablesBridge({
        "app_build_plan": {"auth_strategy": auth_strategy, "roles": []}, "data_contract": contract,
    })
    agent = SimpleNamespace(name="ConfigMiddlewareAgent", system_message="", context_variables=context)
    agent.update_system_message = lambda message: setattr(agent, "system_message", message)
    hooks.inject_app_sign_in(agent, [])
    assert ("[APP SIGN-IN]" in agent.system_message) is told
    if told:
        assert "Leave api_surface null on canonical create, update and delete actions" in agent.system_message


def test_compiler_rejects_invented_workflow_and_accepts_supplied_workflow():
    page = {"name": "dashboard", "sections": [{"id": "create", "primitive": "Button", "config": {
        "action": {"action_type": "workflow", "label": "Create", "workflow_id": "CreateTask"},
    }}]}
    with pytest.raises(ValueError, match="CreateTask.*not present.*Valid workflows: \\(none in the bundle\\)"):
        compile_page_data_sources(deepcopy(page), {})
    compile_page_data_sources(page, {}, workflow_names={"CreateTask"})


def test_canonical_read_schema_exposes_actual_service_projection_fields_to_pages():
    collection = {
        "name": "tasks", "entity": "Task", "scope": "app", "tenancy": "per_user", "owner_field": "owner_id",
        "ownership": {"surface_id": "tasks", "surface_kind": "module"},
        "fields": [{"name": name, "type": "string", "required": True} for name in ("_id", "owner_id", "title")],
    }
    contract = {"surfaces": [{"surface_id": "tasks", "surface_kind": "module", "collections": [collection]}]}
    plan = {"capability_packs": [{"capability_pack_id": "tasks", "capability_source": "generated_module", "primary_entities": ["Task"]}]}
    output = close_module_read_actions({"module_contract": {"module_id": "tasks", "module_yaml": {
        "module": {"id": "tasks"}, "actions": [],
    }}}, app_build_plan=plan, data_contract=contract)
    index = module_action_index(extract_code_file_map_from_payload(output))
    rows = index["tasks"]["list_tasks"]["output_schema"]["properties"]["items"]["items"]
    assert rows["properties"] == {name: {"type": "string"} for name in ("_id", "owner_id", "title")}
    assert index["tasks"]["get_tasks"]["output_schema"]["properties"]["item"] == rows
    page = _dashboard()
    page["sections"] = [page["sections"][1]]
    page["sections"][0]["primitive"] = "DataTable"
    page["sections"][0]["config"].update(
        pagination_mode="server", pagination=True, page_size=20, total_key="total",
    )
    compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert page["sections"][0]["config"]["data_key"] == "items"


@pytest.mark.asyncio
@pytest.mark.parametrize("template_key,passed", [("count", True), ("invented", False)])
async def test_assembly_validates_actual_pack_page_and_action_outputs(tmp_path, monkeypatch, template_key, passed):
    from factory_app.workflows.AppGenerator.tools import assemble_app_tasks as assembly

    page = {
        "schema_version": "mozaiks.app_page.v1", "name": "dashboard", "title": "Dashboard", "route": "/dashboard",
        "page_type": "analytics_dashboard", "layout": "full-width", "sections": [{
            "id": "count", "primitive": "Metric", "config": {
                "label": "Count", "api_endpoint": "/api/modules/reports/summary", "value_key": "stale_field",
            },
        }],
    }
    manifest = {"module": {"id": "reports"}, "actions": [{"id": "summary", "output_schema": {
        "type": "object", "properties": {"count": {"type": "integer"}},
    }}]}
    original_files = {
        "modules/reports/module.yaml": yaml.safe_dump(manifest), "ui/pages/dashboard.yaml": yaml.safe_dump(page),
    }
    final_page = deepcopy(page)
    final_page["sections"][0]["config"]["value_key"] = template_key
    template_manifest = {
        "schema_version": "mozaiks.module.v1",
        "module": {"id": "reports", "handler": "backend.handler:ReportsHandler"},
        "actions": [{
            **manifest["actions"][0],
            "description": "Read the report count.",
            "handler_method": "summary",
            "api_surface": "public_readonly",
        }],
    }
    template_files = {
        "modules/reports/module.yaml": yaml.safe_dump(template_manifest),
        "ui/pages/dashboard.yaml": yaml.safe_dump(final_page),
    }
    pack_id = "reporting_dashboard"
    pack = registered_pack_fixture(tmp_path, monkeypatch, pack_id, "generated_module")
    root = Path(pack["pack_source_path"])
    config_path = root / "context.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["assets"].append({"path": "templates", "kind": "templates"})
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    contract_path = root / "contract.yaml"
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    contract["required_outputs"] = [{"path": path, "owner": "templates"} for path in template_files]
    contract_path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    for path, content in template_files.items():
        template = root / "templates" / path
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text(content, encoding="utf-8")

    values = reviewed_pack_fixture({
        "generated_files": original_files,
        "app_build_plan": {
            "pages": [{"name": "dashboard", "route": "/dashboard"}],
            "build_tasks": [{
                "task_id": "page", "task_type": "page_bundle", "owned_paths": ["ui/pages/dashboard.yaml"],
            }],
        },
    }, [pack_id])
    values["app_build_plan"]["capability_packs"] = selected_pack_rows(values)
    context = ContextVariablesBridge(values)
    with _workflow_tool_invocation(context):
        result = await assembly.assemble_app_tasks(context_variables=context)
    assert result["success"] is passed, result
    if passed:
        assembled = context.get("generated_files")
        assert assembled["modules/reports/module.yaml"] == template_files["modules/reports/module.yaml"]
        assert yaml.safe_load(assembled["ui/pages/dashboard.yaml"])["sections"][0]["config"]["value_key"] == "count"
    else:
        assert "invented" in result["error"] and "Valid fields: count" in result["error"]
        assert context.get("generated_files") == original_files


def _paged_table(**config):
    """Live run 41's tools grid: a DataTable on a paged read, without its paging written."""
    page = _dashboard()
    table = page["sections"][1]
    table["primitive"] = "DataTable"
    table["config"].update(config)
    index = module_action_index(_files())
    _declare_server_contract(index["tasks"]["list_tasks"])
    return page, table["config"], index


@pytest.mark.parametrize("authored", [{}, {"pagination_mode": "client"}, {"pagination": False}, {"page_size": 50}])
def test_a_table_on_a_paged_read_is_compiled_to_the_server_paging_the_read_determines(authored, caplog):
    """Runs 38 and 41 (mozaiks#1198) each spent their one page-task correction on exactly this."""
    page, config, index = _paged_table(**authored)
    with caplog.at_level("INFO"):
        compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert config["pagination_mode"] == "server" and config["pagination"] is True
    assert config["page_size"] == authored.get("page_size", 20)
    assert (config["data_key"], config["total_key"]) == ("items", "total")
    assert any("PAGE_TABLE_PAGING_MATERIALIZED: tasks" in record.getMessage() for record in caplog.records)
    unchanged = deepcopy(page)
    assert compile_page_data_sources(page, index) == 0
    assert page == unchanged


def test_complete_server_paging_is_left_as_authored():
    page, config, index = _paged_table(pagination_mode="server", pagination=True, page_size=10, total_key="total")
    compile_page_data_sources(page, index, reject_api_endpoints=True)
    paging = ("pagination_mode", "pagination", "page_size", "total_key")
    assert {key: config[key] for key in paging} == {
        "pagination_mode": "server", "pagination": True, "page_size": 10, "total_key": "total",
    }


def test_an_explicit_out_of_range_page_size_is_refused_not_rewritten():
    page, config, index = _paged_table(page_size=500)
    with pytest.raises(ValueError, match="require DataTable with pagination_mode: server"):
        compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert config["page_size"] == 500 and "pagination_mode" not in config


def test_a_default_page_size_the_read_rejects_is_not_filled():
    page, config, index = _paged_table()
    index["tasks"]["list_tasks"]["input_schema"]["properties"]["page_size"]["maximum"] = 10
    with pytest.raises(ValueError, match="require DataTable with pagination_mode: server"):
        compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert "pagination_mode" not in config and "page_size" not in config


def test_a_read_without_the_search_input_is_not_switched_and_still_names_the_gap():
    page, config, index = _paged_table()
    del index["tasks"]["list_tasks"]["input_schema"]["properties"]["search"]
    with pytest.raises(ValueError, match="pagination_mode: server.*explicit string input named search"):
        compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert "pagination_mode" not in config


def test_a_resource_table_on_a_paged_read_is_still_refused():
    page, config, index = _paged_table()
    page["sections"][1]["primitive"] = "ResourceTable"
    with pytest.raises(ValueError, match="require DataTable with pagination_mode: server"):
        compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert "pagination_mode" not in config


def test_the_filled_page_size_is_the_data_table_schema_default():
    schemas = Path("chat-ui/src/ui/page-renderer/primitive_schemas.json").read_text(encoding="utf-8")
    described = json.loads(schemas)["DataTable"]["properties"]["page_size"]
    assert f"default {DATA_TABLE_DEFAULT_PAGE_SIZE} " in described


@pytest.mark.parametrize("authored", [{}, {"search": None}])
def test_a_read_that_rejects_typed_search_is_not_filled_for_a_default_search_box(authored):
    """The renderer shows the search box unless the table sets search: false (Codex on #1209)."""
    page, config, index = _paged_table(**authored)
    index["tasks"]["list_tasks"]["input_schema"]["properties"]["search"]["enum"] = [""]
    with pytest.raises(ValueError, match="rejects the table's initial, next-page or enabled text-search query"):
        compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert "pagination_mode" not in config


def test_a_table_with_search_off_is_filled_for_a_read_that_rejects_typed_search():
    page, config, index = _paged_table(search=False)
    index["tasks"]["list_tasks"]["input_schema"]["properties"]["search"]["enum"] = [""]
    compile_page_data_sources(page, index, reject_api_endpoints=True)
    assert (config["pagination_mode"], config["search"]) == ("server", False)


def test_an_authored_server_table_with_the_default_search_box_is_refused_when_the_read_rejects_typed_search():
    page, config, index = _paged_table(pagination_mode="server", pagination=True, page_size=20, total_key="total")
    index["tasks"]["list_tasks"]["input_schema"]["properties"]["search"]["enum"] = [""]
    with pytest.raises(ValueError, match="enabled text-search query"):
        compile_page_data_sources(page, index, reject_api_endpoints=True)
