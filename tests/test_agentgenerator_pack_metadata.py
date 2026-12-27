"""A workflow registry crosses the typed tool boundary and survives export."""

from __future__ import annotations

import copy
import hashlib
import json
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.AgentGenerator.tools import pack_metadata
from factory_app.workflows.AgentGenerator.tools.pattern_selection import selection_fingerprint
from mozaiksai.core.workflow.context.authority import ContextAuthorityError
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.pack.config import load_global_pack_graph
from tests.test_agentgenerator_generate_and_download_collection import (
    _Context,
    _make_bundle_results,
    _minimal_workflow_files,
    _registry_context,
    generate_and_download_module,
)
from tests.test_agentgenerator_repair_writer_authority import _bridge, _graph
from tests.test_agentgenerator_repair_writer_authority import (
    runtime_tools as _runtime_tools_fixture,
)

runtime_tools = _runtime_tools_fixture


def _inputs():
    results = _make_bundle_results([
        {"workflow_name": name, "files": _minimal_workflow_files(name)}
        for name in ("ResearchWorkflow", "DraftWorkflow")
    ])
    specs = [{"name": "ResearchWorkflow", "depends_on": []}, {"name": "DraftWorkflow", "depends_on": ["ResearchWorkflow"]}]
    inputs = _registry_context(results, "ResearchPack", workflows_spec=specs)
    graph = copy.deepcopy(inputs["workflow_registry"])
    del graph["pack_name"], graph["version"]
    graph["description"] = "Research, then draft."
    graph["artifact_dependency_graph"] = '{"research": [], "draft": ["research"]}'
    for workflow in graph["workflows"]:
        del workflow["startup_mode"]
        workflow["description"] = workflow["id"]
        workflow["dependencies"] = [
            {"id": item, "scope": "app", "gating": "required", "reason": None}
            for item in workflow["dependencies"]
        ]
    graph["workflow_sequences"] = [{
        "id": "research_draft", "description": "Research before drafting.",
        "affected_declarative_families": ["research", "draft"],
        "steps": [{"workflows": ["ResearchWorkflow"], "transition": None}, {"workflows": ["DraftWorkflow"], "transition": None}],
    }]
    graph["entrypoints"] = [{
        "id": "research", "path": "/research", "label": "Research", "workflow": None,
        "transition": "start_research", "sequence": "research_draft", "requiresAuth": True,
        "order": 1, "meta": '{"title": "Research"}',
    }]
    graph["transitions"] = [{
        "id": "start_research", "transition_type": "user_choice_context", "route_to": None,
        "sequence": None, "ui": {"component": "LauncherScreen", "mode": "screen", "shell_mode": "focused", "props": '{"title": "Start"}'},
        "options": [{"id": "start", "route_to": "ResearchWorkflow", "sequence": "research_draft", "context_variables": '{"topic": "initial"}'}],
    }]
    entries = [value for key, value in results.items() if not key.startswith("_")]
    return {"PackMetadata": {"workflow_graph": graph}}, entries, inputs


def _compile(payload, entries, inputs):
    return pack_metadata.compile_pack_metadata(payload, bundle_entries=entries, workflows_spec=inputs["workflows_spec"], pack_name="ResearchPack")


def test_compiler_decodes_runtime_object_fields_and_preserves_topology():
    payload, entries, inputs = _inputs()
    before = copy.deepcopy(payload)
    registry = _compile(payload, entries, inputs)
    assert registry["artifact_dependency_graph"] == {"research": [], "draft": ["research"]}
    assert registry["entrypoints"][0]["meta"] == {"title": "Research"}
    assert registry["transitions"][0]["ui"]["props"] == {"title": "Start"}
    assert registry["transitions"][0]["options"][0]["context_variables"] == {"topic": "initial"}
    assert payload == before


