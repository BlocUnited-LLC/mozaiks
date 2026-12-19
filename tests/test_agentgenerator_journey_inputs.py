"""Reviewed journey inputs are generated once and stay pinned through export."""

from __future__ import annotations

import copy
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.AgentGenerator.tools import pack_metadata
from factory_app.workflows.AgentGenerator.tools.pattern_selection import selection_fingerprint
from factory_app.workflows.AgentGenerator.tools.workflow_quality_gate import (
    materialize_bundle_entries,
    prepare_workflow_bundle_repair,
    run_workflow_bundle_quality_gate,
)
from mozaiksai.core.session.workflow_inputs import validate_workflow_input_contracts
from mozaiksai.core.workflow.pack.config import load_global_pack_graph
from tests.test_agentgenerator_generate_and_download_collection import (
    _Context,
    _make_bundle_results,
    generate_and_download_module,
)
from tests.test_agentgenerator_pack_metadata import _inputs
from tests.test_workflow_inputs import fixture, resolve


def _file(entry, name="context_variables.yaml"):
    return next(f for f in entry["files"] if f["filename"] == name)


def _context(entry):
    return yaml.safe_load(_file(entry)["content"])


def _set_context(entry, document):
    _file(entry)["content"] = yaml.safe_dump(document)


def _projection(path="inputs.research.value"):
    return {"type": "data_reference", "required": True,
            "snapshot": {"context_key": "workflow_inputs", "path": path}}


def _case():
    payload, entries, context = _inputs()
    binding = {"name": "research", "workflow": "ResearchWorkflow", "source": {"kind": "context", "context_key": "result"}}
    context["workflows_spec"][1]["inputs"] = [binding]
    payload["PackMetadata"]["workflow_graph"]["workflows"][1]["inputs"] = [binding]
    producer, consumer = map(_context, entries)
    producer["definitions"]["result"] = {
        "type": "object", "persisted": True, "model_visible": True, "source": {"type": "state"},
        "writer_ids": ["caller_input"],
    }
    consumer["agents"]["PlannerAgent"]["variables"].append("research")
    _set_context(entries[0], producer)
    _set_context(entries[1], consumer)
    return payload, entries, context["workflows_spec"]


def _reviewed(specs, entries):
    selection = {"workflows": copy.deepcopy(specs)}
    return _Context({"workflows_spec": specs, "PatternSelection": selection,
                     "workflow_plan_review": {"status": "approved", "selection_hash": selection_fingerprint(selection)},
                     "pack_name": "ResearchPack", "chat_id": "chat", "app_id": "host", "user_id": "owner",
                     "workflow_bundle_results": _make_bundle_results(entries)})


@pytest.mark.asyncio
async def test_omitted_declarations_survive_metadata_archive_and_real_registry_loader(monkeypatch, tmp_path):
    payload, entries, specs = _case()
    producer = _context(entries[0])
    producer["definitions"]["result"].pop("writer_ids")
    _set_context(entries[0], producer)
    _file(entries[0], "tools.yaml")["content"] = yaml.safe_dump({"tools": [{
        "agent": "PlannerAgent", "tool_type": "Agent_Tool", "auto_tool_call": True, "bind_to_agent": False,
        "file": "save.py", "function": "save",
    }]})
    _file(entries[0], "structured_outputs.yaml")["content"] = yaml.safe_dump({
        "schema_version": "mozaiks.structured_outputs.v1",
        "models": {"Review": {"type": "model", "fields": {"title": {"type": "str", "description": "Title"}}}},
        "registry": {"PlannerAgent": "Review", "WorkerAgent": None, "ReviewerAgent": None},
    })
    roster = _file(entries[0], "agents.yaml")
    roster["content"] = roster["content"].replace("structured_outputs_required: false", "structured_outputs_required: true", 1)
    entries[0]["files"].append({"filename": "tools/save.py", "content": (
        "async def save(context_variables):\n"
        "    context_variables.set('result', {'title': context_variables.get('structured_output')['title']})\n"
    )})
    context = _reviewed(specs, entries)
    context.set("structured_output", payload)
    assert pack_metadata.record_pack_metadata(context) == {"outcome": "ready"}
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    for method in ("record_workflow_export", "record_workflow_artifacts"):
        monkeypatch.setattr(generate_and_download_module, method, AsyncMock())
    record = type("BuildRecord", (), {"id": "workflow-version"})()
    monkeypatch.setattr(generate_and_download_module, "_register_workflow_bundle_artifact_version", AsyncMock(return_value=record))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", AsyncMock(return_value={"status": "completed", "data": {}}))
    result = await generate_and_download_module.generate_and_download(
        DownloadRequest={"confirmation_only": False}, context_variables=context,
    )
    assert result["outcome"] == "ready", result
    with zipfile.ZipFile(Path(result["ui_files"][0]["path"])) as archive:
        archive.extractall(tmp_path / "restored")
    graph = load_global_pack_graph(tmp_path / "restored")
    configs = {e.id: {"context_variables": yaml.safe_load(
        (tmp_path / "restored" / e.id / "context_variables.yaml").read_bytes()
    )} for e in graph.workflows}
    validate_workflow_input_contracts(graph, configs)
    consumer = configs["DraftWorkflow"]["context_variables"]
    assert consumer["definitions"]["research"]["source"] == _projection()
    assert consumer["definitions"]["workflow_inputs"]["writer_ids"] == ["transition_router"]
    assert "workflow_inputs" not in consumer["agents"]["PlannerAgent"]["variables"]


