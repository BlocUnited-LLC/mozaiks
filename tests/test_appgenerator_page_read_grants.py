"""Compile functional native sharing controls only at reviewed placements."""

import json
from copy import deepcopy

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.assemble_app_tasks import (
    _apply_planned_page_contracts,
)
from factory_app.workflows.AppGenerator.tools.task_integrity import planned_artifact_diagnostics
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    access_policy_sha256,
    collection_read_grants,
    reviewed_page_read_grants,
)
from mozaiksai.core.workflow.generator_support.page_action_bindings import validate_page_read_grants
from mozaiksai.core.workflow.generator_support.page_plan_utils import compile_page_data_sources
from mozaiksai.core.workflow.task_batches import _normalize_owned_page_files_from_plan
from tests.factory_context import factory_context
from tests.test_appgenerator_page_binding_construction import (
    _data_contract,
    _module_yaml,
    _surface_map,
    _table,
)

MODULE = "task_management"
GRANT = "grant_task_read"
REVOKE = "revoke_task_read"


def _placement(name, *, shorthand=False):
    source = {"module_id": MODULE, "action_id": name}
    hint = {"data_source": source} if shorthand else {"actions": [{"action_type": "submit", "data_source": source}]}
    return {"primitive": "ActionButton", "config_hint": json.dumps(hint)}


def _context(*controls, roles=None, policy=None):
    contract = _data_contract()
    contract["surfaces"][0]["collections"][0]["read_grant"] = "verified_teammate"
    pages = [{"name": name, "route": "/" + name.lower(), "roles": (roles or {}).get(name),
              "ui_surface": "declarative_page", "sections": sections} for name, sections in controls]
    policy = policy or {"roles": [], "grants": []}
    experience = {"pages": pages}
    summary = {"surface_map": _surface_map([GRANT, REVOKE]), "data_contract": contract, "experience_spec": experience,
               "access_policy": policy, "access_policy_review": {
                   "review_id": "receipt", "status": "approved", "reviewed_by": "owner", "build_id": "build-test",
                   "target_app_id": "generated-app", "policy_sha256": access_policy_sha256(
                       policy, experience, read_grants=collection_read_grants(contract))}}
    return factory_context({"data_contract": contract, "design_surface_map": summary["surface_map"], "design_docs_build_artifact": {
        "source_workflow": "DesignDocs", "app_id": "generated-app", "build_family": "design_docs",
        "build_key": "design_docs", "lifecycle_status": "current",
        "commit_metadata": {"author_user_id": "owner", "metadata": {"summary_payload": summary}}}})


def _keys(name):
    return f"{MODULE}/{name}"


def test_read_grants_require_bound_approval_and_exact_control_placement():
    ctx = _context(("Tasks", [_placement(GRANT, shorthand=True)]))
    assert set(reviewed_page_read_grants(ctx).by_route["/tasks"]) == {_keys(GRANT), _keys(REVOKE)}
    ctx["design_docs_build_artifact"]["commit_metadata"]["author_user_id"] = "other"
    with pytest.raises(ValueError, match="owner approval"):
        reviewed_page_read_grants(ctx)
    assert not reviewed_page_read_grants(_context(("Tasks", [{"primitive": "ActionButton", "config_hint": "share and revoke"}]))).by_route


def test_separate_placements_and_ambiguous_controls_do_not_add_inferred_actions():
    scope = reviewed_page_read_grants(_context(("Tasks", [_placement(GRANT)]), ("Dashboard", [_placement(REVOKE)])))
    assert {route: set(targets) for route, targets in scope.by_route.items()} == {"/tasks": {_keys(GRANT)}, "/dashboard": {_keys(REVOKE)}}
    duplicate = _context(("Tasks", [_placement(GRANT), _placement(GRANT)]))
    assert set(reviewed_page_read_grants(duplicate).by_route["/tasks"]) == {_keys(GRANT)}
    with pytest.raises(ValueError, match="page ownership or roles"):
        reviewed_page_read_grants(_context(("Unrelated", [_placement(GRANT)])))


def test_role_restricted_revoke_is_not_added_to_unrestricted_page():
    policy = {"roles": [{"role_id": "manager", "label": "Manager", "description": "Managers."}],
              "grants": [{"role_id": "manager", "collection": "tasks", "actions": ["create_task", "update_task", "delete_task", REVOKE]}]}
    scope = reviewed_page_read_grants(_context(("Tasks", [_placement(GRANT)]), policy=policy))
    assert set(scope.by_route["/tasks"]) == {_keys(GRANT)}
    with pytest.raises(ValueError, match="page ownership or roles"):
        reviewed_page_read_grants(_context(("Tasks", [_placement(REVOKE)]), policy=policy))
    chosen = reviewed_page_read_grants(_context(("Tasks", [_placement(GRANT)]), policy=policy, roles={"Tasks": ["manager"]}))
    assert set(chosen.by_route["/tasks"]) == {_keys(GRANT), _keys(REVOKE)}