def test_compiler_joins_by_workflow_id_and_revalidates_the_committed_startup_mode():
    payload, entries, inputs = _inputs()
    entries[0]["files"] = _minimal_workflow_files("ResearchWorkflow", startup_mode="UserDriven")
    entries.reverse()
    inputs["workflows_spec"].reverse()
    registry = _compile(payload, entries, inputs)
    assert registry["pack_name"] == "ResearchPack" and registry["version"] == 3
    assert {row["id"]: row["startup_mode"] for row in registry["workflows"]} == {
        "ResearchWorkflow": "UserDriven", "DraftWorkflow": "AgentDriven",
    }
    assert registry["workflows"][1]["dependencies"][0]["scope"] == "app"
    entries[1]["files"] = _minimal_workflow_files("ResearchWorkflow")
    with pytest.raises(ValueError, match="startup_mode"):
        pack_metadata.validate_workflow_registry(
            registry, bundle_entries=entries, workflows_spec=inputs["workflows_spec"], pack_name="ResearchPack",
        )


@pytest.mark.parametrize("defect", ["missing", "duplicate", "wrong_name", "invalid", "invalid_mode"])
def test_compiler_requires_one_valid_matching_orchestrator(defect):
    payload, entries, inputs = _inputs()
    files = entries[0]["files"]
    source = next(row for row in files if row["filename"] == "orchestrator.yaml")
    if defect == "missing":
        files.remove(source)
    elif defect == "duplicate":
        files.append(source.copy())
    elif defect == "wrong_name":
        source["content"] = source["content"].replace("ResearchWorkflow", "OtherWorkflow")
    elif defect == "invalid_mode":
        source["content"] = source["content"].replace("AgentDriven", "Mixed")
    else:
        source["content"] = "broken: ["
    with pytest.raises(ValueError, match="orchestrator"):
        _compile(payload, entries, inputs)


@pytest.mark.parametrize("source", ["approved", "generated", "metadata"])
def test_compiler_refuses_ambiguous_workflow_identity(source):
    payload, entries, inputs = _inputs()
    rows = {"approved": inputs["workflows_spec"], "generated": entries,
            "metadata": payload["PackMetadata"]["workflow_graph"]["workflows"]}[source]
    rows.append(copy.deepcopy(rows[0]))
    with pytest.raises(ValueError):
        _compile(payload, entries, inputs)


@pytest.mark.parametrize("pack_name", [None, "  "])
def test_compiler_requires_approved_pack_identity(pack_name):
    payload, entries, inputs = _inputs()
    with pytest.raises(ValueError, match="approved pack_name"):
        pack_metadata.compile_pack_metadata(
            payload, bundle_entries=entries, workflows_spec=inputs["workflows_spec"], pack_name=pack_name,
        )


def test_compiler_preserves_approved_inputs_and_validates_generated_projections():
    payload, entries, inputs = _inputs()
    binding = {"name": "research", "workflow": "ResearchWorkflow", "source": {"kind": "context", "context_key": "result"}}
    inputs["workflows_spec"][1]["inputs"] = [binding]
    producer = {"result": {"type": "object", "persisted": True, "model_visible": True, "source": {"type": "computed"}}}
    consumer = {"workflow_inputs": {"type": "object", "persisted": True, "model_visible": False,
                "authority_class": "closed_writer_routing_state", "writer_ids": ["transition_router"], "source": {"type": "state"}},
                "research": {"type": "object", "source": {"type": "data_reference", "required": True,
                "snapshot": {"context_key": "workflow_inputs", "path": "inputs.research.value"}}}}
    for entry, definitions in zip(entries, [producer, consumer], strict=True):
        context = next(item for item in entry["files"] if item["filename"] == "context_variables.yaml")
        context["content"] = yaml.safe_dump({"definitions": definitions})
    registry = _compile(payload, entries, inputs)
    assert registry["workflows"][1]["inputs"][0]["name"] == "research"
    inputs["workflows_spec"][1]["inputs"] = []
    with pytest.raises(ValueError, match="approved workflow plan"):
        pack_metadata.validate_workflow_registry(
            registry, bundle_entries=entries, workflows_spec=inputs["workflows_spec"], pack_name="ResearchPack",
        )
    inputs["workflows_spec"][1]["inputs"] = [binding]
    consumer.pop("research")
    next(item for item in entries[1]["files"] if item["filename"] == "context_variables.yaml")["content"] = yaml.safe_dump({"definitions": consumer})
    with pytest.raises(ValueError, match="without required consumer projections"):
        _compile(payload, entries, inputs)


