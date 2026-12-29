"""ServiceAgent can inherit descriptions without losing custom source or metadata."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic import ValidationError

from factory_app.workflows.AppGenerator.tools.app_build_plan import batch_item_for_plan_task
from factory_app.workflows.AppGenerator.tools.task_worker_scope import app_worker_scope
from mozaiksai.core.adapters.ag2_task_batch_runner import (
    AG2TaskBatchRunner,
    AG2TaskBatchRunnerRequest,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.generator_support.module_write_actions import close_module_actions
from mozaiksai.core.workflow.outputs.structured import (
    get_provider_response_model,
    get_structured_outputs_for_workflow,
)
from mozaiksai.core.workflow.task_batches import task_evidence_digest, task_inventory_digest
from tests.test_appgenerator_task_scope import ROOT, _agent
from tests.test_business_services_handler_split import (
    _BASE,
    _SERVICE,
    BACKEND,
    _contract_output,
    _service_context,
)

WORKER = "ServiceAgent"
SOURCE = {"path": f"{BACKEND}/service.py", "content": _SERVICE}
CUSTOM = {
    "path": f"{BACKEND}/base_handler.py", "kind": "handler", "content": _BASE,
    "purpose": "Dispatch the owner's personalized task tally.", "contract_refs": ["actions.task_summary"],
}


@pytest.fixture
def worker(monkeypatch):
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(ROOT))
    roster = yaml.safe_load((ROOT / "AppGenerator/agents.yaml").read_text(encoding="utf-8"))
    sections = next(row["prompt_sections"] for row in roster["agents"] if row["name"] == WORKER)
    return _agent(sections), get_structured_outputs_for_workflow("AppGenerator")[WORKER]


def _assignment(purpose="Custom tally", *, helper=False, pack=False):
    ctx = _service_context()
    plan = ctx["app_build_plan"]
    if pack:
        plan["capability_packs"][0]["capability_source"] = "build_pack"
    if helper:
        plan["build_tasks"][1]["owned_paths"].append(f"{BACKEND}/label.py")
    rows = [batch_item_for_plan_task(deepcopy(t)) for t in plan["build_tasks"]]
    owner, task = rows
    contract = _contract_output()
    contract["module_contract"]["python_stubs"] = [{
        "path": "backend/service.py", "kind": "service", "purpose": purpose, "contract_refs": ["task_summary"],
    }]
    output = close_module_actions(contract, app_build_plan=plan, data_contract=ctx["data_contract"])
    output.update(task_id="contract", _task_id="contract", _worker_agent=owner["initial_agent"], _owned_paths=owner["owned_paths"])
    meta = {
        "task_inventory_digest": task_inventory_digest(rows),
        "input_digests": {"app_build_plan": task_evidence_digest(plan)},
        "accepted_output_digests": {"contract": task_evidence_digest(output)},
    }
    current = deepcopy(task)
    del current["current_build_task"]
    current["owned_paths"].remove(f"{BACKEND}/policy.py")
    current["factory_rendered_paths"] = [f"{BACKEND}/policy.py"]
    ctx.update(
        build_mode="initial", task_run_mode=True, app_plan_ready=True, app_task_batch_items=rows,
        current_build_task=current, current_task=deepcopy(current), current_task_id="services",
        current_build_task_id="services", current_build_task_type="business_services",
        dependency_task_outputs={"contract": output}, app_task_batch_results={"contract": deepcopy(output), "_meta": meta},
    )
    return task, ctx


def _scope(worker, task, ctx, **kwargs):
    agent, model = worker
    return app_worker_scope(agent, WORKER, model, task, ctx, **kwargs)


async def _run(worker, task, ctx, files):
    agent, model = worker
    scope = _scope(worker, task, ctx)
    assert scope is not None
    agent.ask = AsyncMock(return_value=SimpleNamespace(body=json.dumps({"python_files": files, "agent_message": "Ready."})))
    return await AG2TaskBatchRunner().run(AG2TaskBatchRunnerRequest(
        workflow_name="AppGenerator", batch_id="app_build_tasks", agent_name=WORKER, agent=agent,
        task_id="services", chat_id="scope", app_id="scope", prompt="Build.", context_variables=ctx,
        structured_registry={WORKER: model}, worker_scope=scope,
    ))


async def test_mixed_authored_and_inherited_metadata_reaches_canonical_task_event(worker):
    task, ctx = _assignment()
    before = deepcopy(ctx)
    result = await _run(worker, task, ctx, [SOURCE, CUSTOM])
    assert result.status is RunStatus.COMPLETED
    assert result.output["python_files"] == [
        {**SOURCE, "purpose": "Custom tally", "kind": "service", "contract_refs": ["task_summary"]}, CUSTOM,
    ]
    assert result.lifecycle_events[-1]["result"] == result.output and ctx == before
    assert worker[1].model_validate(result.output).model_dump(mode="json") == result.output
    with pytest.raises(ValidationError):
        worker[1].model_validate({"python_files": [SOURCE], "agent_message": "Incomplete."})


@pytest.mark.parametrize("files", [
    [SOURCE, SOURCE], [{**SOURCE, "path": f"{BACKEND}/policy.py"}],
    [{**SOURCE, "path": "modules/other/backend/service.py"}], [{**CUSTOM, "kind": "repo"}],
    [{**SOURCE, "purpose": "Partial override"}], [{**SOURCE, "unexpected": "reject"}],
])
async def test_compact_reply_rejects_unknown_or_conflicting_files_before_completion(worker, files):
    result = await _run(worker, *_assignment(), files)
    assert result.status is RunStatus.FAILED
    assert not any(e["event"] == "TaskCompleted" for e in result.lifecycle_events)


@pytest.mark.parametrize("entry", [SOURCE, CUSTOM])
async def test_foreign_file_defers_one_recovery_without_replaying_the_worker(worker, entry):
    task, ctx = _assignment()
    agent, _ = worker
    foreign = "modules/other/backend/service.py"
    payload = {"python_files": [{**entry, "path": foreign}], "agent_message": "Implemented."}
    agent.ask = AsyncMock(return_value=SimpleNamespace(body=json.dumps(payload)))
    batch = task_batches.load_task_batches_config("AppGenerator", workflows_root=ROOT).batches[0]
    with pytest.raises(task_batches._TaskRejected) as rejected:
        await task_batches._run_one_task(
            workflow_name="AppGenerator", batch=batch, task=task, all_task_items=ctx["app_task_batch_items"],
            base_context=ctx, completed_task_outputs=ctx["dependency_task_outputs"],
            current_batch_outputs=ctx["app_task_batch_results"], agents={WORKER: agent}, chat_id="test", app_id="app",
            user_id="owner", semaphore=asyncio.Semaphore(1), fresh_agents_per_task=False,
            agents_factory=None, context_authority_policy=None,
        )
    evidence = rejected.value.evidence
    assert agent.ask.await_count == evidence["attempts"] == 1
    assert evidence["failure_kind"] == "output_rejected" and evidence["recoverable"] is True
    assert foreign in evidence["error"] and evidence["rejected_output"] == payload


def test_only_schema_is_shared_between_assignments(worker):
    first = _scope(worker, *_assignment("First purpose"))
    second = _scope(worker, *_assignment("Second purpose"))
    assert first.response_model is second.response_model
    wire = get_provider_response_model(first.response_model).model_json_schema()
    choices = wire["properties"]["python_files"]["items"]["anyOf"]
    assert {next(iter(choice["properties"])) for choice in choices} == {"content", "path"}
    assert all(choice["additionalProperties"] is False for choice in choices)
    for scope, purpose in ((second, "Second purpose"), (first, "First purpose")):
        assert scope.restore_reply({"python_files": [SOURCE]})["python_files"][0]["purpose"] == purpose
        assert "For custom descriptions or references" in scope.system_message
        assert "expected_updated_at" in scope.system_message


@pytest.mark.parametrize("change", [
    "helper", "pack", "unapproved", "revision", "recovery", "repair", "different_example", "digest", "owner", "plan",
    "multiple_providers", "missing", "duplicate", "kind", "incomplete", "wrong_module", "wrong_path",
])
def test_uncertain_service_assignment_keeps_full_contract(worker, change):
    task, ctx = _assignment(helper=change == "helper", pack=change == "pack")
    dependencies = ctx["dependency_task_outputs"]
    module = dependencies["contract"]["module_contract"]
    stubs = module["python_stubs"]
    if change == "unapproved":
        ctx["app_plan_ready"] = False
    elif change == "revision":
        ctx["revision_source_artifact_version_id"] = "previous"
    elif change == "repair":
        ctx["bundle_repair_target"] = WORKER
    elif change == "different_example":
        worker[0]._mozaiks_prompt_sections = [{"id": "output_format", "content": "Workspace contract"}]
    elif change == "owner":
        dependencies["contract"]["_worker_agent"] = "Foreign"
    elif change == "plan":
        ctx["app_build_plan"]["build_tasks"][0]["initial_message"] = "Changed."
    elif change == "multiple_providers":
        dependencies["unexpected"] = deepcopy(dependencies["contract"])
    elif change == "missing":
        stubs.clear()
    elif change == "duplicate":
        stubs.append(deepcopy(stubs[0]))
    elif change == "kind":
        stubs[0]["kind"] = "repo"
    elif change == "incomplete":
        stubs[0]["purpose"] = ""
    elif change == "wrong_module":
        module["module_id"] = "other"
    elif change == "wrong_path":
        ctx["current_task"]["owned_paths"].append(f"{BACKEND}/custom.py")
    if change == "digest":
        stubs[0]["purpose"] = "Stale"
    else:
        ctx["app_task_batch_results"]["_meta"]["accepted_output_digests"]["contract"] = task_evidence_digest(
            dependencies["contract"]
        )
    assert _scope(worker, task, ctx, recovering=change == "recovery") is None
