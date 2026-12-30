"""A custom write acts on the version of a selected row the caller saw."""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.app_validation import (
    validate_module_implementation_contract,
)
from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.hook_file_contract_context import (
    _build_file_contracts_body,
)
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    access_policy_sha256,
    explicit_module_writes,
)
from mozaiksai.core.workflow.generator_support.module_read_actions import (
    materialize_module_read_implementations,
)
from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
    SCHEMA_VERSION,
    load_module_smoke_fixtures,
    resolve_fixture_params,
)
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    close_module_actions,
    materialize_module_actions,
    materialize_module_write_implementations,
)
from tests.reviewed_pack_fixture import reviewed_pack_fixture
from tests.test_appgenerator_module_write_actions import (
    MANIFEST,
    MODULE,
    _actions,
    _contract,
    _output,
    _plan,
)

FIXTURES = f"modules/{MODULE}/contracts/fixtures.yaml"
SERVICE = f"modules/{MODULE}/backend/service.py"
VERSION = "expected_updated_at"


def _inputs(*fields):
    return {
        "type": "object", "properties": {key: {"type": "string"} for key in fields},
        "required": list(fields), "additionalProperties": False,
    }


def _action(name):
    return {
        "id": name, "handler_method": name, "input_schema": _inputs("task_id"),
        "output_schema": {"type": "object", "properties": {"item": _inputs("task_id", "updated_at")}},
        "permissions": [], "emits": [], "api_surface": None,
    }


def _context(*mutations):
    return {
        "app_build_plan": _plan(), "data_contract": _contract(),
        "design_surface_map": {"surfaces": [{
            "surface_kind": "module", "owner": "app", "surface_id": MODULE, "primary_entities": ["Task"],
            "owned_mutations": list(mutations), "custom_reads": [],
        }]},
    }


def _ref(field, step):
    return {
        "field": field, "source": "response", "step_id": step,
        "response_path": ["item", "updated_at" if field == VERSION else field],
    }


def _sample():
    payload = _output([_action("revise"), _action("approve")])
    payload["module_contract"]["fixtures_yaml"] = {"schema_version": SCHEMA_VERSION, "fixtures": [{
        "action": "approve", "roles": [],
        "setup": [
            {"id": "first", "module": MODULE, "action": "create_task", "roles": [],
             "params": [{"field": "title", "source": "literal", "value_json": '"First"'}]},
            {"id": "changed", "module": MODULE, "action": "revise", "roles": [],
             "params": [_ref("task_id", "first")]},
        ],
        "params": [_ref("task_id", "changed")],
    }]}
    return payload


def test_version_closes_typed_and_materialized_inputs_once_and_binds_real_response():
    source = _sample()
    _actions(source)["approve"]["input_schema"] = {
        "type": "object", "properties": [{"name": "task_id", "type": "string", "required": True}],
    }
    original = deepcopy(source)
    context = _context("revise", "approve")
    closed = close_module_actions(source, **context)
    assert source == original
    assert close_module_actions(closed, **context) == closed
    assert _actions(closed)["revise"]["input_schema"] == _inputs("task_id", VERSION)
    assert _actions(closed)["approve"]["input_schema"]["properties"][-1]["name"] == VERSION
    files = extract_code_file_map_from_payload(closed)
    files["data/contract.json"] = json.dumps(context["data_contract"])
    actions = {a["id"]: a for a in yaml.safe_load(files[MANIFEST])["actions"]}
    assert actions["approve"]["input_schema"] == _inputs("task_id", VERSION)
    assert actions["create_task"]["output_schema"]["properties"]["item"]["properties"]["updated_at"] == {}
    fixture = load_module_smoke_fixtures(files)[MODULE, "approve"]
    for step, previous, stamp in [(fixture.setup[1], "first", "01"), (fixture, "changed", "02")]:
        version = f"2026-01-01T00:00:{stamp}+00:00"
        assert resolve_fixture_params(
            step.params, responses={previous: {"item": {"task_id": "a", "updated_at": version}}},
            actor_subject="tester", record=None, now=datetime.now(UTC),
        ) == {"task_id": "a", VERSION: version}


