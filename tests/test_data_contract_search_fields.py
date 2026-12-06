"""A data-contract collection can name the fields its list search matches.

Live run 26 (2026-12-04) refined a notes app to "filter notes by title". The
constructed list read searched every string field, and the contract had no way
to say otherwise, so a note whose body held the query stayed in the results.
"""
from __future__ import annotations

import importlib
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from mozaiksai.core.runtime.composition.module_context import ModuleContext
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from mozaiksai.core.workflow.generator_support.data_contract_fields import (
    DataContractFieldError,
    validate_collection_fields,
)
from mozaiksai.core.workflow.generator_support.module_policy import materialize_module_policies
from mozaiksai.core.workflow.generator_support.module_read_actions import (
    materialize_module_read_implementations,
)
from tests.test_appgenerator_module_read_actions import (
    BACKEND,
    MODULE,
    _closed,
    _contract,
    _output,
    _plan,
)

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


@pytest.mark.parametrize("search_fields", [
    [], ["title", "title"], ["summary"], ["pinned"], "title", [{}], [["title"]], [None],
])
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


class _Records:
    """The two operators the constructed list sends: $or of case-insensitive $regex."""

    def __init__(self, records):
        self.records = records

    @classmethod
    def _check(cls, filters):
        """Refuse the whole filter before matching, so no branch escapes by short-circuit."""
        for key, condition in filters.items():
            if key == "$or":
                if not isinstance(condition, list):
                    raise AssertionError(f"the constructed list sent an operator this proof does not model: {condition!r}")
                for branch in condition:
                    cls._check(branch)
            elif key.startswith("$") or not (
                isinstance(condition, dict) and set(condition) == {"$regex", "$options"} and condition["$options"] == "i"
            ):
                raise AssertionError(f"the constructed list sent an operator this proof does not model: {key!r}")

    @classmethod
    def _matches(cls, record, filters):
        for key, condition in filters.items():
            if key == "$or":
                if not any(cls._matches(record, branch) for branch in condition):
                    return False
            else:
                value = record.get(key)
                if not isinstance(value, str) or not re.search(condition["$regex"], value, re.IGNORECASE):
                    return False
        return True

    async def count(self, filters):
        self._check(filters)
        return sum(self._matches(record, filters) for record in self.records)

    async def aggregate(self, pipeline):
        assert set(pipeline[0]) == {"$match"}
        self._check(pipeline[0]["$match"])
        return [record for record in self.records if self._matches(record, pipeline[0]["$match"])]


@pytest.mark.parametrize("filters", [
    {"$or": [{"title": {"$regex": "milk", "$options": "i"}}, {"body": {"$eq": "milk and eggs"}}]},
    {"title": "Groceries"},
    {"$and": [{"title": {"$regex": "milk", "$options": "i"}}]},
    {"$or": [{"title": {"$regex": "milk", "$options": "i"}}, {"$comment": {"$regex": "milk", "$options": "i"}}]},
    {"$or": {"title": {"$regex": "milk", "$options": "i"}}},
])
@pytest.mark.asyncio
async def test_the_record_matcher_refuses_any_operator_it_does_not_model(filters):
    records = _Records([{"id": "a", "title": "milk", "body": "milk and eggs"}])
    with pytest.raises(AssertionError, match="does not model"):
        await records.count(filters)
    with pytest.raises(AssertionError, match="does not model"):
        await records.aggregate([{"$match": filters}])


@pytest.mark.parametrize(("search_fields", "expected"), [(None, ["a", "b"]), (["title"], ["a"])])
@pytest.mark.asyncio
async def test_a_body_only_match_is_left_out_when_search_covers_only_the_title(
    tmp_path, monkeypatch, search_fields, expected,
):
    contract = _contract()
    collection = contract["surfaces"][0]["collections"][0]
    collection["fields"].append({"name": "body", "type": "string", "required": True})
    collection["search_fields"] = search_fields
    output = _output()
    output["module_contract"]["module_yaml"]["actions"] = []
    files = extract_code_file_map_from_payload(_closed(output, contract))
    files.update(materialize_module_read_implementations(files, app_build_plan=_plan(), data_contract=contract))
    files.update(materialize_module_policies(files, contract))
    package_name = f"generated_search_fields_{'title' if search_fields else 'all'}"
    package = tmp_path / package_name
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    for path, source in files.items():
        if path.startswith(BACKEND):
            (package / Path(path).name).write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    handler = importlib.import_module(f"{package_name}.handler").TaskManagementHandler()
    records = _Records([
        {"id": "a", "title": "Groceries", "body": "milk and eggs", "owner_id": "owner"},
        {"id": "b", "title": "Ideas", "body": "buy groceries later", "owner_id": "owner"},
        {"id": "c", "title": "Travel", "body": "pack a bag", "owner_id": "owner"},
    ])
    ctx = ModuleContext(app_id="app", user_id="owner", workspace_id="workspace")
    ctx.persistence = SimpleNamespace(collection=lambda module, name: records if (module, name) == (MODULE, "tasks") else None)

    result = await handler.list_tasks(ctx, page=1, page_size=10, search="grocer")

    assert [item["id"] for item in result["items"]] == expected
    assert result["total"] == len(expected)


def test_designdocs_declares_search_fields_and_the_classifier_routes_search_scope_to_design():
    models = yaml.safe_load((ROOT / "factory_app/workflows/DesignDocs/structured_outputs.yaml").read_text(encoding="utf-8"))
    field = models["models"]["DataContractCollection"]["fields"]["search_fields"]
    assert field["type"] == "optional_list" and field["items"] == "str"
    classifier = (ROOT / "factory_app/refinement_harness/prompts/change_classifier_system.yaml").read_text(encoding="utf-8")
    assert "which stored fields a search, filter or" in classifier and "classify it as design" in classifier
