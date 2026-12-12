"""Assembly closes each module with the smoke fixtures its contract task authored.

Live tool-lending run 43 (mozaiks#1198, 2026-12-06): the loan_tracker contract
task declared get_loans with a required loan_id input and a fixture binding it
to the observed record, and passed task admission. Assembly rebuilt the module
contract from its files without contracts/fixtures.yaml, so the same read
looked unbound, assembly refused it with "does not admit the observer default",
and an assembly failure has no repair round.
"""
from __future__ import annotations

from copy import deepcopy

import pytest
import yaml

from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    close_module_actions,
    materialize_module_actions,
)
from tests.test_generated_role_grants import _arguments, _closed

FIXTURES = "modules/task_management/contracts/fixtures.yaml"


def _get_with_a_record_fixture():
    payload = _closed()
    action = next(item for item in payload["module_contract"]["module_yaml"]["actions"] if item["id"] == "get_tasks")
    action["input_schema"] = {"type": "object", "properties": {"lookup": {"type": "string"}},
                              "required": ["lookup"], "additionalProperties": False}
    fixture = {"action": "get_tasks", "roles": [], "setup": [],
               "params": [{"field": "lookup", "source": "record", "record_field": "task_id"}]}
    payload["module_contract"]["fixtures_yaml"] = {
        "schema_version": "mozaiks.module_smoke_fixtures.v1", "fixtures": [fixture],
    }
    return payload


def test_assembly_admits_a_read_its_authored_fixture_binds():
    closed = close_module_actions(_get_with_a_record_fixture(), **_arguments())
    files = extract_code_file_map_from_payload(closed)
    assert FIXTURES in files
    before = deepcopy(files)
    assert materialize_module_actions(files, **_arguments()) == {}
    assert files == before


def test_assembly_still_refuses_the_read_when_no_fixture_binds_it():
    closed = close_module_actions(_get_with_a_record_fixture(), **_arguments())
    files = extract_code_file_map_from_payload(closed)
    del files[FIXTURES]
    with pytest.raises(ValueError, match="'get_tasks' does not admit the observer default"):
        materialize_module_actions(files, **_arguments())


def test_assembly_refuses_a_fixture_that_binds_a_field_the_record_does_not_declare():
    closed = close_module_actions(_get_with_a_record_fixture(), **_arguments())
    files = extract_code_file_map_from_payload(closed)
    fixtures = yaml.safe_load(files[FIXTURES])
    fixtures["fixtures"][0]["params"][0]["record_field"] = "nonexistent"
    files[FIXTURES] = yaml.safe_dump(fixtures)
    with pytest.raises(ValueError):
        materialize_module_actions(files, **_arguments())