@pytest.mark.parametrize("saved_version", [False, True])
@pytest.mark.parametrize("nested_id", [False, True])
def test_generated_item_paths_close_setup_and_target_without_wrapping_custom_rows(saved_version, nested_id):
    context = _context("revise", "approve")
    source = _sample()
    _actions(source)["revise"]["output_schema"] = _inputs("task_id", "updated_at")
    document = source["module_contract"]["fixtures_yaml"]
    approve = document["fixtures"][0]
    first, change = approve["setup"]
    if not nested_id:
        change["params"][0]["response_path"] = ["task_id"]
    if saved_version:
        change["params"].append({**_ref(VERSION, "first"), "response_path": ["updated_at"]})
    approve["params"][0]["response_path"] = ["task_id"]
    document["fixtures"].insert(0, {
        "action": "revise", "roles": [], "setup": [deepcopy(first)], "params": deepcopy(change["params"]),
    })
    before = deepcopy(source)
    closed = close_module_actions(source, **context)
    assert source == before
    assert close_module_actions(closed, **context) == closed
    fixtures = closed["module_contract"]["fixtures_yaml"]["fixtures"]
    assert fixtures[0]["params"] == fixtures[1]["setup"][1]["params"] == [
        _ref("task_id", "first"), _ref(VERSION, "first"),
    ]
    assert [p["response_path"] for p in fixtures[1]["params"]] == [["task_id"], ["updated_at"]]
    # A saved plan goes through assembly again with the original fixture bytes.
    files = extract_code_file_map_from_payload(closed)
    files[FIXTURES] = yaml.safe_dump(document, sort_keys=False)
    files["data/contract.json"] = json.dumps(context["data_contract"])
    changes = materialize_module_actions(files, **context)
    assert set(changes) == {FIXTURES}
    files.update(changes)
    assert materialize_module_actions(files, **context) == {}
    assert len(load_module_smoke_fixtures(files)) == 2


def test_flat_binding_cannot_redirect_a_foreign_step_or_substitute_a_timestamp():
    source = _sample()
    first, change = source["module_contract"]["fixtures_yaml"]["fixtures"][0]["setup"]
    change["params"][0]["response_path"] = ["task_id"]
    first["module"] = "external"
    closed = close_module_actions(source, **_context("revise", "approve"))
    params = closed["module_contract"]["fixtures_yaml"]["fixtures"][0]["setup"][1]["params"]
    assert [p["response_path"] for p in params] == [["task_id"], ["updated_at"]]
    first["module"] = MODULE
    change["params"].append({**_ref(VERSION, "other"), "response_path": ["updated_at"]})
    with pytest.raises(ValueError, match="same record"):
        close_module_actions(source, **_context("revise", "approve"))


def test_manifest_and_fixture_are_materialized_together_without_dropping_other_files():
    context = _context("revise", "approve")
    files = extract_code_file_map_from_payload(_sample())
    changes = materialize_module_actions(files, **context)
    assert {MANIFEST, FIXTURES} <= changes.keys()
    fixture = yaml.safe_load(changes[FIXTURES])["fixtures"][0]
    assert fixture["params"][-1] == _ref(VERSION, "changed")
    assert fixture["setup"][1]["params"][-1] == _ref(VERSION, "first")
    assert materialize_module_actions({**files, **changes}, **context) == {}
    other = "ui/pages/custom/desk.jsx"
    output = close_module_actions({"code_files": [
        {"filename": MANIFEST, "content": files[MANIFEST]}, {"filename": other, "content": "export default null;"},
    ]}, companion_files={FIXTURES: files[FIXTURES]}, **context)
    result = extract_code_file_map_from_payload(output)
    assert result[FIXTURES] == changes[FIXTURES]
    assert result[other] == "export default null;"


def test_page_only_revision_keeps_inherited_api_and_fixture_bytes():
    context = _context("revise", "approve")
    old = extract_code_file_map_from_payload(_sample())
    old.update(materialize_module_actions(old, **context, inherited_manifest_paths=frozenset({MANIFEST})))
    assert VERSION not in old[MANIFEST]
    page = "ui/pages/custom/desk.jsx"
    changed = {**old, page: "export default function Desk() { return <div>Updated</div>; }"}
    assembled = {item["filename"]: item["content"] for item in _merge_code_files(
        [{"code_files": [{"filename": path, "content": text} for path, text in changed.items()]}],
        revision_baseline={**old, page: "export default null;"}, **context,
    )}
    assert assembled[page] == changed[page]
    assert assembled[MANIFEST] == old[MANIFEST]
    assert assembled[FIXTURES] == old[FIXTURES]


