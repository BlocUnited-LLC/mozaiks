"""A paged list read the plan shows in a table accepts the whole query that table sends.

Run 35 (2026-12-05, mozaiks#1198) planned "My Reservations" as a DataTable over
reservation_manager/list_my_reservations. The module contract task declared that
read with integer page and page_size and a rows/total response, but no search.
Page review then required a server-paged table, a server-paged table always sends
search, and the page task had no binding left. It failed four times and the build
ended. The module contract task owns the action, so the contract is refused there,
where it can still be fixed.
"""
from __future__ import annotations

import pytest

from mozaiksai.core.workflow.generator_support.module_write_actions import close_module_actions
from mozaiksai.core.workflow.generator_support.page_data_bindings import (
    TABLE_QUERY_INPUTS,
    page_query_binding_errors,
    paged_read_query_error,
    planned_table_bindings,
)
from tests.test_authored_role_write_contracts import (
    MODULE,
    _actions,
    _arguments,
    _candidate,
    _typed,
)

ROWS_AND_TOTAL = {"rows": "array", "total": "integer"}
PAGED = {"page": "integer", "page_size": "integer"}


def _with_read(inputs, outputs=ROWS_AND_TOTAL, required=None, *, required_inputs=()):
    candidate = _candidate()
    candidate["module_contract"]["module_yaml"]["actions"].append({
        "id": "list_my_reservations", "handler_method": "list_my_reservations", "api_surface": None,
        "permissions": None, "emits": [], "ask_context_safe": False,
        "input_schema": _typed(inputs, set(required_inputs)),
        "output_schema": _typed(outputs, set(outputs) if required is None else required),
    })
    return candidate


def _planned(primitive="DataTable", action="list_my_reservations"):
    args = _arguments()
    args["app_build_plan"]["pages"] = [{"name": "My Reservations", "sections_hint": [
        {"primitive": "PageHeader", "data_source": None},
        {"primitive": primitive, "data_source": {"module_id": MODULE, "action_id": action}},
    ]}]
    return args


@pytest.mark.parametrize("primitive", ["DataTable", "ResourceTable"])
@pytest.mark.parametrize("inputs", [PAGED, {**PAGED, "search": "integer"}])
def test_the_contract_task_refuses_a_planned_table_read_no_table_can_call(primitive, inputs):
    with pytest.raises(ValueError) as refused:
        close_module_actions(_with_read(inputs), **_planned(primitive))

    message = str(refused.value)
    assert "borrowing/list_my_reservations: the approved plan shows it in a table" in message
    assert "Declare search (string) in input_schema.properties" in message


def test_a_planned_table_read_with_the_table_query_closes():
    closed = close_module_actions(_with_read({**PAGED, "search": "string"}), **_planned())

    assert "list_my_reservations" in _actions(closed)
    # Code-built list reads already take the whole query.
    assert paged_read_query_error(_actions(closed)["list_borrow_requests"]) is None


@pytest.mark.parametrize("primitive", ["DataTable", "ResourceTable"])
def test_required_filters_fail_at_the_owning_module_contract(primitive):
    inputs = {**PAGED, "search": "string", "status": "string", "category": "string"}
    candidate = _with_read(inputs, required_inputs=inputs)
    with pytest.raises(ValueError) as refused:
        close_module_actions(candidate, **_planned(primitive))

    message = str(refused.value)
    assert "borrowing/list_my_reservations:" in message
    assert "cannot supply required inputs: category, status" in message
    assert "Preserve approved filters and access restrictions" in message
    assert _actions(candidate)["list_my_reservations"]["input_schema"] == _typed(inputs, set(inputs))


@pytest.mark.parametrize("case", ["optional filter", "custom React page", "different action"])
def test_filter_contracts_the_table_does_not_constrain_are_preserved(case):
    inputs = {**PAGED, "search": "string", "category": "string"}
    required = set(inputs)
    args = _planned()
    if case == "optional filter":
        required.remove("category")
    elif case == "custom React page":
        args["app_build_plan"]["pages"][0]["ui_surface"] = "custom_react_page"
    else:
        args = _planned(action="list_borrow_requests")

    closed = close_module_actions(_with_read(inputs, required_inputs=required), **args)
    assert _actions(closed)["list_my_reservations"]["input_schema"] == _typed(inputs, required)


