"""A paged list read accepts the whole query a server-paged table sends.

Run 35 (2026-12-05, mozaiks#1198) declared reservation_manager/list_my_reservations
with integer page and page_size and a rows/total response, but no search. Page
review then required a server-paged table, a server-paged table always sends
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
)
from tests.test_authored_role_write_contracts import _actions, _arguments, _candidate, _typed

ROWS_AND_TOTAL = {"rows": "array", "total": "integer"}


def _with_read(inputs, outputs=ROWS_AND_TOTAL, api_surface=None):
    candidate = _candidate()
    candidate["module_contract"]["module_yaml"]["actions"].append({
        "id": "list_my_reservations", "handler_method": "list_my_reservations", "api_surface": api_surface,
        "permissions": None, "emits": [], "ask_context_safe": False,
        "input_schema": _typed(inputs, set()),
        "output_schema": _typed(outputs, set(outputs)),
    })
    return candidate


@pytest.mark.parametrize("inputs", [
    {"page": "integer", "page_size": "integer"},
    {"page": "integer", "page_size": "integer", "search": "integer"},
])
def test_the_contract_task_refuses_a_paged_list_read_no_table_can_call(inputs):
    with pytest.raises(ValueError) as refused:
        close_module_actions(_with_read(inputs), **_arguments())

    message = str(refused.value)
    assert "borrowing/list_my_reservations: it takes integer page and page_size" in message
    assert "Declare search (string) in input_schema.properties" in message


def test_a_paged_list_read_with_the_table_query_closes():
    closed = close_module_actions(
        _with_read({"page": "integer", "page_size": "integer", "search": "string"}), **_arguments(),
    )

    assert "list_my_reservations" in _actions(closed)
    # Code-built list reads already take the whole query.
    assert paged_read_query_error(_actions(closed)["list_borrow_requests"]) is None


@pytest.mark.parametrize("inputs, outputs, api_surface", [
    # No table can bind an internal action, so it owes no table query.
    ({"page": "integer", "page_size": "integer"}, ROWS_AND_TOTAL, "internal"),
    ({"page": "integer", "page_size": "integer"}, ROWS_AND_TOTAL, "admin_internal"),
    # A page number alone, as for a document page, is not a paged list.
    ({"page": "integer"}, ROWS_AND_TOTAL, None),
    # Without a row array beside an integer total, no table must page it on the server.
    ({"page": "integer", "page_size": "integer"}, {"rows": "array"}, None),
    ({"page": "integer", "page_size": "integer"}, {"total": "integer"}, None),
])
def test_reads_without_a_table_paging_obligation_close(inputs, outputs, api_surface):
    closed = close_module_actions(_with_read(inputs, outputs, api_surface), **_arguments())

    assert "list_my_reservations" in _actions(closed)


def test_json_schema_envelopes_are_read_too():
    rows = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
    action = {
        "input_schema": {"type": "object", "properties": {"page": {"type": "integer"}, "page_size": {"type": "integer"}}},
        "output_schema": {"type": "object", "properties": {"data": {"type": "object", "properties": {
            "items": rows, "total": {"type": "integer"}}}}},
    }
    assert paged_read_query_error(action) is not None
    action["input_schema"]["properties"]["search"] = {"type": "string"}
    assert paged_read_query_error(action) is None


def test_the_table_rule_and_the_contract_rule_share_one_query():
    # A server-paged table refuses an action missing any of these inputs.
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
        assert page_query_binding_errors(page, {"reservation_manager/list_my_reservations": action}), omitted
        # The contract rule refuses the same action unless page inputs are absent (then it is no paged read).
        assert (paged_read_query_error(action) is not None) == (omitted == "search"), omitted
