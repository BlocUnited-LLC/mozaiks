"""A collection's search_by must find one record; DesignDocs save clears one that can repeat.

Live run 40 (mozaiks#1198, 2026-12-05) designed a tool-lending app whose
``tools`` collection declared ``search_by: name``. Names repeat, the authored
get looked tools up by ``tool_id``, runtime smoke probed the get by name, and
no repair could reconcile the two. Canonical get and smoke both read one
record by search_by, so it must be the generated record key or a field a
unique index keys alone within the scope every read already carries (the app,
and an owned collection's owner). Null is always correct, so the save clears
any other value and records the change instead of sending the design back.
"""
from __future__ import annotations

import logging
from copy import deepcopy

import pytest
import yaml

from mozaiksai.core.workflow.generator_support.data_contract_fields import normalize_search_by
from tests.test_appgenerator_module_write_actions import MODULE, _collection, _contract, _field

PATH = "data_contract collection 'tasks'"


def _unique(*fields):
    return {"keys": [{"field": field, "order": 1} for field in fields], "unique": True, "name": None}


def _tasks(tenancy="per_user", *, search_by, indexes=(), write_mode="module_action", **extra):
    collection = _collection(tenancy, search_by=search_by, indexes=list(indexes), write_mode=write_mode)
    collection["fields"].append(_field("app_id"))
    collection.update(extra)
    return collection


@pytest.mark.parametrize("collection", [
    _tasks(search_by=None),
    _tasks(search_by="task_id"),
    _tasks("app_wide", search_by="title", indexes=[_unique("title")]),
    _tasks("app_wide", search_by="title", indexes=[_unique("app_id", "title")]),
    _tasks(search_by="title", indexes=[_unique("user_id", "title")]),
    _tasks(search_by="title", indexes=[_unique("title")]),
    _tasks(search_by="user_id", indexes=[_unique("user_id")]),
    _tasks(search_by="user_id", indexes=[_unique("app_id", "user_id")]),
    _tasks("per_workspace", search_by="title", indexes=[_unique("workspace_id", "title")]),
], ids=[
    "null", "generated_record_key", "unique_field", "unique_within_the_app", "unique_per_owner",
    "unique_field_the_owner_index_will_scope", "one_record_per_owner", "one_record_per_owner_in_the_app",
    "unique_per_workspace",
])
def test_a_search_by_that_finds_one_record_is_kept(collection):
    expected = deepcopy(collection)
    assert normalize_search_by(collection, PATH) == []
    assert collection == expected


@pytest.mark.parametrize("collection, record_key, reason", [
    (_tasks("app_wide", search_by="title"), "task_id", "is not unique: no unique index keys it alone"),
    (_tasks(search_by="title", indexes=[{**_unique("title"), "unique": None}]), "task_id", "is not unique"),
    (_tasks(search_by="title", indexes=[_unique("title", "priority")]), "task_id", "is not unique"),
    (_tasks(search_by="title", indexes=[_unique("user_id", "title")], read_grant="verified_teammate"),
     "task_id", "is not unique"),
    (_tasks(search_by="user_id"), "task_id", "is the owner field and no unique index keeps it to one record per owner"),
    (_tasks(search_by="user_id", indexes=[_unique("user_id", "title")]), "task_id", "is the owner field"),
    (_tasks(search_by="title", write_mode="workflow_write"), "_id", "is not unique"),
], ids=[
    "run_40_name", "index_not_unique", "unique_only_with_another_key", "read_grant_widens_past_the_owner",
    "owner_field", "owner_field_with_several_records_each", "workflow_written_falls_back_to_mongo_id",
])
def test_a_search_by_that_can_repeat_is_cleared_with_a_recorded_reason(collection, record_key, reason):
    messages = normalize_search_by(collection, PATH)
    assert collection["search_by"] is None
    assert len(messages) == 1
    assert messages[0].startswith(f"{PATH}: search_by ")
    assert reason in messages[0]
    assert messages[0].endswith(f"-> null (get reads look records up by {record_key!r})")


def test_designdocs_save_records_the_cleared_search_by_with_the_field_normalizations(caplog):
    from factory_app.workflows.DesignDocs.tools.save_design_doc import _validate_design_collections

    surface_map = {"surfaces": [{"surface_id": MODULE, "surface_kind": "module", "primary_entities": ["Task"],
                                 "owned_mutations": [], "custom_reads": []}]}
    contract = _contract("app_wide", search_by="title")
    contract["shared_collections"] = []
    with caplog.at_level(logging.WARNING):
        normalizations = _validate_design_collections(contract, surface_map)
    assert contract["surfaces"][0]["collections"][0]["search_by"] is None
    cleared = [message for message in normalizations if "search_by 'title'" in message]
    assert len(cleared) == 1 and cleared[0].endswith("-> null (get reads look records up by 'task_id')")
    assert any(
        "DATA_CONTRACT_FIELD_NORMALIZED" in record.getMessage() and "search_by 'title'" in record.getMessage()
        for record in caplog.records
    )


def test_the_appgenerator_compiler_does_not_rewrite_an_accepted_search_by():
    """An accepted design keeps compiling as saved; only DesignDocs save normalizes."""
    from mozaiksai.core.workflow.generator_support import module_write_actions

    collection = _tasks("app_wide", search_by="title")
    assert module_write_actions.collection_record_shape(MODULE, collection)["search_by"] == "title"


def test_designdocs_guidance_states_the_rule_and_no_longer_invites_a_repeating_key():
    prompt = open("factory_app/workflows/DesignDocs/agents.yaml", encoding="utf-8").read()
    assert "may be a user-entered natural key such as `title`" not in prompt
    assert "must identify exactly one record" in prompt
    outputs = yaml.safe_load(open("factory_app/workflows/DesignDocs/structured_outputs.yaml", encoding="utf-8"))
    description = outputs["models"]["DataContractCollection"]["fields"]["search_by"]["description"]
    assert "must identify one record" in description and "Save clears any other value to null" in description


def test_a_collection_without_a_nameable_record_key_is_left_to_the_canonical_write_checks():
    """The normalization adds no refusal; a recorded design's own judgment still reports first."""
    collection = _tasks("app_wide", search_by="title", entity="Borrow Request")
    expected = deepcopy(collection)
    assert normalize_search_by(collection, PATH) == []
    assert collection == expected