@pytest.mark.parametrize("transition_prefix", [False, True])
def test_compiler_rejects_unlaunchable_initial_parallel_phase(transition_prefix):
    payload, entries, inputs = _inputs()
    inputs["workflows_spec"][1]["depends_on"] = []
    graph = payload["PackMetadata"]["workflow_graph"]
    graph["workflows"][1]["dependencies"] = []
    steps = [{"workflows": ["ResearchWorkflow", "DraftWorkflow"]}]
    if transition_prefix:
        steps.insert(0, {"transition": "start_research"})
    graph["workflow_sequences"][0]["steps"] = steps
    with pytest.raises(ValueError, match="serial seed workflow"):
        _compile(payload, entries, inputs)


@pytest.mark.parametrize("kind", ["context", "artifact"])
def test_pattern_plan_injects_explicit_producer_and_consumer_obligations(kind):
    from factory_app.workflows.AgentGenerator.tools.pattern_selection import pattern_selection

    source = {"kind": kind, "context_key": "approved_result"}
    if kind == "artifact":
        source.update(artifact_family="research", artifact_key="summary")
    producer = {"name": "ResearchWorkflow", "role": "primary", "description": "Research facts.", "pattern_id": 1,
                "pattern_name": "Pipeline", "initial_agent": "WorkflowBundleBuilderAgent", "initial_message": "Research.", "depends_on": []}
    consumer = {**producer, "name": "DraftWorkflow", "role": "supporting", "description": "Draft from research.",
                "depends_on": ["ResearchWorkflow"], "inputs": [{"name": "research", "workflow": "ResearchWorkflow", "source": source}]}
    context = _Context({})
    outcome = pattern_selection(PatternSelection={"pack_name": "Research Pack", "is_multi_workflow": True,
        "pack_partition_reason": "Research then draft.", "workflows": [producer, consumer]}, context_variables=context)
    assert outcome["outcome"] == "selected", outcome
    specs = detach(context.get("workflows_spec"))
    assert "[DECLARED DOWNSTREAM OUTPUT OBLIGATIONS]" in specs[0]["initial_message"]
    assert '"context_key": "approved_result"' in specs[0]["initial_message"]
    assert '"consumer_workflow": "DraftWorkflow"' in specs[0]["initial_message"]
    assert "context_variables.set" in specs[0]["initial_message"]
    assert "Factory supplies the hidden workflow_inputs" in specs[1]["initial_message"]
    assert "persisted: true" in specs[0]["initial_message"]
    assert "[DECLARED JOURNEY INPUTS]" in specs[1]["initial_message"]
    assert "inputs.<name>.value" in specs[1]["initial_message"]


@pytest.mark.parametrize("kind,fields", [
    ("condition", {"context_key": "choice", "routes": [{"match": None, "route_to": "ResearchWorkflow", "sequence": None}]}),
    ("confirm", {"confirm_route": "ResearchWorkflow", "cancel_route": "ResearchWorkflow"}),
    ("chat_session", {"route_to": "ResearchWorkflow"}),
    ("workflow_complete", {}),
])
def test_typed_metadata_can_emit_existing_runtime_transition_contracts(kind, fields):
    payload, entries, inputs = _inputs()
    transition = payload["PackMetadata"]["workflow_graph"]["transitions"][0]
    transition.update(transition_type=kind, options=[], **fields)
    if kind in {"condition", "chat_session"}:
        transition["ui"] = None
    registry = _compile(payload, entries, inputs)
    assert registry["transitions"][0]["transition_type"] == kind
    if kind == "condition":
        assert registry["transitions"][0]["routes"][0]["match"] is None


@pytest.mark.parametrize("change", [
    lambda graph: graph["workflows"].pop(),
    lambda graph: graph["workflows"][1].update(dependencies=[]),
    lambda graph: graph["workflows"][1]["dependencies"][0].update(gating="optional"),
    lambda graph: graph["workflows"][0].update(startup_mode="BackendOnly"),
    lambda graph: graph["entrypoints"][0].update(transition="missing"),
    lambda graph: graph["workflow_sequences"][0]["steps"].reverse(),
    lambda graph: graph.update(pack_name="ResearchPack"),
    lambda graph: graph.update(version=3),
    lambda graph: graph["workflows"][0].update(inputs=[]),
    lambda graph: graph["workflows"][0].update(startup_mode="AgentDriven"),
    lambda graph: graph.update(artifact_dependency_graph='{"draft": ["missing"]}'),
    lambda graph: graph.update(artifact_dependency_graph='{"research": ["draft"], "draft": ["research"]}'),
    lambda graph: graph["workflow_sequences"][0].update(affected_declarative_families=["invented"]),
])
def test_compiler_rejects_omitted_invented_and_inconsistent_references(change):
    payload, entries, inputs = _inputs()
    change(payload["PackMetadata"]["workflow_graph"])
    with pytest.raises(ValueError):
        _compile(payload, entries, inputs)