@pytest.mark.parametrize("version", [
    _ref(VERSION, "first"), {**_ref(VERSION, "changed"), "response_path": ["other", "updated_at"]},
    {"field": VERSION, "source": "literal", "value_json": '"2026-01-01T00:00:00Z"'},
])
def test_fixture_cannot_substitute_a_version_from_other_data(version):
    source = _sample()
    source["module_contract"]["fixtures_yaml"]["fixtures"][0]["params"].append(version)
    with pytest.raises(ValueError, match="same record"):
        close_module_actions(source, **_context("revise", "approve"))


def test_fixture_identity_must_use_a_prior_record_and_never_a_literal_or_an_unrelated_field():
    source = _sample()
    fixture = source["module_contract"]["fixtures_yaml"]["fixtures"][0]
    fixture["params"] = [{"field": "task_id", "source": "literal", "value_json": '"invented"'}]
    with pytest.raises(ValueError, match="earlier record"):
        close_module_actions(source, **_context("revise", "approve"))
    fixture["params"] = [{**_ref("task_id", "changed"), "response_path": ["item", "title"]}]
    with pytest.raises(ValueError, match="earlier record"):
        close_module_actions(source, **_context("revise", "approve"))
    fixture["params"] = [{"field": "task_id", "source": "record", "record_field": "task_id"}]
    with pytest.raises(ValueError, match="earlier record"):
        close_module_actions(source, **_context("revise", "approve"))


def test_only_the_managed_precondition_accepts_an_untyped_storage_date():
    context = _context("revise", "approve")
    files = extract_code_file_map_from_payload(close_module_actions(_sample(), **context))
    files["data/contract.json"] = json.dumps(context["data_contract"])
    document = yaml.safe_load(files[FIXTURES])
    document["fixtures"][0]["setup"][1]["params"][0]["response_path"] = ["item", "updated_at"]
    files[FIXTURES] = yaml.safe_dump(document)
    with pytest.raises(ValueError, match="one declared type"):
        load_module_smoke_fixtures(files)


@pytest.mark.parametrize("invalid", [{"type": "integer"}, {"type": "string", "enum": ["fixed"]}])
def test_fixed_or_invalid_precondition_is_refused(invalid):
    source = _sample()
    _actions(source)["approve"]["input_schema"]["properties"][VERSION] = invalid
    with pytest.raises(ValueError, match="expected_updated_at"):
        close_module_actions(source, **_context("revise", "approve"))


def test_existing_optional_precondition_becomes_required_in_place():
    source = _sample()
    _actions(source)["approve"]["input_schema"]["properties"][VERSION] = {"type": "string"}
    result = close_module_actions(source, **_context("revise", "approve"))
    assert _actions(result)["approve"]["input_schema"] == _inputs("task_id", VERSION)


def test_no_version_for_canonical_actions_grants_receivers_reads_or_unrelated_mutations():
    context = _context("update_task", "delete_task", "grant_task_read", "archive")
    context["data_contract"]["surfaces"][0]["collections"][0]["read_grant"] = "verified_teammate"
    context["design_surface_map"]["surfaces"][0]["custom_reads"] = ["inspect_task"]
    archive = _action("archive")
    archive["input_schema"] = _inputs("project_id")
    payload = _output([archive, _action("inspect_task")])
    result = close_module_actions(
        payload, **context, result_action_schemas={MODULE: {"receive_output": _inputs("task_id")}},
    )
    actions = _actions(result)
    assert {"grant_task_read", "receive_output", "archive", "update_task", "delete_task", "inspect_task"} <= actions.keys()
    assert all(VERSION not in action["input_schema"].get("properties", {}) for action in actions.values())


@pytest.mark.parametrize("skip", ["pack", "optional", "nullable", "selector"])
def test_unversioned_or_nonselecting_actions_and_packs_remain_unchanged(skip):
    context = _context("revise")
    stamp = context["data_contract"]["surfaces"][0]["collections"][0]["fields"][-1]
    action = _action("revise")
    if skip == "pack":
        context["pack_owned_manifest_paths"] = frozenset({MANIFEST})
    elif skip == "optional":
        stamp["required"] = False
    elif skip == "nullable":
        stamp["nullable"] = True
    else:
        action["input_schema"]["required"] = []
    files = extract_code_file_map_from_payload(_output([action]))
    result = materialize_module_actions(files, **context)
    actual = next(a for a in yaml.safe_load(result[MANIFEST])["actions"] if a["id"] == "revise")
    assert actual["input_schema"] == action["input_schema"]


