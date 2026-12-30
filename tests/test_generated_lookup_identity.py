"""A generated record with a shortened, unique application ID keeps one identity."""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest
import yaml

from mozaiksai.core.runtime.persistence.collection_writes import (
    DataContractFieldError,
    RecordVersion,
    assigned_record_id,
    checked_version_target,
    generated_lookup_id,
    record_id_field,
    version_identity,
    versioned_record_target,
)
from mozaiksai.core.runtime.persistence.intent_loader import (
    DataContractLoadError,
    iter_data_contract_collections,
)
from mozaiksai.core.runtime.persistence.mongo import MongoPersistenceContext
from mozaiksai.core.workflow.generator_support.data_contract_fields import (
    normalize_structured_defaults,
    read_lookup_field,
    validate_collection_fields,
)
from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
    SCHEMA_VERSION,
    load_module_smoke_fixtures,
)
from mozaiksai.core.workflow.generator_support.module_write_actions import collection_record_shape
from tests.test_runtime_persistence_mongo import FakeMongoClient


def collection():
    return {
        "name": "pairs", "scope": "app", "entity": "EditorialPair", "tenancy": "app_wide",
        "owner_field": None, "ownership": {"surface_id": "desk", "surface_kind": "module"},
        "search_by": "pair_id",
        "fields": [
            {"name": "pair_id", "type": "string", "required": True, "default": ""},
            {"name": "app_id", "type": "string", "required": True},
            {"name": "name", "type": "string", "required": True},
            {"name": "updated_at", "type": "datetime", "required": True},
        ],
        "indexes": [{"keys": [{"field": "app_id", "order": 1}, {"field": "pair_id", "order": 1}], "unique": True}],
        "lifecycle": {"write_mode": "module_action", "module_writes": [
            {"operation": "create", "fields": ["name"]}, {"operation": "update", "fields": ["name"]},
        ]},
    }


def contract(row):
    return {"surfaces": [{"surface_kind": "module", "surface_id": "desk", "collections": [row]}]}


def test_security_reach_resolves_storage_and_entity_names_with_generated_ids():
    from factory_app.workflows.SecurityReadiness.tools.module_data_reach import (
        APP_WIDE,
        OWNED,
        _ContractCollections,
    )

    row = collection()
    for tenancy, owner, reach in (("app_wide", None, APP_WIDE), ("per_user", "user_id", OWNED)):
        row.update(tenancy=tenancy, owner_field=owner)
        if owner:
            row["fields"].append({"name": owner, "type": "string", "required": True})
        bindings = _ContractCollections(contract(row))
        assert bindings.binding("desk", "pairs") == bindings.binding("desk", "EditorialPair") == reach


@pytest.mark.asyncio
async def test_mongo_lookup_id_matches_both_selectors_without_mutating_inputs():
    row = collection()
    assert record_id_field(row, [f["name"] for f in row["fields"]]) == "_id"
    assert collection_record_shape("desk", row)["id_field"] == "_id"
    client = FakeMongoClient()
    ctx = MongoPersistenceContext(app_id="demo", client=client, data_contract=contract(row))
    doc = {"name": "same title", "pair_id": ""}
    for ref in ("EditorialPair", "pairs"):
        await ctx.collection("desk", ref).insert_one(doc)
    stored = client[ctx.database_name][ctx.collection_name("desk", "pairs")].inserted
    assert len({record["pair_id"] for record in stored}) == 2
    assert all(record["pair_id"] == str(record["_id"]) and record["app_id"] == "demo" for record in stored)
    assert doc == {"name": "same title", "pair_id": ""}
    await ctx.collection("desk", "pairs").insert_one({"pair_id": "assigned"})
    assert stored[-1]["pair_id"] == "assigned"


@pytest.mark.asyncio
@pytest.mark.parametrize("search_by", [None, "pair_id"])
async def test_explicit_server_assigned_key_is_unique_without_changing_the_get_selector(search_by):
    row = collection()
    row["search_by"] = search_by
    row["fields"][0]["default"] = "server-assigned"
    shape = collection_record_shape("desk", row)
    assert shape["search_by"] == search_by and shape["id_field"] == "_id"
    client = FakeMongoClient()
    ctx = MongoPersistenceContext(app_id="demo", client=client, data_contract=contract(row))
    pairs = ctx.collection("desk", "pairs")
    doc = {"name": "same title", "pair_id": "server-assigned"}
    await pairs.insert_one(doc)
    await pairs.insert_one(doc)
    await pairs.insert_one({"name": "missing"})
    await pairs.insert_one({"pair_id": "already-assigned"})
    stored = client[ctx.database_name][ctx.collection_name("desk", "pairs")].inserted
    assert doc["pair_id"] == "server-assigned"
    assert len({record["pair_id"] for record in stored}) == 4
    assert all(record["pair_id"] == str(record["_id"]) for record in stored[:3])
    assert stored[3]["pair_id"] == "already-assigned"