def _inputs():
    ctx = _context(("Tasks", [_placement(GRANT)]))
    scope = reviewed_page_read_grants(ctx)
    actions = {a["id"]: a for a in yaml.safe_load(_module_yaml())["actions"]}
    for action in scope.by_route["/tasks"].values():
        declaration = {}
        action.close_declaration(declaration)
        actions[action.name] = declaration
    return scope, {MODULE: actions}


def _compile(page, scope, modules):
    return compile_page_data_sources(page, modules, read_grants=scope)


def test_selected_form_and_revoke_replace_only_broken_button_and_are_idempotent():
    scope, modules = _inputs()
    unaffected = {"id": "help", "action_type": "link", "href": "/help", "label": "Help"}
    broken = {"id": "broken", "action_type": "submit", "href": "/api/modules/" + _keys(GRANT),
              "requires_selection": True, "payload": {"task_id": "{selected_row.task_id}", "reader_user_id": ""}}
    bar = {"id": "buttons", "primitive": "ActionButton", "config": {"actions": [unaffected, broken]}}
    table = _table(selection="none")
    page = {"name": "tasks", "route": "/tasks", "sections": [table, bar]}
    _compile(page, scope, modules)
    assert bar["config"]["actions"] == [unaffected]
    assert table["config"]["selection"] == "single"
    grant, revoke = table["config"]["actions"]
    assert grant["requires_selection"] and grant["event_type"] == "ui.modal.open"
    assert revoke["requires_selection"] and revoke["payload"] == {"task_id": "{selected_row.task_id}"}
    form = page["sections"][-1]["config"]["children"][0]["config"]
    assert [(f["name"], f["required"]) for f in form["fields"]] == [("reader_user_id", True)]
    assert form["submit_action"]["payload"] == [
        {"key": "task_id", "value": "{selected_row.task_id}"}, {"key": "reader_user_id", "value": "{form.reader_user_id}"}]
    validate_page_read_grants(page, "/tasks", scope, "tasks")
    previous = deepcopy(page)
    _compile(page, scope, modules)
    assert page == previous


def test_reuses_authored_revoke_confirmation_and_distinct_grant_form():
    scope, modules = _inputs()
    table = _table()
    page = {"name": "tasks", "route": "/tasks", "sections": [table]}
    _compile(page, scope, modules)
    share, revoke = table["config"]["actions"]
    table["config"]["actions"] = [share, {
        "id": "confirm-revocation", "action_type": "event", "event_type": "ui.modal.open",
        "payload": {"modal_id": "confirm-access"}, "requires_selection": True,
    }]
    page["sections"].append({"id": "confirm-access", "primitive": "Modal", "config": {
        "title": "Revoke access?", "actions": [dict(revoke, requires_selection=False)]}})
    validate_page_read_grants(page, "/tasks", scope, "tasks")
    previous = deepcopy(page)
    _compile(page, scope, modules)
    assert page == previous


@pytest.mark.parametrize("issue", ["hidden", "duplicate", "record_key", "internal", "multi", "gate"])
def test_refuse_hidden_ambiguous_or_unusable_record_sharing(issue):
    scope, modules = _inputs()
    table = _table()
    page = {"name": "tasks", "route": "/tasks", "sections": [table]}
    if issue == "hidden":
        page["sections"] = [{"id": "create", "primitive": "Modal", "config": {"children": [table]}}]
    if issue == "duplicate":
        page["sections"].append(deepcopy(table))
    if issue == "record_key":
        del modules[MODULE]["list_tasks"]["output_schema"]["properties"]["items"]["items"]["properties"]["task_id"]
    if issue == "internal":
        modules[MODULE][GRANT]["api_surface"] = "internal"
    if issue == "multi":
        table["config"]["selection"] = "multiple"
    if issue == "gate":
        modules[MODULE][REVOKE]["entitlement_gate"] = "special"
    with pytest.raises(ValueError, match="sharing"):
        _compile(page, scope, modules)