@pytest.mark.parametrize("encoded", ['[]', '{"x": 1, "x": 2}', '{"x": NaN}', '{broken'])
def test_compiler_rejects_nonobjects_ambiguous_and_nonjson_values(encoded):
    payload, entries, inputs = _inputs()
    payload["PackMetadata"]["workflow_graph"]["entrypoints"][0]["meta"] = encoded
    with pytest.raises(ValueError):
        _compile(payload, entries, inputs)


def test_registry_writer_requires_deterministic_tool_authority():
    payload, entries, inputs = _inputs()
    context, _ = _bridge(active=False, pack_name="ResearchPack", workflows_spec=inputs["workflows_spec"],
                         workflow_bundle_results=_make_bundle_results(entries), structured_output=payload)
    with pytest.raises(ContextAuthorityError):
        pack_metadata.record_pack_metadata(context)
    assert context.get("workflow_registry") is None


@pytest.mark.asyncio
async def test_real_metadata_auto_tool_commits_registry_before_download(runtime_tools):
    payload, entries, inputs = _inputs()
    context, policy = _bridge(active=False, pack_name="ResearchPack", workflows_spec=inputs["workflows_spec"],
                             workflow_bundle_results=_make_bundle_results(entries))
    await runtime_tools.handle_tool_dispatch({
        "agent_name": "PackMetadataAgent", "model_name": "PackMetadataOutput", "auto_tool_call": True,
        "structured_data": payload, "context": {"workflow_name": "AgentGenerator", "app_id": "app-repair", "chat_id": "chat-repair"},
        "turn_idempotency_key": "metadata-1", "_pattern_context_ref": context,
    })
    assert detach(context.get("workflow_registry")) == _compile(payload, entries, inputs)
    assert context.get("workflow_registry_outcome") == "ready"
    assert _graph(policy) is not None
    from mozaiksai.core.workflow.execution.network_graph import resolve_next_agent

    assert resolve_next_agent(_graph(policy), current_agent_name="PackMetadataAgent", context_variables=context.snapshot()) == "DownloadAgent"


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["producer_output", "malformed_yaml", "consumer_yaml"])
async def test_metadata_auto_tool_repairs_worker_contracts_before_retrying_metadata(runtime_tools, monkeypatch, defect):
    from mozaiksai.core.workflow.execution.network_graph import resolve_next_agent

    payload, entries, inputs = _inputs()
    if defect == "producer_output":
        binding = {"name": "research", "workflow": "ResearchWorkflow",
                   "source": {"kind": "context", "context_key": "research_result"}}
        inputs["workflows_spec"][1]["inputs"] = [binding]
        definitions = [
            {"research_result": {"type": "object", "persisted": True, "model_visible": True,
                                 "writer_ids": ["caller_input"], "source": {"type": "state", "default": {}}}},
            {"workflow_inputs": {"type": "object", "persisted": True, "model_visible": False,
                                 "authority_class": "closed_writer_routing_state",
                                 "writer_ids": ["transition_router"], "source": {"type": "state", "default": {}}},
             "research": {"type": "object", "source": {"type": "data_reference", "required": True,
                          "snapshot": {"context_key": "workflow_inputs", "path": "inputs.research.value"}}}},
        ]
        for entry, added in zip(entries, definitions, strict=True):
            context_file = next(item for item in entry["files"] if item["filename"] == "context_variables.yaml")
            document = yaml.safe_load(context_file["content"])
            document["definitions"].update(added)
            context_file["content"] = yaml.safe_dump(document)
    valid_entries = copy.deepcopy(entries)
    filename = "context_variables.yaml" if defect == "producer_output" else "orchestrator.yaml"
    broken_entry = entries[1] if defect == "consumer_yaml" else entries[0]
    broken_file = next(item for item in broken_entry["files"] if item["filename"] == filename)
    if defect == "producer_output":
        document = yaml.safe_load(broken_file["content"])
        document["definitions"]["research_result"]["persisted"] = False
        broken_file["content"] = yaml.safe_dump(document)
    else:
        broken_file["content"] = "workflow_name: [broken"
    selection = {"workflows": inputs["workflows_spec"]}
    context, policy = _bridge(
        active=False, pack_name="ResearchPack", workflows_spec=inputs["workflows_spec"], PatternSelection=selection,
        workflow_plan_review={"status": "approved", "selection_hash": selection_fingerprint(selection)},
        workflow_bundle_results=_make_bundle_results(entries), workflow_bundle_repair_count=0,
        workflow_bundle_repair_original_workflows_spec=[], workflow_bundle_repair_failure_fingerprint=None,
    )
    await runtime_tools.handle_tool_dispatch({
        "agent_name": "PackMetadataAgent", "model_name": "PackMetadataOutput", "auto_tool_call": True,
        "structured_data": payload, "context": {"workflow_name": "AgentGenerator", "app_id": "app-repair", "chat_id": "chat-repair"},
        "turn_idempotency_key": f"metadata-worker-{defect}", "_pattern_context_ref": context,
    })
    assert context.get("workflow_registry") is None
    assert context.get("workflow_registry_outcome") == "needs_revision"
    assert context.get("workflow_registry_attempts") == 0
    assert context.get("workflow_bundle_repair_count") == 1
    failed = list(context.get("workflow_bundle_repair_failed_workflows"))
    if defect == "consumer_yaml":
        assert failed == ["DraftWorkflow"]
    else:
        assert "ResearchWorkflow" in failed
    assert resolve_next_agent(_graph(policy), current_agent_name="PackMetadataAgent", context_variables=context.snapshot()) == "PackBuildCoordinator"
    if defect == "producer_output":
        assert "persisted informational output" in context.get("workflow_bundle_repair_request")
    else:
        assert "orchestrator.yaml" in context.get("workflow_bundle_repair_request")

    from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
    from mozaiksai.core.ports.orchestration import RunStatus
    from mozaiksai.core.workflow import task_batches

    calls = []

    async def repair_worker(self, request):
        calls.append(request)
        workflow_name = request.context_variables["current_task"]["name"]
        entry = next(entry for entry in valid_entries if entry["workflow_name"] == workflow_name)
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output={
            "workflow_name": workflow_name, "pattern_id": 1, "pattern_name": "Pipeline",
            "agent_message": "Repaired generated workflow.", "files": entry["files"],
        })

    monkeypatch.setattr(task_batches.AG2TaskBatchRunner, "run", repair_worker)
    batch_context = detach(context.snapshot())
    await task_batches.execute_task_batches_for_trigger(
        workflow_name="AgentGenerator", trigger_agent="PackBuildCoordinator",
        batches_config=task_batches.load_task_batches_config("AgentGenerator"),
        agents={"WorkflowBundleBuilderAgent": object()}, context_variables=batch_context,
        fresh_agents_per_task=False,
    )
    assert batch_context["workflow_bundle_status"] == "completed"
    assert {call.context_variables["current_task"]["name"] for call in calls} == set(failed)
    for call in calls:
        assert call.prompt.count("[WORKFLOW BUNDLE REPAIR REQUEST]") == 1
        assert call.context_variables["current_task"]["initial_message"] in call.prompt
        assert "The response `task_id` MUST" not in call.prompt
    if defect == "consumer_yaml":
        task = calls[0].context_variables["current_task"]
        assert task["depends_on"] == []
        preserved = json.loads(task["initial_message"].split("[PRESERVED PREDECESSOR CONTRACTS]\n")[1])
        assert list(preserved) == ["ResearchWorkflow"]
        expected_files = [file for file in valid_entries[0]["files"] if file["filename"] in {
            "context_variables.yaml", "orchestrator.yaml", "structured_outputs.yaml",
        }]
        assert preserved["ResearchWorkflow"]["files"] == expected_files
    repaired_context, repaired_policy = _bridge(**batch_context)
    from mozaiksai.core.workflow.agents.factory import _wrap_tool_with_context

    _wrap_tool_with_context(pack_metadata.check_workflow_batch, repaired_context)()
    assert repaired_context.get("workflow_bundle_repair_status") == "passed"
    assert repaired_context.get("workflow_bundle_repair_merge_result")["status"] == "merged"
    assert detach(repaired_context.get("workflows_spec")) == inputs["workflows_spec"]
    await runtime_tools.handle_tool_dispatch({
        "agent_name": "PackMetadataAgent", "model_name": "PackMetadataOutput", "auto_tool_call": True,
        "structured_data": payload, "context": {"workflow_name": "AgentGenerator", "app_id": "app-repair", "chat_id": "chat-repair"},
        "turn_idempotency_key": f"metadata-after-repair-{defect}", "_pattern_context_ref": repaired_context,
    })
    assert repaired_context.get("workflow_registry_outcome") == "ready"
    assert repaired_context.get("workflow_registry_attempts") == 1
    assert resolve_next_agent(_graph(repaired_policy), current_agent_name="PackMetadataAgent", context_variables=repaired_context.snapshot()) == "DownloadAgent"