@pytest.mark.parametrize("foreign", [False, True])
def test_fixture_load_rejects_version_from_another_create_step(foreign):
    context = _context("revise", "approve")
    files = extract_code_file_map_from_payload(close_module_actions(_sample(), **context))
    files["data/contract.json"] = json.dumps(context["data_contract"])
    document = yaml.safe_load(files.pop(FIXTURES))
    path = FIXTURES
    if foreign:
        manifest = yaml.safe_load(files[MANIFEST])
        manifest["module"]["id"] = "observer"
        files["modules/observer/module.yaml"] = yaml.safe_dump(manifest)
        path = "modules/observer/contracts/fixtures.yaml"
    setup = document["fixtures"][0]["setup"]
    setup.insert(1, {**deepcopy(setup[0]), "id": "second"})
    files[path] = yaml.safe_dump(document)
    load_module_smoke_fixtures(files)
    setup[-1]["params"][-1]["step_id"] = "second"
    files[path] = yaml.safe_dump(document)
    with pytest.raises(ValueError, match="same record"):
        load_module_smoke_fixtures(files)


def _dual_timestamp_files():
    source = _sample()
    fixture = source["module_contract"]["fixtures_yaml"]["fixtures"][0]
    for action, step, producer in [("revise", fixture["setup"][1], "first"), ("approve", fixture, "changed")]:
        _actions(source)[action]["input_schema"] = _inputs("task_id", "updated_at")
        step["params"].append(_ref("updated_at", producer))
    context = _context("revise", "approve")
    files = extract_code_file_map_from_payload(close_module_actions(source, **context))
    files["data/contract.json"] = json.dumps(context["data_contract"])
    return files


def test_service_and_runtime_timestamps_track_the_reviewed_row_at_each_step():
    files = _dual_timestamp_files()
    fixture = load_module_smoke_fixtures(files)[MODULE, "approve"]
    for step, previous, stamp in [(fixture.setup[1], "first", "01"), (fixture, "changed", "02")]:
        version = f"2026-01-01T00:00:{stamp}+00:00"
        assert resolve_fixture_params(
            step.params, responses={previous: {"item": {"task_id": "a", "updated_at": version}}},
            actor_subject="tester", record=None, now=datetime.now(UTC),
        ) == {"task_id": "a", "updated_at": version, VERSION: version}


@pytest.mark.parametrize("field", ["updated_at", VERSION])
@pytest.mark.parametrize("substitution", ["other_step", "literal"])
def test_neither_required_timestamp_can_be_substituted(field, substitution):
    files = _dual_timestamp_files()
    document = yaml.safe_load(files[FIXTURES])
    params = document["fixtures"][0]["params"]
    stamp = next(p for p in params if p["field"] == field)
    if substitution == "other_step":
        stamp["step_id"] = "first"
    else:
        stamp.clear()
        stamp.update(field=field, source="literal", value_json='"2026-01-01T00:00:00Z"')
    files[FIXTURES] = yaml.safe_dump(document)
    with pytest.raises(ValueError, match=f"bind {field} to the same record"):
        load_module_smoke_fixtures(files)


def _service_files(source):
    context = _context("revise", "approve")
    files = extract_code_file_map_from_payload(close_module_actions(_sample(), **context))
    files["data/contract.json"] = json.dumps(context["data_contract"])
    files[SERVICE] = source
    files[f"modules/{MODULE}/backend/base_handler.py"] = """
from . import service

class Base:
    async def revise(self, ctx, **params):
        return await service.revise(ctx, params)

    async def approve(self, ctx, **params):
        return await service.approve(ctx, params)
"""
    files[f"modules/{MODULE}/backend/handler.py"] = "from .base_handler import Base\nclass TaskManagementHandler(Base):\n    __slots__ = ()\n"
    files.update(materialize_module_write_implementations(files, owned_paths=[f"modules/{MODULE}/backend/handler.py"], **context))
    files.update(materialize_module_read_implementations(
        files, app_build_plan=context["app_build_plan"], data_contract=context["data_contract"],
        owned_paths=[f"modules/{MODULE}/backend/handler.py"],
    ))
    return files


