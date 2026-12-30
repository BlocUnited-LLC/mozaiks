"""Page answer agents receive the selected inputs independently of prior quotes."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from ag2 import Context, MemoryStream
from ag2.events import ModelRequest, ModelResponse

from factory_app.workflows._shared.workflow_integration import (
    extract_workflow_integration_metadata_from_bundle_entries,
    workflow_integration_metadata_from_artifact,
)
from factory_app.workflows.AgentGenerator.tools import mermaid_sequence_diagram as review
from factory_app.workflows.AgentGenerator.tools.pack_metadata import (
    compile_pack_metadata,
    confirm_workflow_batch,
    validate_workflow_registry,
)
from factory_app.workflows.AgentGenerator.tools.pattern_selection import (
    page_requests,
    pattern_selection,
    selection_fingerprint,
)
from factory_app.workflows.AgentGenerator.tools.workflow_quality_gate import (
    expected_workflows_from_context,
    materialize_bundle_entries,
    merge_workflow_bundle_repair_results,
    prepare_workflow_bundle_repair,
    run_workflow_bundle_quality_gate,
)
from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
from mozaiksai.core.session.launcher import validate_context_for_workflow
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.adapter import create_context_container
from mozaiksai.core.workflow.context.authority import ContextAuthorityError
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.context.variables import _load_context_async
from mozaiksai.core.workflow.execution.middleware import build_prompt_middleware
from mozaiksai.core.workflow.execution.run_bootstrap import merge_persisted_extra_context
from mozaiksai.core.workflow.workflow_manager import workflow_manager

PAGE = {"route": "/batches", "module_id": "tiles", "collection": "batches", "fields": ["observation", "accepted"]}
FLOW = "CompareFinish"
ACTOR = "CompareAgent"


def design():
    surface = {
        "surface_id": "comparison", "label": "Compare finishes", "surface_kind": "workflow", "owner": "app",
        "source_capability_packs": [], "primary_entities": [], "owned_pages": [], "page_input": PAGE,
        "owned_mutations": [], "events_emitted": [], "workflow_triggers": [], "integrations": [], "notes": None,
    }
    collection = {
        "name": "batches", "scope": "app", "entity": "batch", "tenancy": "app_wide", "owner_field": None,
        "fields": [{"name": "observation", "type": "string"}, {"name": "accepted", "type": "integer"},
                   {"name": "private_notes", "type": "string"}],
    }
    return create_context_container({
        "design_surface_map": {"surfaces": [surface]},
        "data_contract": {"surfaces": [{"surface_id": "tiles", "surface_kind": "module", "collections": [collection]}]},
    })


def selection():
    return {"pack_name": "TileReview", "pack_partition_reason": None, "is_multi_workflow": False, "workflows": [{
        "name": FLOW, "role": "primary", "description": "Compare the selected batch.", "pattern_id": 1,
        "design_surface_id": "comparison", "pattern_name": "Pipeline", "initial_agent": "WorkflowBundleBuilderAgent",
        "initial_message": "Compare the finish.", "depends_on": [],
    }]}


def test_page_request_rejects_a_different_review_even_when_fields_match():
    ctx = design()
    ctx.set("design_docs_artifact_version_id", "requested")
    ctx.set("design_docs_artifact", {"_id": "unrelated"})
    with pytest.raises(ValueError, match="same reviewed DesignDocs"):
        page_requests(selection()["workflows"], ctx)
    ctx.set("design_docs_build_artifact", {"_id": "requested"})
    assert page_requests(selection()["workflows"], ctx)[FLOW]["page_input"] == PAGE


def reviewed(plan=None):
    context = design()
    result = pattern_selection(PatternSelection=plan or selection(), context_variables=context)
    assert result["outcome"] == "selected", result
    plan = detach(context.get("PatternSelection"))
    context.set("workflow_plan_review", {
        "status": "approved", "selection_hash": selection_fingerprint(plan),
        "page_requests": page_requests(plan["workflows"], context),
    })
    return context


def test_dispatch_checks_the_reviewed_page_route_before_starting_workers():
    context = reviewed()
    assert confirm_workflow_batch(context)
    surfaces = detach(context.get("design_surface_map"))
    surfaces["surfaces"][0]["page_input"]["route"] = "/other-batches"
    context.set("design_surface_map", surfaces)
    with pytest.raises(ValueError, match="approved"):
        confirm_workflow_batch(context)


def documents(*, event=False):
    return {
        "orchestrator.yaml": {
            "schema_version": "mozaiks.orchestrator.v1", "workflow_name": FLOW,
            "workflow_startup_mode": "BackendOnly" if event else "UserDriven", "initial_agent": ACTOR,
            "initial_message": "Suggest one visual comparison based on the batch observation.",
            "triggers": [{"type": "event", "event": "domain.tiles.comparison_requested",
                          "capability_id": "compare_finish", "description": "Suggest a finish comparison for the tiles."}]
            if event else [],
        },
        "agents.yaml": {"agents": [{"name": ACTOR, "system_message": "Suggest a focused comparison.",
                                    "structured_outputs_required": True}]},
        "context_variables.yaml": {
            "definitions": {"event_payload": {"type": "object", "model_visible": True,
                                              "source": {"type": "external", "default": {}}}},
            "agents": {ACTOR: {"variables": ["event_payload"]}},
        } if event else {"definitions": {}, "agents": {}},
        "transition_graph.yaml": {"transition_rules": [
            {"source_agent": ACTOR, "target_agent": "terminate", "transition_type": "after_turn"},
        ]},
        "structured_outputs.yaml": {"schema_version": "mozaiks.structured_outputs.v1", "registry": {ACTOR: "Advice"},
                                    "models": {"Advice": {"type": "model", "fields": {
                                        "agent_message": {"type": "str"}, "confidence": {"type": "float"},
                                    }}}},
        "tools.yaml": {"tools": []}, "middleware.yaml": {"prompt_middleware": []},
        "ui_config.yaml": {"visual_agents": [] if event else [ACTOR]},
    }


def bundle(docs):
    return {"workflow_name": docs["orchestrator.yaml"]["workflow_name"], "files": [
        {"filename": name, "content": yaml.safe_dump(value)} for name, value in docs.items()
    ]}


def test_scoped_repair_restores_untouched_page_workflow_before_checking_all_inputs():
    plan = selection()
    plan["is_multi_workflow"] = True
    plan["workflows"].append({
        **plan["workflows"][0], "name": "Summarize", "role": "supporting", "design_surface_id": None,
        "description": "Summarize notes.", "initial_message": "Summarize the notes.",
    })
    context = reviewed(plan)
    original = detach(context.get("workflows_spec"))
    comparison = bundle(documents())
    docs = documents()
    docs["orchestrator.yaml"]["workflow_name"] = "Summarize"
    summary = bundle(docs)
    del docs["ui_config.yaml"]
    broken = bundle(docs)
    context.set("workflow_bundle_results", {FLOW: comparison, "Summarize": broken})
    entries = [comparison, broken]
    gate = run_workflow_bundle_quality_gate(bundle_entries=entries, context_variables=context)
    repair = prepare_workflow_bundle_repair(quality_gate=gate, bundle_entries=entries, context_variables=context)
    assert repair["failed_workflows"] == ["Summarize"]
    assert [item["name"] for item in context.get("workflows_spec")] == ["Summarize"]

    context.set("workflow_bundle_results", {"Summarize": summary, FLOW: {"workflow_name": FLOW, "files": []}})
    with pytest.raises(ValueError, match="repair results must match"):
        merge_workflow_bundle_repair_results(context)

    context.set("workflow_bundle_results", {"Summarize": summary})
    assert merge_workflow_bundle_repair_results(context)["repaired_workflows"] == ["Summarize"]
    merged = detach(context.get("workflow_bundle_results"))
    assert merged[FLOW] == comparison and merged["Summarize"] == summary
    assert detach(context.get("workflows_spec")) == original
    entries = [merged[FLOW], merged["Summarize"]]
    assert run_workflow_bundle_quality_gate(bundle_entries=entries, context_variables=context)["passed"]
    assert expected_workflows_from_context(context)[0]["page_input"] == PAGE

    context.set("workflows_spec", original[1:])
    with pytest.raises(ValueError, match="Assign page_input surface 'comparison'"):
        expected_workflows_from_context(context)


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [True, False])
async def test_selected_input_survives_session_replay_into_the_ag2_request(monkeypatch, event):
    context = None if event else reviewed()
    candidate = bundle(documents(event=event))
    original = deepcopy(candidate)
    gate = run_workflow_bundle_quality_gate(bundle_entries=[candidate], context_variables=context)
    assert gate["passed"], gate["errors"]
    specs = expected_workflows_from_context(context)
    compiled, = materialize_bundle_entries([candidate], specs)
    assert candidate == original and materialize_bundle_entries([compiled], specs) == [compiled]
    config = {file["filename"].removesuffix(".yaml"): yaml.safe_load(file["content"]) for file in compiled["files"]}
    assert config["tools"]["tools"] == []
    assert "result_write_plans" not in compiled
    monkeypatch.setattr(workflow_manager, "get_config", lambda name: config)
    prompts = []

    async def capture(_events, call_context):
        prompts.append("\n".join(call_context.prompt))
        return ModelResponse()

    for label, observation, count in [("Cloud", "cobalt rim", 6), ("Reed", "brush marks", 0)]:
        fields = {"observation": observation, "accepted": count}
        seed = {"event_payload": fields} if event else fields
        admitted = validate_context_for_workflow(FLOW, seed, writer_id="transition_router" if event else "caller_input")
        assert admitted == seed
        if event:
            with pytest.raises(ContextAuthorityError):
                validate_context_for_workflow(FLOW, seed, writer_id="caller_input")
        store = SimpleNamespace(_coll=AsyncMock(return_value=SimpleNamespace(
            find_one=AsyncMock(return_value={**admitted, "user_id": "demo", "private_notes": "keep private"}),
        )))
        extras = await AG2PersistenceManager.fetch_chat_session_extra_context(
            store, chat_id=label, app_id="test-app", user_id="demo", workflow_name=FLOW,
        )
        runtime = await _load_context_async(FLOW, "test-app", persisted_context=extras)
        merge_persisted_extra_context(runtime, extras)
        assert all(runtime.get(key) == value for key, value in seed.items())
        build = build_prompt_middleware(
            middleware_functions=[], agent_name=ACTOR, base_system_message="Suggest a comparison.",
            context_bridge=ContextVariablesBridge(runtime.snapshot()),
            context_variables=config["context_variables"]["agents"][ACTOR]["variables"],
        )
        call = Context(MemoryStream(), prompt=["initial"], variables={})
        await build(ModelRequest("continue"), call).on_llm_call(capture, [], call)
    assert "cobalt rim" in prompts[0] and "brush marks" not in prompts[0]
    assert "brush marks" in prompts[1] and "cobalt rim" not in prompts[1]
    assert all("keep private" not in prompt for prompt in prompts)


def _answer_chain():
    docs = documents()
    for name in ("Verify", "Explain"):
        docs["agents.yaml"]["agents"].append({
            "name": name, "system_message": "Check the observation.", "structured_outputs_required": True,
        })
        docs["context_variables.yaml"]["agents"][name] = {"variables": []}
        docs["structured_outputs.yaml"]["registry"][name] = "Advice"
    docs["transition_graph.yaml"]["transition_rules"] = [
        {"source_agent": source, "target_agent": target, "transition_type": "after_turn"}
        for source, target in [(ACTOR, "Verify"), ("Verify", "Explain"), ("Explain", "terminate")]
    ]
    docs["ui_config.yaml"]["visual_agents"] = ["Explain"]
    return docs


@pytest.mark.asyncio
async def test_verification_and_answer_see_original_fields_even_when_prior_agent_only_quotes_fragments():
    context = reviewed()
    candidate = bundle(_answer_chain())
    gate = run_workflow_bundle_quality_gate(bundle_entries=[candidate], context_variables=context)
    assert gate["passed"], gate["errors"]
    specs = expected_workflows_from_context(context)
    compiled, = materialize_bundle_entries([candidate], specs)
    assert materialize_bundle_entries([compiled], specs) == [compiled]
    views = yaml.safe_load(next(f["content"] for f in compiled["files"]
                                if f["filename"] == "context_variables.yaml"))["agents"]
    observation = "Cobalt rim, with an unquoted second firing on the reverse."
    bridge = ContextVariablesBridge({"observation": observation, "accepted": 12, "private_notes": "other batch"})
    prompts = []

    async def capture(_events, call_context):
        prompts.append("\n".join(call_context.prompt))
        return ModelResponse()

    for name in (ACTOR, "Verify", "Explain"):
        build = build_prompt_middleware(
            middleware_functions=[], agent_name=name, base_system_message="Check the observation.",
            context_bridge=bridge, context_variables=views[name]["variables"],
        )
        call = Context(MemoryStream(), prompt=["Cobalt rim"], variables={})
        await build(ModelRequest("continue"), call).on_llm_call(capture, [], call)
        assert observation in prompts[-1] and "12" in prompts[-1], name
        assert "other batch" not in prompts[-1]


def test_page_views_follow_successful_branches_and_preserve_other_variables():
    docs = _answer_chain()
    docs["agents.yaml"]["agents"].extend([
        {"name": name, "system_message": "Respond.", "structured_outputs_required": False}
        for name in ("Alternative", "Failed", "Detached", "Remote")
    ])
    docs["agents.yaml"]["agents"].append({"name": "LocalTool", "reply_tool": "check", "structured_outputs_required": False})
    docs["a2a.yaml"] = {"agents": [{"name": "Remote", "url": "https://example.invalid/agent"}]}
    rules = docs["transition_graph.yaml"]["transition_rules"]
    rules.extend([
        {"source_agent": ACTOR, "target_agent": name, "transition_type": "condition",
         "condition_type": "context_equals", "condition_key": "phase", "condition_value": name}
        for name in ("Failed", "Alternative")
    ])
    rules.extend([
        {"source_agent": "Failed", "target_agent": "terminate", "termination_reason": "workflow_failed",
         "transition_type": "after_turn"},
        {"source_agent": "Verify", "target_agent": ACTOR, "transition_type": "condition",
         "condition_type": "context_equals", "condition_key": "phase", "condition_value": "repeat"},
    ])
    for source, target in (("Detached", "Explain"), ("Alternative", "LocalTool"),
                           ("LocalTool", "Remote"), ("Remote", "Explain")):
        rules.append({"source_agent": source, "target_agent": target, "transition_type": "after_turn"})
    config = docs["context_variables.yaml"]
    config["definitions"]["phase"] = {"source": {"type": "computed"}, "type": "string"}
    config["agents"]["Verify"]["variables"] = ["phase", "observation"]
    # A YAML anchor can share an initially empty view with an unrelated agent.
    config["agents"]["Failed"] = config["agents"]["Explain"]
    specs = expected_workflows_from_context(reviewed())
    compiled, = materialize_bundle_entries([bundle(docs)], specs)
    views = yaml.safe_load(next(f["content"] for f in compiled["files"]
                                if f["filename"] == "context_variables.yaml"))["agents"]
    assert set(views) == {ACTOR, "Verify", "Explain", "Alternative", "Failed"}
    assert views["Failed"]["variables"] == []
    assert views["Verify"]["variables"] == ["phase", "observation", "accepted"]
    assert views["Alternative"]["variables"] == PAGE["fields"]

    config["agents"]["Failed"] = {"variables": ["observation"]}
    with pytest.raises(ValueError, match="Failed cannot read page inputs"):
        materialize_bundle_entries([bundle(docs)], specs)


def test_page_verifier_can_be_reached_through_a_compiled_tool_outcome():
    docs = _answer_chain()
    docs["transition_graph.yaml"]["transition_rules"].pop(0)
    docs["tools.yaml"]["tools"].append({
        "agent": ACTOR, "file": "tools/check.py", "function": "check", "tool_type": "Agent_Tool",
    })
    candidate = bundle(docs)
    candidate["files"].append({
        "filename": "tools/check.py",
        "content": "async def check(agent_message: str, confidence: float, context_variables=None):\n"
                   "    return {'status': 'ready'}\n",
    })
    candidate["outcome_plans"] = [{
        "agent": ACTOR, "function": "check", "context_key": "check_status", "attempts_key": "check_attempts",
        "error_value": "blocked", "routes": [
            {"value": "ready", "target_agent": "Verify"},
            {"value": "blocked", "target_agent": "terminate", "termination_reason": "workflow_failed"},
        ],
    }]
    context = reviewed()
    gate = run_workflow_bundle_quality_gate(bundle_entries=[candidate], context_variables=context)
    assert gate["passed"], gate["errors"]
    specs = expected_workflows_from_context(context)
    compiled, = materialize_bundle_entries([candidate], specs)
    assert materialize_bundle_entries([compiled], specs) == [compiled]
    views = yaml.safe_load(next(f["content"] for f in compiled["files"]
                                if f["filename"] == "context_variables.yaml"))["agents"]
    assert views["Verify"]["variables"] == PAGE["fields"]


def test_page_request_requires_a_reachable_successful_answer():
    docs = _answer_chain()
    docs["transition_graph.yaml"]["transition_rules"][0].update(
        target_agent="terminate", termination_reason="workflow_failed",
    )
    gate = run_workflow_bundle_quality_gate(bundle_entries=[bundle(docs)], context_variables=reviewed())
    assert not gate["passed"] and "reachable from the initial agent" in str(gate["errors"])


def test_page_binding_reaches_only_its_task_and_the_pinned_workflow_catalog():
    context = reviewed()
    brief = context.get("workflows_spec")[0]["initial_message"]
    assert "agent_message" in brief and '"accepted": "integer"' in brief and "private_notes" not in brief
    entries = materialize_bundle_entries([bundle(documents())], expected_workflows_from_context(context))
    catalog = extract_workflow_integration_metadata_from_bundle_entries(entries)
    pinned = workflow_integration_metadata_from_artifact({
        "_id": "version", "build_family": "workflow_bundle", "lifecycle_status": "draft",
        "commit_metadata": {"metadata": {"workflow_integration_metadata": catalog}},
    })
    row, = pinned["workflows"]
    assert row["workflow_name"] == FLOW and row["design_surface_id"] == "comparison"
    assert row["page_input"] == PAGE
    assert row["launch_context_variables"] == {"observation": "string", "accepted": "integer"}


def test_the_page_action_is_the_request_and_unrelated_chat_may_wait():
    context = reviewed()
    entries = materialize_bundle_entries([bundle(documents())], expected_workflows_from_context(context))
    graph = {
        "description": "Review a batch.", "artifact_dependency_graph": "{}",
        "workflows": [{"id": FLOW, "description": "Compare a batch.", "dependencies": []}],
        "entrypoints": [], "workflow_sequences": [], "transitions": [],
    }
    options = {"bundle_entries": entries, "workflows_spec": detach(context.get("workflows_spec")), "pack_name": "TileReview"}
    payload = {"PackMetadata": {"workflow_graph": graph}}
    result = compile_pack_metadata(payload, **options)
    assert result["workflows"][0]["launch_behavior"] == "auto_start"
    graph["workflows"][0]["launch_behavior"] = "wait_for_user"
    with pytest.raises(ValueError, match="auto_start"):
        compile_pack_metadata(payload, **options)
    result["workflows"][0]["launch_behavior"] = "wait_for_user"
    with pytest.raises(ValueError, match="auto_start"):
        validate_workflow_registry(result, **options)
    options["bundle_entries"] = [bundle(documents())]
    assert compile_pack_metadata(payload, **options)["workflows"][0]["launch_behavior"] == "wait_for_user"


def test_page_request_does_not_expand_caller_authority_or_change_after_approval():
    context = reviewed()
    docs = documents()
    docs["context_variables.yaml"]["definitions"]["private_notes"] = {"type": "string", "source": {"type": "state"}}
    gate = run_workflow_bundle_quality_gate(bundle_entries=[bundle(docs)], context_variables=context)
    assert not gate["passed"] and "only caller-writable inputs" in str(gate["errors"])
    current = detach(context.get("design_surface_map"))
    current["surfaces"][0]["page_input"]["route"] = "/other"
    context.set("design_surface_map", current)
    gate = run_workflow_bundle_quality_gate(bundle_entries=[bundle(documents())], context_variables=context)
    assert not gate["passed"] and "differs from the approved workflow plan" in str(gate["errors"])


@pytest.mark.asyncio
async def test_visible_approval_covers_the_selected_record_fields(monkeypatch):
    context = design()
    assert pattern_selection(PatternSelection=selection(), context_variables=context)["outcome"] == "selected"

    async def approve(*, payload, **kwargs):
        checkpoint, = [step for step in payload["checkpoints"] if "/batches" in step]
        assert "observation, accepted" in checkpoint
        assert "leaves the record unchanged" in checkpoint
        assert "reopen the last answer for this revision in this tab" in checkpoint
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    monkeypatch.setattr(review, "use_ui_tool", approve)
    result = await review.mermaid_sequence_diagram(
        MermaidSequenceDiagram={"workflow_name": FLOW, "diagram": "sequenceDiagram", "legend": [],
                                "notes": None, "agent_message": "Review the workflow."},
        context_variables=context,
    )
    assert result["outcome"] == "approved"
    gate = run_workflow_bundle_quality_gate(bundle_entries=[bundle(documents())], context_variables=context)
    assert gate["passed"], gate["errors"]


@pytest.mark.parametrize("override", [{"design_surface_id": None}, {"design_surface_id": "tiles"}])
def test_page_binding_requires_the_reviewed_surface(override):
    plan = selection()
    plan["workflows"][0].update(override)
    result = pattern_selection(PatternSelection=plan, context_variables=design())
    assert result["outcome"] == "invalid" and "design_surface_id" in result["error"]


@pytest.mark.parametrize("problem", ["hidden", "optional", "untyped", "missing", "unregistered", "event", "interaction", "writer"])
def test_direct_answer_must_reach_the_user_without_another_prompt(problem):
    docs = documents()
    if problem == "hidden":
        docs["ui_config.yaml"]["visual_agents"] = []
    elif problem == "optional":
        docs["structured_outputs.yaml"]["models"]["Advice"]["fields"]["agent_message"]["default"] = ""
    elif problem == "untyped":
        docs["agents.yaml"]["agents"][0]["structured_outputs_required"] = False
    elif problem == "missing":
        del docs["structured_outputs.yaml"]["models"]["Advice"]["fields"]["agent_message"]
    elif problem == "unregistered":
        docs["structured_outputs.yaml"] = {"schema_version": "mozaiks.structured_outputs.v1"}
    elif problem == "event":
        docs["orchestrator.yaml"]["workflow_startup_mode"] = "BackendOnly"
    elif problem == "interaction":
        docs["orchestrator.yaml"]["human_in_the_loop"] = True
    else:
        docs["context_variables.yaml"]["definitions"]["observation"] = {
            "source": {"type": "state"}, "writer_ids": ["transition_router"],
        }
    gate = run_workflow_bundle_quality_gate(bundle_entries=[bundle(docs)], context_variables=reviewed())
    assert not gate["passed"] and gate["structure"]["workflows"][0]["errors"]


@pytest.mark.parametrize("conflict", [{"persisted": False}, {"writer_ids": ["caller_input"]},
                                      {"source": {"type": "external", "service": "other"}}])
def test_event_binding_does_not_override_conflicting_authority(conflict):
    docs = documents(event=True)
    docs["context_variables.yaml"]["definitions"]["event_payload"].update(conflict)
    gate = run_workflow_bundle_quality_gate(bundle_entries=[bundle(docs)])
    assert not gate["passed"] and "written only by transition_router" in str(gate["errors"])


def test_tool_only_event_input_is_replayed_without_exposing_the_record():
    docs = documents(event=True)
    config = docs["context_variables.yaml"]
    config["agents"] = {}
    config["definitions"]["event_payload"]["model_visible"] = False
    compiled, = materialize_bundle_entries([bundle(docs)], [])
    rendered = next(item["content"] for item in compiled["files"] if item["filename"] == "context_variables.yaml")
    context = yaml.safe_load(rendered)
    definition = context["definitions"]["event_payload"]
    assert definition["source"]["type"] == "state" and definition["writer_ids"] == ["transition_router"]
    assert not context["agents"] and definition["model_visible"] is False
