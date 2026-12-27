"""Workflow consumers reason over the semantic inputs their runtime views expose."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from factory_app.workflows.AgentGenerator.tools.hook_bundle_summary import inject_bundle_summary
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.context_utils import apply_context_exposures
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.context.schema import load_context_variables_config
from tests import test_agentgenerator_launch_inputs as launch
from tests.fixtures.commerce_workflows import commerce_workflow_fixture

_WORKFLOW = Path(__file__).resolve().parents[1] / "factory_app/workflows/AgentGenerator"


@pytest.fixture(scope="module")
def workflow_inputs():
    agents = yaml.safe_load((_WORKFLOW / "agents.yaml").read_text(encoding="utf-8"))
    context = load_context_variables_config(
        yaml.safe_load((_WORKFLOW / "context_variables.yaml").read_text(encoding="utf-8"))
    )
    prompts = {
        agent["name"]: "\n".join(
            section["content"] for section in agent["prompt_sections"]
            if section["id"] in {"objective", "context", "instructions"}
        )
        for agent in agents["agents"] if not agent.get("reply_tool")
    }
    return prompts, context


@pytest.mark.parametrize("agent,required_inputs", [
    ("ProjectOverviewAgent", {
        "workflows_spec": "planned_scope_sentinel",
        "concept_overview": "product_intent_sentinel",
        "pack_name": "pack_title_sentinel",
        "pack_partition_reason": "partition_reason_sentinel",
    }),
    ("PackMetadataAgent", {
        "workflows_spec": "planned_scope_sentinel",
        "pack_name": "pack_title_sentinel",
        "pack_partition_reason": "partition_reason_sentinel",
    }),
    ("DownloadAgent", {
        "workflows_spec": "planned_scope_sentinel",
        "workflow_bundle_validation_errors": "validation_failure_sentinel",
    }),
])
def test_consumers_receive_the_semantic_inputs_their_prompts_request(
    workflow_inputs, agent, required_inputs,
):
    prompts, context_plan = workflow_inputs
    context = {
        "concept_overview": "product_intent_sentinel",
        "pack_name": "pack_title_sentinel",
        "pack_partition_reason": "partition_reason_sentinel",
        "is_multi_workflow": False,
        "workflows_spec": [{
            "name": "RecordsReview", "description": "planned_scope_sentinel",
            "role": "primary", "pattern_name": "Pipeline", "depends_on": [],
        }],
        "workflow_bundle_results": {"records_review": {
            "workflow_name": "RecordsReview",
            "files": [{"filename": "agents.yaml", "content": "generated_file_sentinel"}],
        }},
        "workflow_bundle_validation_status": "failed",
        "workflow_bundle_validation_errors": ["validation_failure_sentinel"],
        "workflow_bundle_repair_status": "blocked",
    }
    hidden_inputs = {
        key: f"unexposed_{key}_sentinel"
        for key in ("PatternSelection", "PackMetadata", "PatternAgent", "PackMetadataAgent")
    }
    prompt = prompts[agent]
    rendered = apply_context_exposures(
        prompt, [], {**context, **hidden_inputs}, context_plan.agents[agent].variables,
    )

    for variable, sentinel in required_inputs.items():
        assert re.search(rf"\b{variable}\b", prompt), (agent, variable)
        assert f"{variable.upper()}:" in rendered
        assert sentinel in rendered
    assert "generated_file_sentinel" not in rendered
    if agent in {"PackMetadataAgent", "DownloadAgent"}:
        assert "[WORKFLOW BUNDLES]" in prompt
    assert not re.search(r"\b(?:PatternSelection|PackMetadata)\b", prompt)
    for sentinel in hidden_inputs.values():
        assert sentinel not in rendered


@pytest.mark.parametrize("agent_name", ["PackMetadataAgent", "DownloadAgent"])
@pytest.mark.parametrize("variant", ["standard", "careful"])
def test_bundle_projection_preserves_approved_handoffs_and_tool_source(workflow_inputs, agent_name, variant):
    _, plan = workflow_inputs
    middleware = yaml.safe_load((_WORKFLOW / "middleware.yaml").read_text(encoding="utf-8"))
    assert {"agent": agent_name, "filename": "hook_bundle_summary.py", "function": "inject_bundle_summary"} in (
        middleware["prompt_middleware"]
    )
    fixture = commerce_workflow_fixture(variant)
    results = fixture["workflow_bundle_results"]
    results["_meta"]["trace"] = "private_event_sentinel"
    ctx = ContextVariablesBridge(fixture)
    prompt = apply_context_exposures("", [], fixture, plan.agents[agent_name].variables)
    agent = SimpleNamespace(context_variables=ctx, _system_message=prompt)
    inject_bundle_summary(agent, [])
    rendered = agent._system_message
    assert "'depends_on': ['PaidOrderReview']" in rendered
    assert str(fixture["workflows_spec"][-1]["inputs"]) in rendered
    assert all(key not in rendered for key in ("tools/operations.py", "private_event_sentinel"))
    rows = json.loads(rendered.split("[WORKFLOW BUNDLES]\n")[1])["workflows"]
    assert [row["workflow_name"] for row in rows] == ["Fulfillment", "ListingReview", "PaidOrderReview"]
    assert all(row["startup_mode"] == "AgentDriven" for row in rows)
    assert sum(row["file_count"] for row in rows) == 30
    assert detach(ctx.get("workflow_bundle_results")) == results
    ctx.set("workflow_bundle_results", {})
    inject_bundle_summary(agent, [])
    assert agent._system_message.count("[WORKFLOW BUNDLES]") == 1
    assert agent._system_message.endswith('{"workflows":[]}')


def test_direct_page_launch_comes_only_from_the_reviewed_spec(workflow_inputs):
    _, plan = workflow_inputs
    ctx = launch.reviewed()
    entry = launch.bundle(launch.documents())
    assert "page_input" not in entry
    ctx.set("workflow_bundle_results", {launch.FLOW: entry})
    prompt = apply_context_exposures("", [], ctx.snapshot(), plan.agents["PackMetadataAgent"].variables)
    agent = SimpleNamespace(context_variables=ctx, _system_message=prompt)
    inject_bundle_summary(agent, [])
    assert "[DIRECT PAGE REQUEST]" in prompt
    assert '"startup_mode":"UserDriven"' in agent._system_message
    original = agent._system_message
    ctx.set("workflow_bundle_results", {launch.FLOW: {**entry, "page_input": {"fake": True}}})
    inject_bundle_summary(agent, [])
    assert agent._system_message == original


@pytest.mark.parametrize("bad", ["missing", "duplicate", "invalid", "wrong_name"])
def test_projection_never_infers_a_missing_startup_mode_or_leaks_yaml(bad):
    source = {"filename": "orchestrator.yaml", "content": (
        "schema_version: mozaiks.orchestrator.v1\nworkflow_name: Review\nworkflow_startup_mode: BackendOnly\n"
    )}
    files = {"missing": [], "duplicate": [source, source],
             "invalid": [dict(source, content="broken: [private_sentinel")],
             "wrong_name": [dict(source, content=source["content"].replace("Review", "Other"))]}[bad]
    ctx = {"workflow_bundle_results": {"review": {"workflow_name": "Review", "files": files}}}
    agent = SimpleNamespace(context_variables=ctx, _system_message="")
    inject_bundle_summary(agent, [])
    assert '"startup_mode":null' in agent._system_message
    assert "private_sentinel" not in agent._system_message


def test_empty_workflow_partition_does_not_fall_back_to_an_unexposed_selection(workflow_inputs):
    prompts, context_plan = workflow_inputs
    rendered = apply_context_exposures(
        prompts["ProjectOverviewAgent"], [], {
            "workflows_spec": [], "is_multi_workflow": False,
            "pack_name": "Customer Records",
            "pack_partition_reason": "Deterministic modules and pages cover the approved scope.",
            "PatternSelection": {"workflows": [{"name": "StaleWorkflowFromPriorDraft"}]},
        }, context_plan.agents["ProjectOverviewAgent"].variables,
    )
    assert "WORKFLOWS_SPEC: []" in rendered
    assert "Deterministic modules and pages cover the approved scope." in rendered
    assert "StaleWorkflowFromPriorDraft" not in rendered