@pytest.mark.asyncio
async def test_metadata_rejection_clears_prior_registry_and_exhausts_declared_retry_budget(runtime_tools):
    from mozaiksai.core.workflow.execution.network_graph import resolve_next_agent

    payload, entries, inputs = _inputs()
    context, policy = _bridge(
        active=False, pack_name="ResearchPack", workflows_spec=inputs["workflows_spec"],
        workflow_bundle_results=_make_bundle_results(entries), workflow_registry=_compile(payload, entries, inputs),
    )
    payload["PackMetadata"]["workflow_graph"]["entrypoints"][0]["transition"] = "missing"
    for attempt in range(1, 4):
        await runtime_tools.handle_tool_dispatch({
            "agent_name": "PackMetadataAgent", "model_name": "PackMetadataOutput", "auto_tool_call": True,
            "structured_data": payload, "context": {"workflow_name": "AgentGenerator", "app_id": "app-repair", "chat_id": "chat-repair"},
            "turn_idempotency_key": f"metadata-invalid-{attempt}", "_pattern_context_ref": context,
        })
        assert context.get("workflow_registry") is None
        assert "missing" in context.get("workflow_registry_feedback")
        assert context.get("workflow_registry_attempts") == attempt
        expected = "PackMetadataAgent" if attempt < 3 else "terminate"
        assert resolve_next_agent(_graph(policy), current_agent_name="PackMetadataAgent", context_variables=context.snapshot()) == expected


