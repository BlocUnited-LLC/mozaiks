"""Direct record advice and durable mutation authority meet at DesignDocs save."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from factory_app.workflows.DesignDocs.tools import save_design_doc
from factory_app.workflows.DesignDocs.tools.page_input import page_input_types, validate_page_inputs
from mozaiksai.core.runtime.persistence.collection_writes import approved_write_request
from mozaiksai.core.workflow.context.authority import (
    CALLER_INPUT_WRITER,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.module_write_actions import render_module_schemas
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from tests import test_designdocs_capability_ownership as ownership
from tests import test_designdocs_monetization_inventory as inventory

persistence = inventory.persistence
registered_offering_and_review = inventory.registered_offering_and_review


def _context():
    context = inventory._context(monetized=False)
    context.set("concept_blueprint", {"agentic_capabilities": ["Compare the two selected fields"]})
    return context


def _bundle():
    bundle = inventory._bundle(pricing=False)
    record = ownership._collection("reports", "entries")
    record["entity"] = "Entry"
    record["fields"][0].update(default="draft", enum=["draft", "accepted"])
    record["fields"].extend([
        {**record["fields"][0], "name": field, "type": kind, "enum": None, "default": default}
        for field, kind, default in [
            ("entry_id", "string", None), ("original", "string", None), ("proposal", "string", None),
            ("sequence", "integer", "1"),
        ]
    ])
    record["lifecycle"]["module_writes"] = [
        {"operation": op, "fields": ["original", "proposal"]} for op in ("create", "update")
    ]
    bundle["experience_spec"]["pages"][0].update(ui_surface="custom_react_page", sections=[])
    bundle["data_contract"]["surfaces"][0]["collections"] = [record]
    bundle["surface_map"]["surfaces"][0].update(primary_entities=["Entry"], owned_mutations=["accept_entry"])
    bundle["surface_map"]["surfaces"].append({
        "surface_id": "compare_entry", "label": "Compare", "owner": "app", "surface_kind": "workflow",
        "page_input": {"route": "/reports", "module_id": "reports", "collection": "entries",
                       "fields": ["original", "proposal"]},
        "notes": "Display the comparison for the person to review.",
    })
    return bundle


def test_reviewed_revision_owns_edit_without_parallel_canonical_update(persistence):
    context = _context()
    raw = _bundle()
    record = raw["data_contract"]["surfaces"][0]["collections"][0]
    record["lifecycle"]["module_writes"] = [{"operation": "create", "fields": ["original", "proposal"]}]
    raw["surface_map"]["surfaces"][0]["owned_mutations"].append("revise_entry")
    models, _ = load_workflow_structured_outputs("DesignDocs")
    bundle = models["DesignDocsBundle"].model_validate(raw).model_dump(mode="json")
    result = inventory._save(context, bundle)
    assert result["outcome"] == "saved", result
    saved = persistence[2].await_args.kwargs["summary_payload"]
    collection = saved["data_contract"]["surfaces"][0]["collections"][0]
    assert collection["lifecycle"]["module_writes"] == record["lifecycle"]["module_writes"]
    assert set(saved["surface_map"]["surfaces"][0]["owned_mutations"]) == {"accept_entry", "revise_entry"}


def test_page_input_survives_structured_save_without_adding_trigger_or_writes(persistence):
    context = _context()
    models, _ = load_workflow_structured_outputs("DesignDocs")
    help_text = models["DesignSurface"].model_fields["page_input"].description
    assert "record" in help_text and "same tab" in help_text
    assert "or saved answer" not in help_text
    bundle = models["DesignDocsBundle"].model_validate(_bundle()).model_dump(mode="json")
    result = inventory._save(context, bundle)
    assert result["outcome"] == "saved", result
    module, workflow = context.get("design_surface_map")["surfaces"]
    assert not module.get("workflow_triggers") and not workflow.get("events_emitted")
    assert list(module["owned_mutations"]) == ["accept_entry"]
    assert page_input_types(workflow, context.get("data_contract")) == {"original": "string", "proposal": "string"}
    summary = persistence[2].await_args.kwargs["summary_payload"]
    assert summary["surface_map"]["surfaces"][1]["page_input"] == _bundle()["surface_map"]["surfaces"][1]["page_input"]
    assert not summary["access_policy"]["grants"]
    record = summary["data_contract"]["surfaces"][0]["collections"][0]
    assert set(approved_write_request(record, "create")["properties"]) == {"original", "proposal"}
    generated = {}
    exec(render_module_schemas("reports", [record]), generated)
    assert generated["entry_create_values"]({
        "original": "A", "proposal": "B", "status": "accepted", "sequence": 99,
    }) == {"original": "A", "proposal": "B", "status": "draft", "sequence": 1}


def test_child_input_types_come_from_exact_collection_including_shared_records():
    bundle = _bundle()
    contract = bundle["data_contract"]
    record = contract["surfaces"][0]["collections"].pop()
    contract["shared_collections"] = [record]
    contract["surfaces"][0]["collections"].append(ownership._collection("reports", "parents"))
    workflow = bundle["surface_map"]["surfaces"][1]
    expected = {"sequence": "integer", "when": "string", "flag": "boolean", "amount": "number"}
    record["fields"].extend([{"name": n, "type": t} for n, t in [
        ("when", "datetime"), ("flag", "boolean"), ("amount", "number"),
    ]])
    workflow["page_input"]["fields"] = list(expected)
    assert page_input_types(workflow, contract) == expected


@pytest.mark.parametrize("field", [
    "entry_id", "user_id", "api_key", "run_build_binding", "owner", "nested", "missing", "parent.title",
])
def test_only_scalar_caller_owned_inputs_pass(field):
    bundle = _bundle()
    data = bundle["data_contract"]
    record = data["surfaces"][0]["collections"][0]
    record.update(tenancy="per_user", owner_field="owner")
    record["fields"].extend([
        {"name": n, "type": "array" if n == "nested" else "string"}
        for n in ["user_id", "api_key", "run_build_binding", "owner", "nested"]
    ])
    workflow = bundle["surface_map"]["surfaces"][1]
    workflow["page_input"]["fields"].append(field)
    with pytest.raises(ValueError, match="page_input"):
        page_input_types(workflow, data)


@pytest.mark.parametrize("change", [
    {"fields": []}, {"fields": ["original", "original"]}, {"route": "/missing"}, {"module_id": "other"},
    {"collection": "other"}, {"result_write": {}},
])
def test_invalid_input_rejected_before_owner_review_or_persistence(change, persistence):
    bundle = _bundle()
    bundle["surface_map"]["surfaces"][1]["page_input"].update(change)
    result = inventory._save(_context(), bundle)
    assert result["outcome"] == "revise" and "page_input" in result["error"], result
    save_design_doc.use_ui_tool.assert_not_awaited()
    persistence[2].assert_not_awaited()


def test_keep_automatic_workflows_separate_from_direct_answers():
    bundle = _bundle()
    surfaces, spec, data = (bundle[k] for k in ("surface_map", "experience_spec", "data_contract"))
    module, workflow = surfaces["surfaces"]
    automatic = dict(workflow, page_input=None, surface_id="save_digest", events_emitted=["domain.digest.saved"])
    surfaces["surfaces"].append(automatic)
    module["workflow_triggers"] = ["save_digest"]
    validate_page_inputs(surfaces, spec, data)
    module["workflow_triggers"].append("compare_entry")
    with pytest.raises(ValueError, match="directly"):
        validate_page_inputs(surfaces, spec, data)
    module["workflow_triggers"].pop()
    workflow["owned_mutations"] = ["store_result"]
    with pytest.raises(ValueError, match="visible answer"):
        validate_page_inputs(surfaces, spec, data)


@pytest.mark.parametrize("operation", ["create", "update", "implicit"])
def test_repair_keeps_server_defaults_off_client_controls_until_owner_review(operation, persistence):
    context, bundle = _context(), _bundle()
    collection = bundle["data_contract"]["surfaces"][0]["collections"][0]
    bad = deepcopy(bundle)
    fields = bad["data_contract"]["surfaces"][0]["collections"][0]["fields"]
    for field in fields:
        if field["name"] in {"status", "sequence"}:
            field["default"] = None
    first = inventory._save(context, bad)
    assert first["outcome"] == "revise" and "Declare typed defaults" in first["error"], first
    assert context.get("design_docs_default_repairs")
    resumed = _context()
    resumed.set("design_docs_default_repairs", detach(context.get("design_docs_default_repairs")))
    widened = deepcopy(bundle)
    lifecycle = widened["data_contract"]["surfaces"][0]["collections"][0]["lifecycle"]
    if operation == "implicit":
        del lifecycle["module_writes"]
    else:
        next(w for w in lifecycle["module_writes"] if w["operation"] == operation)["fields"].append("status")
    refused = inventory._save(resumed, widened)
    assert refused["outcome"] == "revise" and "client" in refused["error"], refused
    save_design_doc.use_ui_tool.assert_not_awaited()
    result = inventory._save(resumed, bundle)
    assert result["outcome"] == "saved", result
    save_design_doc.use_ui_tool.assert_awaited_once()
    saved = detach(resumed.get("data_contract"))["surfaces"][0]["collections"][0]
    assert saved["lifecycle"]["module_writes"] == collection["lifecycle"]["module_writes"]
    assert not resumed.get("design_docs_default_repairs")


def test_repair_guard_survives_resume_and_excludes_caller_input():
    path = Path(save_design_doc.__file__).parents[1] / "context_variables.yaml"
    definitions = yaml.safe_load(path.read_text(encoding="utf-8"))["definitions"]
    key = "design_docs_default_repairs"
    assert definitions[key]["persisted"] and not definitions[key]["model_visible"]
    policy = build_context_authority_policy(workflow_name="DesignDocs", definitions=definitions)
    assert not policy.can_write(key, writer_id=CALLER_INPUT_WRITER)
    assert policy.can_write(key, writer_id="deterministic_tool")