@pytest.mark.parametrize("case", ["other_lookup", "two_markers", "blank", "similar", "enum"])
def test_explicit_id_marker_requires_one_unambiguous_eligible_id(case):
    row = collection()
    row["search_by"] = None
    field = row["fields"][0]
    field["default"] = "server-assigned"
    if case == "other_lookup":
        row["search_by"] = "name"
    elif case == "two_markers":
        row["fields"][2]["default"] = "server-assigned"
    elif case == "blank":
        field["default"] = ""
    elif case == "similar":
        field["default"] = "assigned"
    elif case == "enum":
        field["enum"] = ["server-assigned"]
    assert assigned_record_id(row) is None


@pytest.mark.parametrize("case", [
    "writable", "editable", "not_unique", "compound", "owner", "real_default", "nullable",
    "optional", "native", "natural", "unrelated", "no_create", "workflow", "no_lookup", "wrong_type",
])
def test_no_inference_from_an_id_suffix_or_unique_index_alone(case):
    row = collection()
    field = row["fields"][0]
    if case in {"writable", "editable"}:
        row["lifecycle"]["module_writes"][int(case == "editable")]["fields"].append("pair_id")
    elif case == "not_unique":
        row["indexes"][0]["unique"] = False
    elif case == "compound":
        row["indexes"][0]["keys"].append({"field": "name"})
    elif case == "owner":
        row["owner_field"] = "pair_id"
    elif case == "real_default":
        field["default"] = "assigned"
    elif case == "nullable":
        field["nullable"] = True
    elif case == "optional":
        field["required"] = False
    elif case == "native":
        row["fields"].append({"name": "id", "type": "string"})
    elif case == "natural":
        row["search_by"] = field["name"] = row["indexes"][0]["keys"][1]["field"] = "slug"
    elif case == "unrelated":
        row["entity"] = "Invoice"
    elif case == "no_create":
        row["lifecycle"]["module_writes"].pop(0)
    elif case == "workflow":
        row["lifecycle"]["write_mode"] = "workflow_write"
    elif case == "no_lookup":
        row["search_by"] = None
    elif case == "wrong_type":
        field["type"] = "integer"
    assert generated_lookup_id(row) is None
    assert versioned_record_target([row], ["pair_id"]) is None
    if case not in {"no_lookup", "real_default"}:
        field["default"] = "server-assigned"
        row["search_by"] = None
        assert assigned_record_id(row) is None


@pytest.mark.parametrize("default", ["server_generated", "fixed-value", ""])
def test_only_design_can_correct_a_constant_unique_key_before_the_second_insert(default):
    row = collection()
    row["search_by"] = None
    row["fields"][0]["default"] = default
    with pytest.raises(DataContractFieldError, match="immutable unique ID"):
        validate_collection_fields(row, "desk")
    with pytest.raises(DataContractLoadError, match="pair_id"):
        list(iter_data_contract_collections(contract(row)))
    assert row["fields"][0]["default"] == default
    assert len(normalize_structured_defaults(row, "desk")) == 1
    assert normalize_structured_defaults(row, "desk") == []
    validate_collection_fields(row, "desk")
    assert row["fields"][0]["default"] == "server-assigned"
    assert read_lookup_field(row) == "_id"
    assert version_identity(row) == "pair_id"
    assert versioned_record_target([row], ["pair_id", "expected_updated_at"]) == ("pairs", "pair_id")


@pytest.mark.parametrize("case", ["unrelated", "writable", "natural", "owner", "nonunique", "ambiguous"])
def test_design_does_not_repurpose_a_business_field_or_choose_between_ids(case):
    row = collection()
    row["search_by"] = None
    row["fields"][0]["default"] = "constant"
    if case == "unrelated":
        row["entity"] = "Invoice"
    elif case == "writable":
        row["lifecycle"]["module_writes"][0]["fields"].append("pair_id")
    elif case == "natural":
        row["fields"][0]["name"] = row["indexes"][0]["keys"][1]["field"] = "slug"
    elif case == "owner":
        row["owner_field"] = "pair_id"
    elif case == "nonunique":
        row["indexes"][0]["unique"] = False
    else:
        row["entity"] = "SavedEditorialPair"
        row["fields"].append(dict(row["fields"][0], name="editorial_pair_id"))
        row["indexes"].append({"keys": [{"field": "editorial_pair_id", "order": 1}], "unique": True})
    before = deepcopy(row)
    assert not normalize_structured_defaults(row, "desk")
    assert row == before
    if case == "ambiguous":
        with pytest.raises(DataContractFieldError, match="immutable unique ID"):
            validate_collection_fields(row, "desk")