def test_export_refuses_missing_registry_before_writing_or_showing_ui(monkeypatch, tmp_path):
    import asyncio

    _, entries, inputs = _inputs()
    context = _Context({**inputs, "workflow_registry": None, "workflow_bundle_results": _make_bundle_results(entries),
                        "pack_name": "ResearchPack", "chat_id": "chat", "app_id": "host", "user_id": "owner"})
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "_register_workflow_bundle_artifact_version", AsyncMock())
    result = asyncio.run(generate_and_download_module.generate_and_download(context_variables=context))
    assert result["outcome"] == "blocked"
    assert context.get("workflow_bundle_validation_status") == "failed"
    assert "metadata is missing" in result["message"]
    assert not (tmp_path / "generated").exists()
    generate_and_download_module.use_ui_tool.assert_not_awaited()
    generate_and_download_module._register_workflow_bundle_artifact_version.assert_not_awaited()


def test_registry_archive_roundtrips_through_the_real_loader_and_records_digest(monkeypatch, tmp_path):
    import asyncio

    payload, entries, inputs = _inputs()
    registry = _compile(payload, entries, inputs)
    context = _Context({**inputs, "workflow_registry": registry, "workflow_bundle_results": _make_bundle_results(entries),
                        "pack_name": "ResearchPack", "chat_id": "chat", "app_id": "host", "user_id": "owner"})
    register = AsyncMock(return_value=type("BuildRecord", (), {"id": "workflow-version"})())
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    for method in ("record_workflow_export", "record_workflow_artifacts"):
        monkeypatch.setattr(generate_and_download_module, method, AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "_register_workflow_bundle_artifact_version", register)
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", AsyncMock(return_value={"status": "completed", "data": {}}))
    result = asyncio.run(generate_and_download_module.generate_and_download(
        DownloadRequest={"confirmation_only": False}, context_variables=context,
    ))
    assert result["outcome"] == "ready"
    archive_path = Path(result["ui_files"][0]["path"])
    with zipfile.ZipFile(archive_path) as archive:
        raw = archive.read(pack_metadata.REGISTRY_PATH)
        archive.extractall(tmp_path / "restored")
    assert json.loads(raw) == registry
    assert raw == (archive_path.parent / pack_metadata.REGISTRY_PATH).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == pack_metadata.registry_sha256(registry)
    assert register.call_args.kwargs["workflow_registry"] == registry
    loaded = load_global_pack_graph(tmp_path / "restored")
    assert [entry.id for entry in loaded.workflows] == ["ResearchWorkflow", "DraftWorkflow"]
    assert loaded.journeys[0].steps[1].workflows == ["DraftWorkflow"]