def test_service_prompt_projects_post_dispatch_fields_from_the_admitted_module():
    ctx = _context("revise", "approve")
    payload = _sample()
    _actions(payload)["revise"]["input_schema"]["properties"]["title"] = {"type": "string"}
    ctx["dependency_task_outputs"] = {"contract": close_module_actions(payload, **ctx)}
    ctx["current_build_task"] = {"capability_pack_id": MODULE, "owned_paths": [SERVICE]}
    text = _build_file_contracts_body(SimpleNamespace(name="ServiceAgent", context_variables=ctx), {})
    assert "runtime consumes expected_updated_at" in text
    assert "  - approve: task_id" in text.splitlines()
    assert "  - revise: task_id, title" in text.splitlines()


def test_service_prompt_names_disabled_filter_without_dropping_custom_inputs():
    ctx = _context("revise", "approve")
    row = ctx["data_contract"]["surfaces"][0]["collections"][0]
    row["lifecycle"]["module_writes"] = [{"operation": "create", "fields": ["title"]}]
    payload = _sample()
    _actions(payload)["revise"]["input_schema"]["properties"]["title"] = {"type": "string"}
    ctx["dependency_task_outputs"] = {"contract": close_module_actions(payload, **ctx)}
    ctx = reviewed_pack_fixture(ctx, [])
    summary = ctx["design_docs_artifact"]["commit_metadata"]["metadata"]["summary_payload"]
    summary["access_policy_review"]["policy_sha256"] = access_policy_sha256(
        summary["access_policy"], module_writes=explicit_module_writes(ctx["data_contract"]),
    )
    ctx["current_build_task"] = {"capability_pack_id": MODULE, "owned_paths": [SERVICE]}
    text = _build_file_contracts_body(SimpleNamespace(name="ServiceAgent", context_variables=ctx), {})
    assert "Unavailable canonical update helpers: task_update_changes" in text
    assert "  - revise: task_id, title" in text.splitlines()
    assert "  - approve: task_id" in text.splitlines()


def test_flat_setup_uses_the_assigned_alias_even_when_get_uses_the_storage_id():
    context = _context("revise", "approve")
    row = context["data_contract"]["surfaces"][0]["collections"][0]
    context["design_surface_map"]["surfaces"][0]["primary_entities"] = ["ProjectTask"]
    context["app_build_plan"]["capability_packs"][0]["primary_entities"] = ["ProjectTask"]
    row.update(entity="ProjectTask", search_by=None)
    row["fields"][0]["default"] = "server-assigned"
    row["lifecycle"]["module_writes"] = [{"operation": "create", "fields": ["title"]}]
    source = _sample()
    first, change = source["module_contract"]["fixtures_yaml"]["fixtures"][0]["setup"]
    first["action"] = "create_project_task"
    change["params"][0]["response_path"] = ["task_id"]
    closed = close_module_actions(source, **context)
    changed = closed["module_contract"]["fixtures_yaml"]["fixtures"][0]["setup"][1]
    assert changed["params"] == [_ref("task_id", "first"), _ref(VERSION, "first")]
    assert VERSION in _actions(closed)["revise"]["input_schema"]["required"]
    files = extract_code_file_map_from_payload(closed)
    files["data/contract.json"] = json.dumps(context["data_contract"])
    assert (MODULE, "approve") in load_module_smoke_fixtures(files)


def test_explicit_guard_requires_an_enforceable_target_at_compilation_and_final_validation():
    context = _context("revise", "approve")
    row = context["data_contract"]["surfaces"][0]["collections"][0]
    row["fields"][-1]["required"] = False
    action = _action("approve")
    action["input_schema"] = _inputs("task_id", VERSION)
    with pytest.raises(ValueError, match="expected_updated_at requires one"):
        close_module_actions(_output([action, _action("revise")]), **context)
    files = _service_files("async def approve(ctx, params): return params['task_id']\n")
    files["data/contract.json"] = json.dumps(context["data_contract"])
    result = validate_module_implementation_contract(files)
    errors = [d for d in result["failed_tests"] if d["test"] == "module_record_version_target"]
    assert len(errors) == 2 and all(err["path"] == MANIFEST for err in errors)


