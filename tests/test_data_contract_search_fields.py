"""A data-contract collection can name the fields its list search matches.

Live run 26 (2026-12-04) refined a notes app to "filter notes by title". The
constructed list read searched every string field, and the contract had no way
to say otherwise, so a note whose body held the query stayed in the results.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from mozaiksai.core.workflow.generator_support.data_contract_fields import (
    DataContractFieldError,
    validate_collection_fields,
)
from mozaiksai.core.workflow.generator_support.module_read_actions import (
    materialize_module_read_implementations,
)
from tests.test_appgenerator_module_read_actions import BACKEND, _closed, _contract, _output, _plan

ROOT = Path(__file__).resolve().parents[1]


def _notes(search_fields):
    return {
        "name": "notes", "entity": "Note", "scope": "app", "tenancy": "app_wide", "owner_field": None,
        "fields": [
            {"name": "note_id", "type": "string", "required": True},
            {"name": "title", "type": "string", "required": True},
            {"name": "body", "type": "string", "required": True},
            {"name": "pinned", "type": "boolean", "required": False},
        ],
        "search_fields": search_fields,
    }


@pytest.mark.parametrize("search_fields", [None, ["title"], ["title", "body"]])
def test_declared_string_fields_or_null_are_accepted(search_fields):
    validate_collection_fields(_notes(search_fields), "data_contract.notes")


@pytest.mark.parametrize("search_fields", [[], ["title", "title"], ["summary"], ["pinned"], "title"])
def test_search_fields_must_name_distinct_declared_string_fields(search_fields):
    with pytest.raises(DataContractFieldError) as error:
        validate_collection_fields(_notes(search_fields), "data_contract.notes")
    assert "must list distinct declared string fields, or be null to search every string field" in str(error.value)
    assert "valid choices=['note_id', 'title', 'body']" in str(error.value)


@pytest.mark.parametrize(("search_fields", "expected"), [
    (None, ["id", "title", "owner_id"]),
    (["title"], ["title"]),
])
def test_the_constructed_list_searches_the_declared_fields(search_fields, expected):
    contract = _contract()
    contract["surfaces"][0]["collections"][0]["search_fields"] = search_fields
    output = _output()
    output["module_contract"]["module_yaml"]["actions"] = []
    files = extract_code_file_map_from_payload(_closed(output, contract))
    files.update(materialize_module_read_implementations(files, app_build_plan=_plan(), data_contract=contract))
    assert f"search_fields = {expected!r}" in files[f"{BACKEND}/repo.py"]


def test_designdocs_declares_search_fields_and_the_classifier_routes_search_scope_to_design():
    models = yaml.safe_load((ROOT / "factory_app/workflows/DesignDocs/structured_outputs.yaml").read_text(encoding="utf-8"))
    field = models["models"]["DataContractCollection"]["fields"]["search_fields"]
    assert field["type"] == "optional_list" and field["items"] == "str"
    classifier = (ROOT / "factory_app/refinement_harness/prompts/change_classifier_system.yaml").read_text(encoding="utf-8")
    assert "which stored fields a search, filter or" in classifier and "classify it as design" in classifier