@pytest.mark.parametrize("pack_name", [None, 7])
def test_missing_typed_pack_name_blocks_before_archive_or_artifact_writes(monkeypatch, tmp_path, pack_name):
    import asyncio

    payload, entries, inputs = _inputs()
    registry = _compile(payload, entries, inputs)
    context = _Context({**inputs, "workflow_registry": registry, "workflow_bundle_results": _make_bundle_results(entries),
                        "pack_name": pack_name, "chat_id": "chat", "app_id": "host", "user_id": "owner"})
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "_register_workflow_bundle_artifact_version", AsyncMock())
    result = asyncio.run(generate_and_download_module.generate_and_download(context_variables=context))
    assert result["outcome"] == "blocked"
    assert "approved pack_name" in result["message"]
    assert context.get("workflow_bundle_validation_status") == "failed"
    assert not (tmp_path / "generated").exists()
    generate_and_download_module.use_ui_tool.assert_not_awaited()
    generate_and_download_module._register_workflow_bundle_artifact_version.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [
    {"workflow_name": "ListingReview"}, {"pattern_id": 9}, {"workflow_name": "ListingReview", "pattern_id": 9},
])
async def test_parallel_workflows_correct_only_the_wrong_bundle_before_consumer(monkeypatch, drift):
    from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
    from mozaiksai.core.ports.orchestration import RunStatus
    from mozaiksai.core.workflow import task_batches
    from tests.fixtures.commerce_workflows import commerce_workflow_fixture

    fixture = commerce_workflow_fixture()
    entries = {entry["workflow_name"]: entry for entry in fixture["bundle_entries"]}
    calls = {name: [] for name in entries}

    async def worker(self, request):
        name = request.task_id
        calls[name].append(request)
        output = copy.deepcopy(entries[name])
        if name == "PaidOrderReview" and len(calls[name]) == 1:
            output.update(drift)
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output=output)

    monkeypatch.setattr(task_batches.AG2TaskBatchRunner, "run", worker)
    context = {"workflows_spec": fixture["workflows_spec"]}
    await task_batches.execute_task_batches_for_trigger(
        workflow_name="AgentGenerator", trigger_agent="PackBuildCoordinator",
        batches_config=task_batches.load_task_batches_config("AgentGenerator"),
        agents={"WorkflowBundleBuilderAgent": object()}, context_variables=context, fresh_agents_per_task=False,
    )
    assert {name: len(reqs) for name, reqs in calls.items()} == {"ListingReview": 1, "PaidOrderReview": 2, "Fulfillment": 1}
    retry = calls["PaidOrderReview"][1].prompt
    assert "[REJECTED TASK OUTPUT]" in retry
    assert all(f"{field} must match the assigned" in retry for field in drift)
    consumer = calls["Fulfillment"][0]
    assert '"workflow_name":"name"' in consumer.prompt.splitlines()[-2]
    envelope = json.loads(consumer.prompt.splitlines()[-1])
    assert set(envelope["dependency_task_outputs"]) == {"PaidOrderReview"}
    producer = envelope["dependency_task_outputs"]["PaidOrderReview"]
    assert "_ag2_task_lifecycle" not in producer
    assert producer["workflow_name"] == "PaidOrderReview"
    assert producer["pattern_id"] == entries["PaidOrderReview"]["pattern_id"]
    assert producer["files"] == entries["PaidOrderReview"]["files"]
    assert envelope["current_task"]["inputs"] == fixture["workflows_spec"][2]["inputs"]
    assert "_ag2_task_lifecycle" in consumer.context_variables["dependency_task_outputs"]["PaidOrderReview"]