def test_task_and_final_validation_reject_consumed_version_in_both_module_functions():
    files = _service_files("""
async def revise(ctx, params):
    return params["expected_updated_at"]

async def approve(ctx, values):
    return values.get("expected_updated_at")
""")
    with pytest.raises(ValueError, match="runtime|Runtime") as caught:
        materialize_module_write_implementations(files, **_context("revise", "approve"), owned_paths=[SERVICE])
    assert all(f"{name} receives only ['task_id']" in str(caught.value) for name in ("approve", "revise"))
    result = validate_module_implementation_contract(files)
    assert not result["passed"]
    assert [(d["path"], d["test"]) for d in result["failed_tests"]] == [(SERVICE, "module_service_record_version")] * 2
    assert all("expected_updated_at" in d["fix_suggestion"] for d in result["failed_tests"])


def test_runtime_precondition_keeps_separately_declared_service_timestamp():
    files = _service_files("""
async def approve(ctx, params):
    return params["task_id"]

async def revise(ctx, params):
    return params["updated_at"]
""")
    files.update(_dual_timestamp_files())
    materialize_module_write_implementations(files, **_context("revise", "approve"), owned_paths=[SERVICE])
    result = validate_module_implementation_contract(files)
    assert result["passed"], result["failed_tests"]


@pytest.mark.parametrize(("argument", "signature"), [
    ("params['settings']", "options"), ("options=params.get('settings')", "*, options"),
    ("**params['settings']", "**options"),
])
def test_delegated_object_keys_are_not_top_level_action_inputs(argument, signature):
    files = _service_files(f"""
async def revise(ctx, {signature}):
    return options["enabled"], options.get("expected_updated_at")
""")
    base = f"modules/{MODULE}/backend/base_handler.py"
    files[base] = files[base].replace("service.revise(ctx, params)", f"service.revise(ctx, {argument})")
    manifest = yaml.safe_load(files[MANIFEST])
    action = next(a for a in manifest["actions"] if a["id"] == "revise")
    action["input_schema"]["properties"]["settings"] = {
        "type": "object", "properties": {"enabled": {"type": "boolean"}, VERSION: {"type": "string"}},
    }
    files[MANIFEST] = yaml.safe_dump(manifest)
    materialize_module_write_implementations(files, **_context("revise", "approve"), owned_paths=[SERVICE])
    result = validate_module_implementation_contract(files)
    assert result["passed"], result["failed_tests"]


@pytest.mark.parametrize(("argument", "signature"), [
    ("forwarded", "args"), ("args=forwarded", "*, args"), ("**forwarded", "**args"),
])
def test_delegated_request_aliases_keep_the_precondition_check(argument, signature):
    files = _service_files(f"""
class Actions:
    async def revise(self, ctx, {signature}):
        values = args
        return values["expected_updated_at"]
""")
    base = f"modules/{MODULE}/backend/base_handler.py"
    files[base] = files[base].replace(
        "return await service.revise(ctx, params)", f"forwarded = params\n        return await service.Actions().revise(ctx, {argument})",
    )
    with pytest.raises(ValueError, match="Runtime consumes expected_updated_at"):
        materialize_module_write_implementations(files, **_context("revise", "approve"), owned_paths=[SERVICE])
    result = validate_module_implementation_contract(files)
    assert [d["test"] for d in result["failed_tests"]] == ["module_service_record_version"]


@pytest.mark.parametrize("access", ["request['expected_updated_at']", "request.pop('expected_updated_at')"])
def test_dispatch_guard_covers_handler_kwargs_and_does_not_reserve_unrelated_business_fields(access):
    files = _service_files("async def approve(ctx, params):\n    return params['task_id']\n")
    base = f"modules/{MODULE}/backend/base_handler.py"
    files[base] = files[base].replace("**params", "**request").replace("ctx, params", "ctx, request")
    files[base] = files[base].replace("return await service.approve(ctx, request)", "return " + access)
    result = validate_module_implementation_contract(files)
    assert [d["test"] for d in result["failed_tests"]] == ["module_handler_record_version"]
    files["data/contract.json"] = '{"version": "1", "surfaces": []}'
    assert validate_module_implementation_contract(files)["passed"]