@pytest.mark.parametrize("primary_key", ["editorial_pair_id", "id"])
def test_foreign_key_on_a_collection_with_its_own_id_does_not_own_the_version(primary_key):
    pairs = dict(collection(), entity="Pair", search_by=None)
    references = dict(collection(), name="references", search_by=None, indexes=[])
    references["fields"].append({"name": primary_key, "type": "string", "required": True})
    references["lifecycle"]["module_writes"][0]["fields"].append("pair_id")
    required = ["pair_id", "expected_updated_at"]
    assert checked_version_target([pairs, references], required) == ("pairs", "pair_id")
    assert checked_version_target([references], required) is None
    with pytest.raises(DataContractFieldError, match="requires one managed record"):
        checked_version_target([pairs, references], [*required, primary_key])


@pytest.mark.parametrize("policy", ["create", "update", "omitted", None])
def test_writable_reference_on_a_mongo_collection_does_not_compete_with_the_version_owner(policy):
    pairs = dict(collection(), entity="Pair", search_by=None)
    references = dict(collection(), name="references", search_by=None, indexes=[])
    lifecycle = references["lifecycle"]
    if policy == "omitted":
        del lifecycle["module_writes"]
    elif policy is None:
        lifecycle["module_writes"] = None
    else:
        write = next(w for w in lifecycle["module_writes"] if w["operation"] == policy)
        write["fields"].append("pair_id")
    required = ["pair_id", "expected_updated_at"]
    for rows in ([pairs, references], [references, pairs]):
        assert checked_version_target(rows, required) == ("pairs", "pair_id")
        assert checked_version_target(rows, ["pair_id"]) == ("pairs", "pair_id")
    # A reference alone is never an enforceable version target.
    with pytest.raises(DataContractFieldError, match="requires one managed record"):
        checked_version_target([references], required)
    # Contradictory ownership declarations must still fail closed.
    for declared in (dict(references, search_by="pair_id"), references):
        if declared is references:
            declared["fields"][0]["default"] = "server-assigned"
        with pytest.raises(DataContractFieldError, match="requires one managed record"):
            checked_version_target([pairs, declared], required)


@pytest.mark.parametrize("lifecycle,kind", [
    ({"write_mode": "module_action", "module_writes": []}, "string"),
    ({"write_mode": "module_action"}, "object"),
    ({"write_mode": "workflow_write"}, "string"),
])
def test_non_writable_suffix_remains_ambiguous(lifecycle, kind):
    pairs = dict(collection(), entity="Pair", search_by=None)
    other = dict(collection(), name="other", search_by=None, indexes=[], lifecycle=lifecycle)
    other["fields"][0] = {"name": "pair_id", "type": kind}
    with pytest.raises(DataContractFieldError, match="requires one managed record"):
        checked_version_target([pairs, other], ["pair_id", "expected_updated_at"])


def test_guard_cannot_be_silently_bypassed_with_storage_id_or_ambiguous_alias():
    row = collection()
    row["search_by"] = None
    row["fields"][0]["default"] = "server-assigned"
    params = {"_id": "abc", "expected_updated_at": "2026-01-01T00:00:00.123Z"}
    with pytest.raises(DataContractFieldError, match="requires one managed record"):
        RecordVersion.from_request("desk", [row], list(params), params)
    params["pair_id"] = params.pop("_id")
    other = dict(collection(), entity="SpecialPair", name="other", indexes=[])
    with pytest.raises(DataContractFieldError, match="requires one managed record"):
        checked_version_target([row, other], ["pair_id"])
    with pytest.raises(DataContractFieldError, match="requires one managed record"):
        RecordVersion.from_request("desk", [row, other], list(params), params)
    assert RecordVersion.from_request("desk", [row], list(params), params).key == "pair_id"


def test_timestamp_and_lookup_guard_the_same_row():
    params = {"pair_id": "abc", "expected_updated_at": "2026-01-01T00:00:00.123Z"}
    version = RecordVersion.from_request("desk", [collection()], list(params), params)
    assert version.condition({"status": "pending"}) == {"$and": [
        {"status": "pending"}, {"pair_id": "abc", "updated_at": datetime(2026, 1, 1, 0, 0, 0, 123000, UTC)},
    ]}
    with pytest.raises(ValueError, match="Invalid record version"):
        RecordVersion.from_request("desk", [collection()], list(params), {**params, "expected_updated_at": "not-a-date"})


