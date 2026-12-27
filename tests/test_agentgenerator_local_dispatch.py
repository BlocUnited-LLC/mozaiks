"""Exercise the local dispatch and quality turns in a real AG2 Network channel."""
from __future__ import annotations

from copy import deepcopy

import pytest
from ag2.knowledge import MemoryKnowledgeStore

from factory_app.workflows.AgentGenerator.tools import pack_metadata
from mozaiksai.core.adapters.ag2_network_runner import (
    AG2NetworkRunner,
    AG2NetworkRunnerRequest,
    checkpoint_agent_context,
)
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.agents import factory
from mozaiksai.core.workflow.context.authority import TASK_BATCH_WRITER
from mozaiksai.core.workflow.contract_validation import validate_workflow_reply_tools
from tests.test_ag2_network_execution_alignment import _DeterministicAgent
from tests.test_agentgenerator_commerce_decision import _case
from tests.test_agentgenerator_repair_writer_authority import RUN, WORKFLOW, _bridge, _document

COORDINATOR = "PackBuildCoordinator"
CHECK = "WorkflowBundleCheckAgent"
METADATA = "PackMetadataAgent"


def _local_turns(monkeypatch):
    """Load the two declared agents in isolation and stop on reaching metadata."""
    names = {COORDINATOR, CHECK}
    config = {
        "agents": {a["name"]: a for a in _document("agents.yaml")["agents"] if a["name"] in names},
        "tools": [t for t in _document("tools.yaml")["tools"] if t["agent"] in names],
        "structured_outputs": _document("structured_outputs.yaml"),
    }
    validate_workflow_reply_tools(config)
    functions = {}
    for tool in config["tools"]:
        assert tool["file"] == "pack_metadata.py"
        functions[tool["agent"]] = [getattr(pack_metadata, tool["function"])]
    assert set(functions) == names

    def no_model(*args, **kwargs):
        pytest.fail("A local dispatch or quality turn attempted to configure a provider")

    monkeypatch.setattr(factory.workflow_manager, "get_config", lambda workflow: config)
    monkeypatch.setattr(factory.workflow_manager, "get_auto_tool_agents", lambda workflow: set())
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda workflow: {})
    monkeypatch.setattr("mozaiksai.core.workflow.agents.tools.load_agent_tool_functions", lambda workflow: functions)
    monkeypatch.setattr("mozaiksai.core.workflow.llm_config.get_llm_config", no_model)
    rules = _document("transition_graph.yaml")["transition_rules"]
    return [r for r in rules if r["source_agent"] in names] + [
        {"source_agent": METADATA, "target_agent": "terminate", "transition_type": "after_turn"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["clean", "repair", "blocked", "interrupted"])
async def test_local_batch_turns_gate_metadata_and_never_replay_workers(monkeypatch, scenario):
    entries, _, approved = _case()
    bundles = {e["workflow_name"]: e for e in entries}
    approved["workflow_bundle_results"] = {}
    initial, policy = _bridge(
        active=False, **approved, workflow_bundle_status="pending", workflow_bundle_repair_status=None,
        workflow_bundle_repair_count=0,
        workflow_bundle_repair_original_workflows_spec=[], workflow_bundle_repair_base_results={},
    )
    batches = task_batches.load_task_batches_config(WORKFLOW)
    rules = _local_turns(monkeypatch)
    store = MemoryKnowledgeStore()
    workers, turns = [], []
    needs_repair = scenario in {"repair", "blocked"}

    async def worker(self, request):
        workers.append(request.task_id)
        output = deepcopy(bundles[request.task_id])
        if needs_repair and request.task_id == "Fulfillment":
            if scenario == "blocked" or workers.count("Fulfillment") == 1:
                file = next(f for f in output["files"] if f["filename"] == "orchestrator.yaml")
                file["content"] = "workflow_name: [broken"
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output=output)

    monkeypatch.setattr(task_batches.AG2TaskBatchRunner, "run", worker)

    async def run(resume=False):
        agents = await factory.create_agents(WORKFLOW, initial)
        assert all(agents[name]._mozaiks_pending_turn_replay == "block" for name in (COORDINATOR, CHECK))
        agents[METADATA] = _DeterministicAgent(METADATA, "Metadata reached")
        bridge = agents[COORDINATOR]._mozaiks_context_bridge

        async def checkpoint(updates):
            with factory._workflow_tool_invocation(bridge, writer_id=TASK_BATCH_WRITER):
                for key, value in updates.items():
                    bridge.set(key, value)
            await checkpoint_agent_context()

        async def dispatch(name, packet):
            turns.append(name)
            if name != COORDINATOR:
                return
            await task_batches.execute_task_batches_for_trigger(
                workflow_name=WORKFLOW, trigger_agent=name, batches_config=batches,
                agents={"WorkflowBundleBuilderAgent": object()}, context_variables=bridge.snapshot(),
                context_authority_policy=policy, fresh_agents_per_task=False, checkpoint=checkpoint,
                parent_channel_id=packet.channel_id,
            )
            if scenario == "interrupted":
                raise RuntimeError("Interrupted before dispatch packet committed")

        return await AG2NetworkRunner().run(AG2NetworkRunnerRequest(
            workflow_name=WORKFLOW, app_id=RUN[1], chat_id=RUN[2], agents=agents,
            initial_agent_name=COORDINATOR, initial_message=None if resume else "Build the approved workflows",
            transition_rules=rules, context_variables=initial.snapshot(), context_authority_policy=policy,
            agent_output_handler=dispatch, knowledge_store=store, resume_existing_only=resume, idle_timeout_seconds=10,
        ))

    result = await run()
    assert sorted(workers[:2]) == ["ListingReview", "PaidOrderReview"], result.error
    batches_run = 2 if needs_repair else 1
    assert workers[2:] == ["Fulfillment"] * batches_run, result.error
    if scenario == "interrupted":
        assert result.status is RunStatus.FAILED
        resumed = await run(resume=True)
        assert resumed.status is RunStatus.FAILED
        assert resumed.channel_id == result.channel_id
        assert "ag2_pending_turn_replay_blocked" in resumed.error
        assert turns == [COORDINATOR] and len(workers) == 3
        return
    assert result.context_variables["workflow_registry_attempts"] == 0
    assert result.context_variables["workflows_spec"] == approved["workflows_spec"]
    assert set(result.context_variables["workflow_bundle_results"]) - {"_meta"} == set(bundles)
    if scenario == "blocked":
        assert result.status is RunStatus.FAILED and result.close_reason == "workflow_failed"
        assert result.context_variables["workflow_bundle_repair_no_progress"] is True
        assert result.context_variables["workflow_bundle_repair_status"] == "blocked"
        assert turns == [COORDINATOR, CHECK] * 2
    else:
        assert result.status is RunStatus.COMPLETED, result.error
        assert result.context_variables["workflow_bundle_repair_status"] == "passed"
        assert turns == [COORDINATOR, CHECK] * batches_run + [METADATA]