@pytest.mark.parametrize("case", [
    "no table in the plan",            # a workflow or tool consumer owes no table query
    "plan binds a Metric",             # a non-table section never pages on the server
    "table binds another action",
    "page number only",                # a document page number is not a paged list
    "total optional",                  # page review does not require server paging
    "no row array",
])
def test_reads_without_a_planned_server_paged_table_close(case):
    inputs, outputs, required, args = PAGED, ROWS_AND_TOTAL, None, _planned()
    if case == "no table in the plan":
        args = _arguments()
    elif case == "plan binds a Metric":
        args = _planned("Metric")
    elif case == "table binds another action":
        args = _planned(action="list_borrow_requests")
    elif case == "page number only":
        inputs = {"page": "integer"}
    elif case == "total optional":
        required = {"rows"}
    elif case == "no row array":
        outputs = {"total": "integer"}

    closed = close_module_actions(_with_read(inputs, outputs, required), **args)

    assert "list_my_reservations" in _actions(closed)


def test_planned_table_bindings_read_only_table_sections():
    plan = _planned()["app_build_plan"]
    plan["pages"].append({"name": "Stats", "sections_hint": [
        {"primitive": "Metric", "data_source": {"module_id": MODULE, "action_id": "summarize"}},
        {"primitive": "ResourceTable", "data_source": {"module_id": "other", "action_id": "list_items"}},
        {"primitive": "DataTable", "data_source": None},
    ]})

    assert planned_table_bindings(plan) == {(MODULE, "list_my_reservations"), ("other", "list_items")}
    assert planned_table_bindings({}) == frozenset()


def test_json_schema_envelopes_are_read_too():
    rows = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
    action = {
        "input_schema": {"type": "object", "properties": {"page": {"type": "integer"}, "page_size": {"type": "integer"}}},
        "output_schema": {"type": "object", "required": ["data"], "properties": {"data": {
            "type": "object", "required": ["items", "total"],
            "properties": {"items": rows, "total": {"type": "integer"}}}}},
    }
    assert paged_read_query_error(action) is not None
    action["output_schema"]["properties"]["data"]["required"] = ["items"]
    assert paged_read_query_error(action) is None  # an optional total does not oblige server paging
    action["output_schema"]["properties"]["data"]["required"] = ["items", "total"]
    action["input_schema"]["properties"]["search"] = {"type": "string"}
    assert paged_read_query_error(action) is None
    action["input_schema"]["properties"]["category"] = {"type": "string"}
    assert paged_read_query_error(action) is None
    action["input_schema"]["required"] = ["category", "owner_id"]
    # A JSON Schema can require owner_id even if it isn't in properties.
    assert "cannot supply required inputs: category, owner_id" in paged_read_query_error(action)


def test_the_table_rule_and_the_contract_rule_share_one_query():
    rows = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
    page = {"sections": [{"id": "reservations", "primitive": "DataTable", "config": {
        "data_source": {"module": "reservation_manager", "action": "list_my_reservations"},
        "pagination_mode": "server", "pagination": True, "page_size": 20, "data_key": "rows",
    }}]}
    for omitted, _ in TABLE_QUERY_INPUTS:
        properties = {name: {"type": kind} for name, kind in TABLE_QUERY_INPUTS if name != omitted}
        action = {
            "input_schema": {"type": "object", "properties": properties},
            "output_schema": {"type": "object", "required": ["rows", "total"],
                              "properties": {"rows": rows, "total": {"type": "integer"}}},
        }
        # A server-paged table refuses an action missing any of these inputs ...
        assert page_query_binding_errors(page, {"reservation_manager/list_my_reservations": action}), omitted
        # ... and the contract rule refuses the paged read that lacks only search.
        assert (paged_read_query_error(action) is not None) == (omitted == "search"), omitted