@pytest.mark.parametrize("restricted", [True, False], ids=["unplaced-role-restricted-revoke", "no-controls-reviewed"])
@pytest.mark.parametrize("name", ["Tasks", "Dashboard"])
def test_prohibited_native_action_is_rejected_in_worker_assembly_and_export(restricted, name):
    controls = [_placement(GRANT)] if restricted else []
    policy = {"roles": [{"role_id": "manager", "label": "Manager", "description": "Managers."}], "grants": [
        {"role_id": "manager", "collection": "tasks", "actions": ["create_task", "update_task", "delete_task", REVOKE]}]}
    ctx = _context(("Tasks", controls), ("Dashboard", []), policy=policy if restricted else None)
    scope = reviewed_page_read_grants(ctx)
    route = "/" + name.lower()
    assert scope.known_actions == {_keys(GRANT), _keys(REVOKE)}
    assert _keys(REVOKE) not in scope.by_route.get(route, {})
    _, modules = _inputs()
    path = f"ui/pages/{name.lower()}.yaml"
    page = {"schema_version": "mozaiks.app_page.v1", "name": name.lower(), "title": name,
            "route": route, "layout": "grid", "page_type": "analytics_dashboard", "shell_mode": "standard",
            "sections": [_table([{"id": "custom", "label": "Revoke access", "action_type": "submit",
                       "requires_selection": True, "href": "/api/modules/" + _keys(REVOKE),
                       "payload": {"task_id": "{selected_row.task_id}"}}])]}
    table = page["sections"][0]["config"]
    del table["data_source"]
    table["api_endpoint"] = "/api/modules/task_management/list_tasks"
    content = yaml.safe_dump(page)
    task = {"task_id": "page", "task_type": "page_bundle", "initial_agent": "AppSchemaAgent", "owned_paths": [path]}
    plan = {"pages": [{"name": name, "route": route, "required_write_actions": []}], "build_tasks": [task]}
    ctx.update({"app_build_plan": plan, "generated_files": {"modules/task_management/module.yaml": _module_yaml(
        [modules[MODULE][GRANT], modules[MODULE][REVOKE]])}})
    rows = [{"filename": path, "content": content}]
    assembly_rows = rows + [{"filename": path, "content": source} for path, source in ctx["generated_files"].items()]
    match = "revoke_task_read is not reviewed on route"
    with pytest.raises(ValueError, match=match):
        _normalize_owned_page_files_from_plan(rows, task=task, base_context=ctx, reject_api_endpoints=False)
    with pytest.raises(ValueError, match=match):
        _apply_planned_page_contracts(assembly_rows, plan, context_variables=ctx)
    diagnostics = planned_artifact_diagnostics(ctx, {"app.json": "{}", path: content})
    assert any(row["code"] == "PLANNED_PAGE_WRITE_UNSATISFIED" and match in str(row) for row in diagnostics)

@pytest.mark.parametrize("alternate", ["unrelated", "empty", "ungated", "same", "nested-unrelated", "nested-same"])
def test_all_opener_paths_into_sharing_form_use_a_selected_row_of_its_own_collection(alternate):
    scope, modules = _inputs()
    table = _table()
    page = {"name": "tasks", "route": "/tasks", "sections": [table]}
    _compile(page, scope, modules)
    opener = deepcopy(table["config"]["actions"][0])
    second = deepcopy(table)
    second["id"] = "second"
    second["config"]["actions"] = [opener]
    if "unrelated" in alternate:
        second["config"]["api_endpoint"] = "/api/modules/comments/list_comments"
    elif alternate == "empty":
        second = {"id": "menu", "primitive": "ActionButton", "config": {"actions": [opener]}}
    elif alternate == "ungated":
        opener["requires_selection"] = False
    if alternate.startswith("nested"):
        bridge = {"id": "bridge", "primitive": "Modal", "config": {"actions": [deepcopy(opener)]}}
        page["sections"].append(bridge)
        opener["payload"] = {"modal_id": "bridge"}
    page["sections"].append(second)
    if alternate in {"same", "nested-same"}:
        validate_page_read_grants(page, "/tasks", scope, "tasks")
        previous = deepcopy(page)
        _compile(page, scope, modules)
        assert page == previous
    else:
        with pytest.raises(ValueError, match="grant_task_read requires a reachable control"):
            validate_page_read_grants(page, "/tasks", scope, "tasks")

def test_paid_sharing_action_keeps_reviewed_gate_and_requires_explicit_placement():
    feature = f"module.{MODULE}.{REVOKE}"
    gate = "feature." + feature
    subscription = {"contract_required": True, "selected_features_by_plan": {"free": [], "paid": [feature]},
                    "subscription_config_file": {"plans": [{"plan_id": "free", "capabilities": []},
                                                            {"plan_id": "paid", "capabilities": [gate]}]},
                    "module_contract_updates": [{"module_id": MODULE, "action_id": REVOKE, "entitlement_gate": gate}]}
    ctx = _context(("Tasks", [_placement(GRANT)]))
    ctx["subscription_contract"] = subscription
    assert set(reviewed_page_read_grants(ctx).by_route["/tasks"]) == {_keys(GRANT)}
    ctx = _context(("Tasks", [_placement(GRANT), _placement(REVOKE)]))
    ctx["subscription_contract"] = subscription
    scope = reviewed_page_read_grants(ctx)
    assert scope.entitlement_gates == {_keys(REVOKE): gate}
    _, modules = _inputs()
    modules[MODULE][REVOKE]["entitlement_gate"] = gate
    page = {"name": "tasks", "route": "/tasks", "sections": [_table()]}
    _compile(page, scope, modules)
    assert modules[MODULE][REVOKE]["entitlement_gate"] == gate
    assert {action["label"] for action in page["sections"][0]["config"]["actions"]} == {"Share", "Revoke access"}
    stale_modules = deepcopy(modules)
    stale_modules[MODULE][REVOKE]["entitlement_gate"] = None
    with pytest.raises(ValueError, match="reviewed sharing control"):
        _compile(page, scope, stale_modules)