@pytest.mark.parametrize("partial", [False, True])
def test_store_failure_splits_self_reference_and_repairs_only_unwritten_output(partial):
    _, entries, specs = _case()
    producer, consumer = map(_context, entries)
    output = producer["definitions"]["result"]
    output["source"] = {"type": "state", "default": {}}
    output.pop("writer_ids")
    if not partial:
        output.pop("persisted")
    root = {"type": "object", "model_visible": False, "source": _projection()}
    if partial:
        root.update(persisted=True, authority_class="closed_writer_routing_state", writer_ids=["transition_router"])
        consumer["definitions"]["result"] = {"source": {"type": "computed"}, "type": "object"}
    consumer["definitions"]["workflow_inputs"] = root
    consumer["agents"]["PlannerAgent"]["variables"] = ["tenant_id", "workflow_inputs"]
    _set_context(entries[0], producer)
    _set_context(entries[1], consumer)
    before = copy.deepcopy(entries)
    compiled = materialize_bundle_entries(entries, specs)
    assert entries == before and materialize_bundle_entries(compiled, specs) == compiled
    result = _context(compiled[1])
    assert result["definitions"]["workflow_inputs"] == {
        "type": "object", "source": {"type": "state"}, "authority_class": "closed_writer_routing_state",
        "persisted": True, "model_visible": False, "writer_ids": ["transition_router"],
    }
    assert result["definitions"]["research"] == {"source": _projection(), "type": "object", "model_visible": True}
    assert result["agents"]["PlannerAgent"]["variables"] == ["tenant_id", "research"]
    if partial:
        assert result["definitions"]["result"] == consumer["definitions"]["result"]
    context = _reviewed(specs, entries)
    gate = run_workflow_bundle_quality_gate(bundle_entries=entries, context_variables=context)
    assert not gate["passed"] and "tools.yaml" in gate["errors"][0]
    retry = prepare_workflow_bundle_repair(quality_gate=gate, bundle_entries=entries, context_variables=context)
    assert retry["failed_workflows"] == ["ResearchWorkflow"]
    assert "context_variables.yaml" in retry["repair_request"]


@pytest.mark.asyncio
async def test_multiple_inputs_resolve_exact_values_in_router_without_exposing_siblings():
    _, graph, configs, state, docs = fixture()
    entries = [{"workflow_name": w.id, "files": [{"filename": "context_variables.yaml", "content": yaml.safe_dump(
        configs[w.id]["context_variables"] if w.id != "C" else {"agents": {"Review": {"variables": ["b"]}}}
    )}]} for w in graph.workflows]
    specs = [{"name": "C", "depends_on": ["A", "B"], "inputs": [b.model_dump() for b in graph.workflows[-1].inputs]}]
    compiled = materialize_bundle_entries(entries[::-1], specs)
    consumer = _context(compiled[0])
    assert consumer["agents"]["Review"]["variables"] == ["b"]
    assert not consumer["definitions"]["a"]["model_visible"]
    configs["C"]["context_variables"] = consumer
    validate_workflow_input_contracts(graph, configs)
    snapshot = await resolve(configs, state, docs[::-1], graph)
    assert snapshot["workflow_inputs"]["inputs"]["b"]["source_chat_id"] == "chat_B"


def test_summary_is_an_object_even_though_the_producer_saves_a_string_id():
    _, entries, specs = _case()
    specs[1]["inputs"][0]["source"].update(kind="artifact", artifact_family="research", artifact_key="summary")
    producer = _context(entries[0])
    producer["definitions"]["result"]["type"] = "string"
    _set_context(entries[0], producer)
    assert run_workflow_bundle_quality_gate(bundle_entries=entries, expected_workflows=specs)["passed"]
    assert _context(materialize_bundle_entries(entries, specs)[1])["definitions"]["research"]["type"] == "object"


