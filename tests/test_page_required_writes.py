"""A reviewed declarative page must expose its required write actions on its own route."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.assemble_app_tasks import (
    _apply_planned_page_contracts,
)
from mozaiksai.core.workflow.generator_support import design_access_policy
from mozaiksai.core.workflow.generator_support.module_read_grants import (
    ReadGrantAction,
    ReviewedPageReadGrants,
)
from mozaiksai.core.workflow.generator_support.page_action_bindings import (
    page_input_binding_errors,
    planned_page_writes,
    reachable_page_action_keys,
    validate_required_page_writes,
)
from mozaiksai.core.workflow.generator_support.page_plan_utils import compile_page_data_sources
from mozaiksai.core.workflow.task_batches import execute_task_batches_for_trigger
from tests.test_appschema_scoped_manifest import _batch_config, _task


def _write(action, action_type="submit"):
    return {"label": action, "action_type": action_type, "href": f"/api/modules/content/{action}"}


def test_compiler_returns_incomplete_explicit_submission_to_page_owner():
    action = {"action_type": "submit", "data_source": {"module_id": "content", "action_id": "create_entry"},
              "payload": {"title": "{form.title}"}}
    page = {"name": "editor", "sections": [{"primitive": "Form", "id": "add", "config": {
        "fields": [{"name": "title"}, {"name": "status"}], "submit_action": action,
    }}]}
    modules = {"content": {"create_entry": {"input_schema": {
        "type": "object", "properties": {"title": {"type": "string"}, "status": {"type": "string"}},
        "required": ["title", "status"],
    }}}}
    before = deepcopy(modules)
    with pytest.raises(ValueError, match=r"editor/add.submit_action.*content/create_entry.*required inputs: status"):
        compile_page_data_sources(deepcopy(page), modules)
    action["payload"]["status"] = "open"
    compile_page_data_sources(page, modules)
    assert modules == before


def test_explicit_write_inputs_cover_nested_actions_and_leave_implicit_row_binding_alone():
    action = _write("archive_entry", "delete")
    page = {"sections": [{"primitive": "Modal", "config": {"children": [
        {"primitive": "DataTable", "config": {"actions": [action]}},
    ]}}]}
    contracts = {"content/archive_entry": {"input_schema": {"properties": [
        {"name": "id", "required": True}, {"name": "notify", "required": True}, {"name": "reason", "required": False},
    ]}}}
    assert not page_input_binding_errors(page, contracts)
    action["payload"] = {}
    assert "required inputs: id, notify" in page_input_binding_errors(page, contracts)[0]
    action["payload"] = [{"key": "id", "value": "{selected_row.id}"}, {"key": "notify", "value": False}]
    assert not page_input_binding_errors(page, contracts)


def _editor():
    return {
        "schema_version": "mozaiks.app_page.v1", "name": "editor", "route": "/editor",
        "title": "Editor", "page_type": "record_list", "layout": "full-width",
        "sections": [
            {"id": "entries", "primitive": "DataTable", "config": {
                "columns": [{"key": "title"}], "api_endpoint": "/api/modules/content/list_entries",
                "selection": "single", "actions": [
                    {**_write("archive_entry", "delete"), "requires_selection": True},
                    {"label": "New draft", "action_type": "event", "event_type": "ui.modal.open",
                     "payload": {"modal_id": "create"}},
                ],
            }},
            {"id": "create", "primitive": "Modal", "config": {"children": [
                {"id": "form", "primitive": "Form", "config": {
                    "fields": [{"name": "title", "type": "text", "label": "Title"}],
                    "submit_action": _write("create_entry"),
                }},
            ]}},
        ],
    }


def _plan(page, *writes):
    return {"name": page["name"], "route": page["route"], "ui_surface": "declarative_page",
            "required_write_actions": [{"module_id": "content", "action_id": action} for action in writes]}


def _validate(page, planned):
    validate_required_page_writes(yaml.safe_dump(page), page["route"], planned_page_writes([planned]), "ui/pages/editor.yaml")


@pytest.mark.parametrize("defect", [
    None, "blank_recipient", "absent_field", "checkbox_recipient", "literal_record", "wrong_table", "no_selection",
    "missing_revoke", "broken_duplicate", "wrong_route", "separate_revoke",
])
def test_native_sharing_uses_the_reviewed_routes_and_editable_input_for_a_selected_record(defect):
    page = _editor()
    table, modal = page["sections"]
    config = table["config"]
    payload = {"entry_id": "{selected_row.entry_id}"}
    revoke = {**_write("revoke_entry_read"), "requires_selection": True, "payload": payload}
    grant = {**_write("grant_entry_read"), "payload": {**payload, "reader_user_id": "{form.teammate}"}}
    config["actions"][0] = revoke
    config["actions"][1]["requires_selection"] = True
    form = modal["config"]["children"][0]["config"]
    form.update(fields=[{"name": "teammate", "type": "text", "label": "Teammate"}], submit_action=grant)
    grants = {f"content/{name}_entry_read": ReadGrantAction(f"{name}_entry_read", "entries", "entry_id", name == "grant")
              for name in ("grant", "revoke")}
    placements = {page["route"]: grants.copy()}
    if defect == "blank_recipient":
        grant["payload"]["reader_user_id"] = ""
    if defect == "absent_field":
        form["fields"][0]["name"] = "other"
    if defect == "checkbox_recipient":
        form["fields"][0]["type"] = "checkbox"
    if defect == "literal_record":
        grant["payload"]["entry_id"] = "entry_id"
    if defect == "wrong_table":
        config["api_endpoint"] = "/api/modules/content/list_comments"
    if defect == "no_selection":
        config["selection"] = "none"
    if defect in ("missing_revoke", "separate_revoke"):
        config["actions"].remove(revoke)
    if defect == "broken_duplicate":
        config["actions"].append({**grant, "payload": {**payload, "reader_user_id": ""}})
    if defect == "wrong_route":
        page["route"] = "/other"
    if defect == "separate_revoke":
        key = "content/revoke_entry_read"
        placements["/manage"] = {key: placements[page["route"]].pop(key)}
    scope = ReviewedPageReadGrants(frozenset(key for row in placements.values() for key in row), placements)
    content = yaml.safe_dump(page)
    if defect is None or defect == "separate_revoke":
        validate_required_page_writes(content, page["route"], {}, "ui/pages/editor.yaml", identity_validated=True, read_grants=scope)
    else:
        with pytest.raises(ValueError, match=r"content/(grant|revoke)_entry_read"):
            validate_required_page_writes(content, page["route"], {}, "ui/pages/editor.yaml", identity_validated=True, read_grants=scope)


def test_required_controls_accept_submit_in_an_openable_modal_and_delete_on_a_selectable_table():
    page = _editor()
    _validate(page, _plan(page, "create_entry", "archive_entry"))


def test_reviewed_edit_receives_the_selected_record_and_submits_its_actual_id():
    page = _editor()
    table, modal = page["sections"]
    form = modal["config"]["children"][0]
    submit = {**_write("update_entry"), "payload": {"entry_id": "selected_row.entry_id", "title": "{form.title}"}}
    form["config"].update(initial_values_key="selected_row", submit_action=submit)
    plan = _plan(page, "update_entry")
    with pytest.raises(ValueError, match=r"literal text.*Use \{selected_row.entry_id\}"):
        _validate(page, plan)
    submit["payload"]["entry_id"] = "{selected_row.entry_id}"
    _validate(page, plan)
    table["config"]["actions"] = []
    page["sections"] = [table, form]
    with pytest.raises(ValueError, match="modal opened by an action on the selectable table"):
        _validate(page, plan)


def test_reviewed_form_rejects_a_bare_selected_row_path_even_when_the_action_renames_it():
    page = _editor()
    form = page["sections"][1]["config"]["children"][0]["config"]
    payload = {"record_id": "selected_row.entry.id", "title": "{form.title}",
               "description": "Use selected_row.entry.id here."}
    form.update(initial_values_key="selected_row", submit_action={**_write("update_entry"), "payload": payload})
    plan = _plan(page, "update_entry")
    with pytest.raises(ValueError, match=r"literal text.*Use \{selected_row\.entry\.id\}"):
        _validate(page, plan)
    payload["record_id"] = "{selected_row.entry.id}"
    _validate(page, plan)
    # A create form may intentionally submit this text as a literal.
    form.pop("initial_values_key")
    form["submit_action"] = {**_write("create_entry"), "payload": {"record_id": "selected_row.entry.id", "title": "{form.title}"}}
    _validate(page, _plan(page, "create_entry"))


def test_form_bound_edit_needs_an_opener_that_can_supply_its_initial_row():
    page = _editor()
    table, modal = page["sections"]
    form = modal["config"]["children"][0]["config"]
    form["fields"].append({"name": "entry_id", "type": "text", "label": "Entry ID"})
    form.update(initial_values_key="selected_row", submit_action={
        **_write("update_entry"), "payload": {"record_id": "{form.entry_id}", "title": "{form.title}"},
    })
    plan = _plan(page, "update_entry")
    _validate(page, plan)
    header = {"id": "header", "primitive": "PageHeader", "config": {
        "title": "Entries", "actions": [table["config"]["actions"][1]],
    }}
    page["sections"] = [header, modal]
    with pytest.raises(ValueError, match="missing reachable write controls for content/update_entry"):
        _validate(page, plan)
    page["sections"].append(table)
    _validate(page, plan)


@pytest.mark.parametrize("reference", ["{selected_row.entry_id}", "archived-{ row.entry_id }", "{selected_rows.0.entry_id}"])
def test_header_cannot_supply_a_record_even_if_it_requests_selection(reference):
    page = _editor()
    action = {**_write("archive_entry"), "requires_selection": True, "payload": {"entry_id": reference}}
    page["sections"] = [{"id": "header", "primitive": "PageHeader", "config": {"title": "Entries", "actions": [action]}}]
    with pytest.raises(ValueError, match="missing reachable write controls for content/archive_entry"):
        _validate(page, _plan(page, "archive_entry"))
    # The renderer can submit an empty selection as a list without needing an individual record.
    action["payload"] = {"selection": "{selected_rows}", "count": "{selected_rows.length}"}
    _validate(page, _plan(page, "archive_entry"))


@pytest.mark.parametrize("source", ["header", "button", "unbound_table", "table_empty", "selectable_table"])
def test_a_modal_receives_only_rows_its_opener_can_supply(source):
    page = _editor()
    table, modal = page["sections"]
    opener = table["config"]["actions"][1]
    form = modal["config"]["children"][0]["config"]
    form["submit_action"] = {**_write("archive_entry"), "payload": [
        {"key": "entry_id", "value": "{selected_row.entry_id}"}, {"key": "title", "value": "{form.title}"},
    ]}
    if source == "header":
        page["sections"][0] = {"id": "header", "primitive": "PageHeader", "config": {"title": "Edit", "actions": [opener]}}
    elif source == "button":
        page["sections"][0] = {"id": "open", "primitive": "Button", "config": {"label": "Edit", "action": opener}}
    elif source == "table_empty":
        table["config"]["actions"] = []
        table["config"]["empty"] = {"title": "No entries", "action": opener}
    else:
        table["config"]["actions"] = [opener]  # A selectable toolbar may pass a row with or without requires_selection.
        if source == "unbound_table":
            table["config"].pop("api_endpoint")
    if source == "selectable_table":
        _validate(page, _plan(page, "archive_entry"))
    else:
        with pytest.raises(ValueError, match="missing reachable write controls for content/archive_entry"):
            _validate(page, _plan(page, "archive_entry"))


def test_table_selection_needs_a_source_and_a_multi_row_token_needs_multi_selection():
    page = _editor()
    table = page["sections"][0]["config"]
    endpoint = table.pop("api_endpoint")
    with pytest.raises(ValueError, match="missing reachable write controls for content/archive_entry"):
        _validate(page, _plan(page, "archive_entry"))
    table["api_endpoint"] = endpoint
    table["actions"][0]["payload"] = {"second": "{selected_rows.1.entry_id}"}
    with pytest.raises(ValueError, match="missing reachable write controls for content/archive_entry"):
        _validate(page, _plan(page, "archive_entry"))
    table["selection"] = "multi"
    _validate(page, _plan(page, "archive_entry"))
    # A server table discards its selection on page changes. A second row
    # can only supply the action's ID when both rows fit on one page.
    table.update(pagination_mode="server", pagination=True, data_key="entries", total_key="total", page_size=1)
    with pytest.raises(ValueError, match="missing reachable write controls for content/archive_entry"):
        _validate(page, _plan(page, "archive_entry"))
    table["page_size"] = 2
    _validate(page, _plan(page, "archive_entry"))

    table.update(pagination_mode="client", total_key=None, page_size=1)
    with pytest.raises(ValueError, match="missing reachable write controls for content/archive_entry"):
        _validate(page, _plan(page, "archive_entry"))
    table["columns"][0]["sortable"] = True
    _validate(page, _plan(page, "archive_entry"))
    table["actions"][0]["payload"] = {"fourth": "{selected_rows.3.entry_id}"}
    with pytest.raises(ValueError, match="missing reachable write controls for content/archive_entry"):
        _validate(page, _plan(page, "archive_entry"))


def test_modal_reached_again_from_a_table_can_receive_a_record_after_a_header_open():
    page = _editor()
    table, modal = page["sections"]
    opener = table["config"]["actions"][1]
    table["config"]["actions"] = [opener]
    modal["config"]["children"][0]["config"]["submit_action"] = {
        **_write("archive_entry"), "payload": {"entry_id": "{selected_row.entry_id}", "title": "{form.title}"},
    }
    header = {"id": "header", "primitive": "PageHeader", "config": {"title": "Entries", "actions": [deepcopy(opener)]}}
    page["sections"] = [header, modal, table]
    _validate(page, _plan(page, "archive_entry"))


def test_nested_table_does_not_borrow_its_openers_rows_and_can_supply_its_own():
    page = _editor()
    table, modal = page["sections"]
    inner = deepcopy(table)
    inner["id"] = "related"
    del inner["config"]["api_endpoint"]
    table["config"]["actions"].pop(0)
    inner["config"]["actions"] = [{
        **_write("archive_entry"), "requires_selection": True, "payload": {"entry_id": "{row.entry_id}"},
    }]
    modal["config"]["children"] = [inner]
    with pytest.raises(ValueError, match="missing reachable write controls for content/archive_entry"):
        _validate(page, _plan(page, "archive_entry"))
    inner["config"]["api_endpoint"] = "/api/modules/content/list_entries"
    _validate(page, _plan(page, "archive_entry"))


def test_catalog_item_callbacks_supply_the_clicked_item():
    page = _editor()
    config = {"plans": [{"plan_id": "plus", "label": "Plus"}],
              "plan_action": {**_write("choose_plan"), "payload": {"id": "{selected_row.plan_id}"}}}
    page["sections"] = [{"id": "plans", "primitive": "PricingCatalog", "config": config}]
    _validate(page, _plan(page, "choose_plan"))
    config["plans"] = []
    with pytest.raises(ValueError, match="missing reachable write controls for content/choose_plan"):
        _validate(page, _plan(page, "choose_plan"))


@pytest.mark.parametrize("case", ["malformed_yaml", "invalid_schema", "moved_route"])
def test_changed_snapshot_must_still_match_the_reviewed_page_identity_and_schema(case):
    page = _editor()
    expected = planned_page_writes([_plan(page, "archive_entry")])
    if case == "moved_route":
        page["route"] = "/other"
    elif case == "invalid_schema":
        page["sections"][0]["primitive"] = "InventedTable"
    content = "]" if case == "malformed_yaml" else yaml.safe_dump(page)
    with pytest.raises(ValueError, match=r"ui/pages/editor.yaml: "):
        validate_required_page_writes(content, "/editor", expected, "ui/pages/editor.yaml")


def test_only_legacy_declarative_rows_read_their_bound_design_and_only_once(monkeypatch):
    reviewed = {route: [{"module_id": "content", "action_id": "archive_entry"}]
                for route in ("/one", "/two", "/empty", "/custom")}
    context = {"design_docs_build_artifact": {"artifact_version_id": "reviewed-version"}}
    calls = []

    def resolve(value):
        calls.append(value)
        return reviewed

    monkeypatch.setattr(design_access_policy, "resolve_reviewed_page_writes", resolve)
    pages = [{"route": "/one"}, {"route": "/two"}, {"route": "/empty", "required_write_actions": []},
             {"route": "/custom", "ui_surface": "custom_react_page"}]
    assert planned_page_writes(pages, context) == {"/one": {"content/archive_entry"}, "/two": {"content/archive_entry"}}
    assert planned_page_writes(pages[2:], context) == {}
    assert calls == [context]


@pytest.mark.parametrize("case, missing", [
    ("closed_modal", "content/create_entry"),
    ("disabled_form", "content/create_entry"),
    ("selection_disabled", "content/archive_entry"),
    ("read_only", "content/archive_entry, content/create_entry"),
    ("read_source_spoof", "content/archive_entry"),
])
def test_missing_writes_name_the_route_and_reachable_controls_for_repair(case, missing):
    page = _editor()
    table = page["sections"][0]["config"]
    if case == "closed_modal":
        table["actions"].pop()
    elif case == "disabled_form":
        page["sections"][1]["config"]["children"][0]["config"]["disabled"] = True
    elif case == "selection_disabled":
        table["selection"] = "none"
    elif case == "read_only":
        table["actions"] = []
    else:
        table["actions"].pop(0)
        table["api_endpoint"] = "/api/modules/content/archive_entry"
    with pytest.raises(ValueError) as error:
        _validate(page, _plan(page, "create_entry", "archive_entry"))
    assert f"ui/pages/editor.yaml: route '/editor' is missing reachable write controls for {missing}." in str(error.value)
    assert "data_source" in str(error.value)


def test_required_writes_are_per_page_and_action_hints_do_not_imply_writes():
    page = _editor()
    other = {**deepcopy(page), "name": "secondary", "route": "/secondary"}
    page["sections"][0]["config"]["actions"].pop(0)
    page_with_hints = {"route": "/editor", "primary_actions": ["archive_entry"], "primary_entities": ["ContentEntry"]}
    _validate(page, page_with_hints)
    assert planned_page_writes([{**_plan(other, "archive_entry"), "ui_surface": "custom_react_page"}]) == {}
    pages = [_plan(page, "archive_entry"), _plan(other)]
    task = _task("both")
    task["owned_paths"] = ["ui/pages/secondary.yaml", "ui/pages/editor.yaml"]
    files = [{"filename": f"ui/pages/{item['name']}.yaml", "content": yaml.safe_dump(item)} for item in (other, page)]
    with pytest.raises(ValueError, match="ui/pages/editor.yaml: route '/editor'.*content/archive_entry"):
        _apply_planned_page_contracts(files, {"pages": pages, "build_tasks": [task]})


@pytest.mark.parametrize("actual", [[], [{"module": "content", "action": "count", "label": "Everything"}]])
def test_additive_page_task_preserves_accepted_ask_in_worker_and_assembly(actual):
    from mozaiksai.core.workflow.task_batches import _normalize_owned_page_files_from_plan

    page = _editor()
    page["sections"] = [{"id": "heading", "primitive": "PageHeader", "config": {"title": "Entries"}}]
    page["meta"] = {"ask_context": actual}
    original = [{"module": "content", "action": "count", "params": {"period": "week"}, "label": "Weekly"}]
    task = _task("editor")
    plan = {"pages": [{**_plan(page), "retained_ask_context": original}], "build_tasks": [task]}
    files = [{"filename": "ui/pages/editor.yaml", "content": yaml.safe_dump(page)}]
    detached = {"app_build_plan": {"pages": [_plan(page)]}}
    with pytest.raises(ValueError, match="preserve the accepted meta.ask_context"):
        _normalize_owned_page_files_from_plan(files, task=task, base_context=detached, plan_context={"app_build_plan": plan})
    with pytest.raises(ValueError, match="preserve the accepted meta.ask_context"):
        _apply_planned_page_contracts(files, plan)
    page["meta"]["ask_context"] = original
    files[0]["content"] = yaml.safe_dump(page)
    assert _normalize_owned_page_files_from_plan(files, task=task, base_context=detached, plan_context={"app_build_plan": plan})
    assert _apply_planned_page_contracts(files, plan)
    # An expressly planned coordinated page change may edit the Ask references.
    page.pop("meta")
    files[0]["content"] = yaml.safe_dump(page)
    assert _apply_planned_page_contracts(files, {**plan, "pages": [_plan(page)]})


@pytest.mark.asyncio
async def test_detached_worker_cannot_erase_writes_from_its_parent_plan():
    page = _editor()
    page["sections"] = [{"id": "heading", "primitive": "PageHeader", "config": {"title": "Entries"}}]
    task = _task("editor")
    task["context_variables"] = {"app_build_plan": {"pages": [_plan(page)]}}
    original = _plan(page, "archive_entry")
    context = {"app_build_plan": {"pages": [original]}, "app_task_batch_items": [task]}

    class Worker:
        async def ask(self, message, **kwargs):
            return SimpleNamespace(body=json.dumps({"agent_message": "Prepared the page.", "manifest": None,
                                                    "pages": [page], "custom_route_bundle": None,
                                                    "theme_config_patch": None, "shell_config": None, "asset_manifest": None}))

    with pytest.raises(RuntimeError, match="missing reachable write controls for content/archive_entry"):
        await execute_task_batches_for_trigger(
            workflow_name="AppGenerator", trigger_agent="AppPlanAgent", batches_config=_batch_config(),
            agents={"WorkerAgent": Worker()}, context_variables=context, fresh_agents_per_task=False,
        )
    assert context["app_task_batch_status"] == "failed"
    assert "editor" not in context["app_task_batch_results"]

@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("binding", ["{form.title}", "update-{ values.title }", "{form}", "{values}"])
def test_modal_footer_cannot_submit_values_from_a_form(nested, binding):
    page = _editor()
    modal = page["sections"][1]
    modal["config"]["children"] = modal["config"]["children"] if nested else []
    modal["config"]["actions"] = [{**_write("update_entry"), "payload": {"title": binding}}]
    assert "content/update_entry" not in reachable_page_action_keys([page])
    with pytest.raises(ValueError, match="uses form values outside a Form submit_action"):
        _validate(page, _plan(page, "update_entry"))


def test_form_submit_can_use_its_values_and_footer_can_confirm_selected_record():
    page = _editor()
    modal = page["sections"][1]
    form = modal["config"]["children"][0]
    form["config"]["initial_values_key"] = "selected_row"
    form["config"]["submit_action"] = {**_write("update_entry"), "payload": {
        "entry_id": "{selected_row.entry_id}", "title": "{form.title}",
    }}
    modal["config"]["actions"] = [{**_write("archive_entry", "delete"), "payload": {
        "entry_id": "{selected_row.entry_id}", "confirm": True,
    }}]
    _validate(page, _plan(page, "update_entry", "archive_entry"))


def test_even_a_separate_valid_form_cannot_rescue_a_broken_footer_binding():
    page = _editor()
    modal = page["sections"][1]
    modal["config"]["actions"] = [{**_write("create_entry"), "payload": {"title": "{form.title}"}}]
    with pytest.raises(ValueError, match="uses form values outside a Form submit_action"):
        _validate(page, _plan(page, "create_entry"))
