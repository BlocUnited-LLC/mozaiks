"""A read that takes page inputs accepts the whole query a generated table sends.

Run 35 (2026-12-05, mozaiks#1198) declared reservation_manager/list_my_reservations
with page and page_size but no search. Page review then required a server-paged
table, and a server-paged table always sends search, so the page task had no
binding left. It failed four times and the build ended. The module contract task
owns the action, so the contract is refused there, where it can still be fixed.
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


def _with_paged_read(inputs):
    candidate = _candidate()
    candidate["module_contract"]["module_yaml"]["actions"].append({
        "id": "list_my_reservations", "handler_method": "list_my_reservations", "api_surface": None,
        "permissions": None, "emits": [], "ask_context_safe": False,
        "input_schema": _typed(inputs, set()),
        "output_schema": _typed({"total": "integer"}, {"total"}),
    })
    return candidate


@pytest.mark.parametrize("inputs, missing", [
    ({"page": "integer", "page_size": "integer"}, ["search (string)"]),
    ({"page": "integer"}, ["page_size (integer)", "search (string)"]),
    ({"page": "integer", "page_size": "integer", "search": "integer"}, ["search (string)"]),
])
def test_the_contract_task_refuses_a_paged_read_no_table_can_call(inputs, missing):
    with pytest.raises(ValueError) as refused:
        close_module_actions(_with_paged_read(inputs), **_arguments())

    message = str(refused.value)
    assert "borrowing/list_my_reservations: a read that takes page inputs is a paged read" in message
    assert f"Declare {', '.join(missing)} in input_schema.properties" in message


def test_a_paged_read_with_the_table_query_closes():
    closed = close_module_actions(
        _with_paged_read({"page": "integer", "page_size": "integer", "search": "string"}), **_arguments(),
    )

    assert "list_my_reservations" in _actions(closed)
    # Code-built list reads already take the whole query.
    assert paged_read_query_error(_actions(closed)["list_borrow_requests"]) is None


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {"status": {"type": "string"}}},
    {"type": "object", "properties": [{"name": "borrow_request_id", "type": "string"}]},
    {},
])
def test_reads_without_page_inputs_are_not_paged_reads(schema):
    assert paged_read_query_error({"id": "get_summary", "input_schema": schema}) is None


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
        assert paged_read_query_error(action) is not None
        assert page_query_binding_errors(page, {"reservation_manager/list_my_reservations": action}), omitted