def test_preserves_explicit_field_only_projection_without_adding_full_value():
    _, entries, specs = _case()
    consumer = _context(entries[1])
    view = {"type": "string", "source": _projection("inputs.research.value.title")}
    consumer["definitions"]["headline"] = view
    consumer["agents"]["PlannerAgent"]["variables"] = ["headline"]
    _set_context(entries[1], consumer)
    assert run_workflow_bundle_quality_gate(bundle_entries=entries, expected_workflows=specs)["passed"]
    definitions = _context(materialize_bundle_entries(entries, specs)[1])["definitions"]
    assert "research" not in definitions and definitions["headline"] == view


@pytest.mark.parametrize("root", [
    {"writer_ids": ["agent_text"]}, {"model_visible": True}, {"persisted": False}, {"authorization": True},
    {"authority_class": "mutable_workflow_state"}, {"source": _projection("inputs.wrong.value")},
    {"source": _projection("inputs.research.value.private")}, {"source": {"type": "state", "default": {"a": 5}}},
    {"source": {"type": "config", "env_var": "SOME_VALUE"}}, {"source": {**_projection(), "collection": "foreign"}},
])
def test_conflicting_snapshot_fails_at_consumer(root):
    _, entries, specs = _case()
    consumer = _context(entries[1])
    consumer["definitions"]["workflow_inputs"] = {"type": "object", "source": {"type": "state"}, **root}
    _set_context(entries[1], consumer)
    gate = run_workflow_bundle_quality_gate(bundle_entries=entries, expected_workflows=specs)
    assert not gate["passed"]
    assert [w["workflow_name"] for w in gate["structure"]["workflows"] if w["errors"]] == ["DraftWorkflow"]


@pytest.mark.parametrize("name", ["workflow_inputs", "tenant_id", "api_key", "app_id", "structured_output"])
def test_reserved_or_occupied_projection_name_cannot_replace_other_state(name):
    _, entries, specs = _case()
    specs[1]["inputs"][0]["name"] = name
    with pytest.raises(ValueError):
        materialize_bundle_entries(entries, specs)


@pytest.mark.parametrize("change", ["key", "receipt", "removed", "absent"])
def test_review_drift_refuses_export(change):
    _, entries, specs = _case()
    context = _reviewed(specs, entries)
    if change == "key":
        context.get("PatternSelection")["workflows"][1]["inputs"][0]["source"]["context_key"] = "other"
    elif change == "receipt":
        context.get("workflow_plan_review")["status"] = "pending"
    elif change == "absent":
        context.set("workflow_plan_review", None)
        context.set("PatternSelection", None)
    else:
        specs[1]["inputs"] = []
    gate = run_workflow_bundle_quality_gate(bundle_entries=entries, context_variables=context)
    assert not gate["passed"]
    assert "Workflow inputs require the exact approved workflow plan review" in gate["errors"]


@pytest.mark.parametrize("defect", ["undeclared", "untyped", "unwritten_computed", "no_tool", "transient"])
def test_missing_producer_output_never_schedules_a_consumer_rewrite(defect):
    _, entries, specs = _case()
    producer = _context(entries[0])
    definition = producer["definitions"]["result"]
    if defect == "undeclared":
        producer["definitions"].pop("result")
    elif defect == "untyped":
        definition.pop("type")
    elif defect == "no_tool":
        definition["writer_ids"] = ["deterministic_tool"]
    elif defect == "transient":
        definition["persisted"] = False
    else:
        definition.pop("writer_ids")
        definition["source"] = {"type": "computed"}
    _set_context(entries[0], producer)
    context = _reviewed(specs, entries)
    gate = run_workflow_bundle_quality_gate(bundle_entries=entries[::-1], context_variables=context)
    assert not gate["passed"] and "context_variables.yaml" in gate["errors"][0]
    retry = prepare_workflow_bundle_repair(quality_gate=gate, bundle_entries=entries, context_variables=context)
    assert retry["failed_workflows"] == ["ResearchWorkflow"]


def test_caller_seeded_result_needs_no_save_tool_and_cannot_expose_root():
    _, entries, specs = _case()
    context = _reviewed(specs, entries)
    assert run_workflow_bundle_quality_gate(bundle_entries=entries, context_variables=context)["passed"]
    consumer = _context(entries[1])
    consumer["agents"]["PlannerAgent"]["variables"] = ["workflow_inputs"]
    _set_context(entries[1], consumer)
    gate = run_workflow_bundle_quality_gate(bundle_entries=entries, context_variables=context)
    assert not gate["passed"] and "never workflow_inputs" in gate["errors"][0]