def smoke_files(stamp):
    item = {"type": "object", "properties": {"pair_id": {"type": "string"}, "updated_at": {}},
            "required": ["pair_id", "updated_at"]}
    actions = [
        {"id": "create_editorial_pair", "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
         "output_schema": {"type": "object", "properties": {"item": item}, "required": ["item"]}},
        {"id": "approve", "input_schema": {"type": "object", "additionalProperties": False,
         "properties": {key: {"type": "string"} for key in ("pair_id", stamp)}, "required": ["pair_id", stamp]}},
    ]
    step = {"id": "first", "module": "desk", "action": "create_editorial_pair", "roles": [], "params": []}
    params = [{"field": field, "source": "response", "step_id": "first", "response_path": ["item", path]}
              for field, path in (("pair_id", "pair_id"), (stamp, "updated_at"))]
    fixture = {"action": "approve", "roles": [], "setup": [step, {**step, "id": "second"}], "params": params}
    files = {"data/contract.json": json.dumps(contract(collection())),
             "modules/desk/module.yaml": yaml.safe_dump({"module": {"id": "desk"}, "actions": actions})}
    return files, fixture


@pytest.mark.parametrize("stamp", ["updated_at", "expected_updated_at"])
def test_managed_timestamp_must_come_from_same_setup_row(stamp):
    files, fixture = smoke_files(stamp)
    path = "modules/desk/contracts/fixtures.yaml"
    document = {"schema_version": SCHEMA_VERSION, "fixtures": [fixture]}
    files[path] = yaml.safe_dump(document)
    assert ("desk", "approve") in load_module_smoke_fixtures(files)
    bad = deepcopy(document)
    bad["fixtures"][0]["params"][1]["step_id"] = "second"
    files[path] = yaml.safe_dump(bad)
    with pytest.raises(ValueError, match="same record"):
        load_module_smoke_fixtures(files)


def test_unrelated_parameter_cannot_read_an_untyped_storage_field():
    files, fixture = smoke_files("comment")
    files["modules/desk/contracts/fixtures.yaml"] = yaml.safe_dump({"schema_version": SCHEMA_VERSION, "fixtures": [fixture]})
    with pytest.raises(ValueError, match="one declared type"):
        load_module_smoke_fixtures(files)


def test_another_module_with_the_same_field_names_cannot_supply_the_version():
    files, fixture = smoke_files("updated_at")
    data = contract(collection())
    other = deepcopy(data["surfaces"][0])
    other["surface_id"] = "foreign"
    other["collections"][0]["ownership"]["surface_id"] = "foreign"
    data["surfaces"].append(other)
    files["data/contract.json"] = json.dumps(data)
    manifest = yaml.safe_load(files["modules/desk/module.yaml"])
    manifest["module"]["id"] = "foreign"
    files["modules/foreign/module.yaml"] = yaml.safe_dump(manifest)
    fixture["setup"][0]["module"] = "foreign"
    files["modules/desk/contracts/fixtures.yaml"] = yaml.safe_dump({"schema_version": SCHEMA_VERSION, "fixtures": [fixture]})
    with pytest.raises(ValueError, match="same collection"):
        load_module_smoke_fixtures(files)


def test_shared_lookup_name_cannot_select_between_two_collections():
    files, fixture = smoke_files("updated_at")
    data = contract(collection())
    data["surfaces"][0]["collections"].append(dict(collection(), name="edits", entity="DraftPair"))
    files["data/contract.json"] = json.dumps(data)
    files["modules/desk/contracts/fixtures.yaml"] = yaml.safe_dump({"schema_version": SCHEMA_VERSION, "fixtures": [fixture]})
    with pytest.raises(ValueError, match="ambiguous record version target"):
        load_module_smoke_fixtures(files)


@pytest.mark.asyncio
async def test_observer_uses_the_actual_mongo_id_as_returned_by_the_page(tmp_path):
    from types import SimpleNamespace

    from bson import ObjectId

    from factory_app.workflows.AppGenerator.tools import app_runtime_smoke as smoke
    from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
        parse_module_smoke_fixtures,
    )

    schema = {"type": "object", "required": ["_id"], "properties": {"_id": {"type": "string"}}}
    module = SimpleNamespace(name="desk", action_schemas_map={"edit": {"input": schema}})
    run = smoke._SmokeRun(tmp_path, None, "unused", lambda *_args, **_kwargs: None)
    run.load = SimpleNamespace(modules=[module])
    run.fixtures = {("desk", "edit"): parse_module_smoke_fixtures({
        "schema_version": SCHEMA_VERSION,
        "fixtures": [{"action": "edit", "roles": [], "setup": [],
                      "params": [{"source": "record", "field": "_id", "record_field": "_id"}]}],
    }).fixtures[0]}
    record = {"_id": ObjectId()}
    actor = run.principal("A")
    expected = {"_id": str(record["_id"])}
    result = await smoke._prepare_action_inputs(run, module, "edit", actor, {}, record=record, identity=expected)
    assert result and result[1] == expected
    assert isinstance(record["_id"], ObjectId)
    wrong = {"_id": str(ObjectId())}
    assert await smoke._prepare_action_inputs(run, module, "edit", actor, {}, record=record, identity=wrong) is None
    assert not run.outcomes[-1].passed
