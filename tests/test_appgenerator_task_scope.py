"""The task, schema, examples and accepted artifacts must agree per AG2 invocation."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic import TypeAdapter, ValidationError

from factory_app.workflows.AppGenerator.tools.app_build_plan import batch_item_for_plan_task
from factory_app.workflows.AppGenerator.tools.task_worker_scope import app_worker_scope
from mozaiksai.core.adapters.llm_fallback import response_schema_to_ag2
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.context.context_utils import TaskBatchEnvelope
from mozaiksai.core.workflow.execution.middleware import MozaiksPromptMiddleware, TaskWorkerScope
from mozaiksai.core.workflow.outputs import structured
from mozaiksai.core.workflow.outputs.structured import (
    get_provider_response_model,
    get_structured_outputs_for_workflow,
)

ROOT = Path(__file__).resolve().parents[1] / "factory_app/workflows"
CONFIG = "ConfigMiddlewareAgent"
CONTROLLER = "ControllerAgent"
ADMIN = ["services/admin_config.py", "services/routes/admin.py"]
FOUNDATION = ["services/config.py"]
ROUTE = ["modules/books/backend/api.py"]
CLIENT = ["services/integrations/books_client.py"]


@pytest.fixture(scope="module")
def sections():
    roster = yaml.safe_load((ROOT / "AppGenerator/agents.yaml").read_text(encoding="utf-8"))
    return {row["name"]: row["prompt_sections"] for row in roster["agents"] if row["name"] in (CONFIG, CONTROLLER)}


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(ROOT))
    return get_structured_outputs_for_workflow("AppGenerator")


def _task(worker, kind, paths, pack=None):
    return batch_item_for_plan_task({
        "task_id": "assigned", "task_type": kind, "initial_agent": worker, "capability_pack_id": pack,
        "initial_message": "Build the reviewed files.", "owned_paths": paths, "depends_on": [],
        "surface_kind": "external_integration" if paths == CLIENT else None,
    })


def _agent(sections):
    return SimpleNamespace(
        _mozaiks_prompt_sections=sections,
        _mozaiks_prepare_response_schema=lambda *, structured_model_cls: get_provider_response_model(structured_model_cls),
    )


@pytest.mark.parametrize(("worker", "kind", "paths", "pack", "mode", "inactive"), [
    (CONFIG, "service_foundation", FOUNDATION, None, "service_foundation", "module_contract"),
    (CONFIG, "module_contract", ["modules/books/module.yaml"], "books", "module_contract_bundle", "service_foundation_bundle"),
    (CONTROLLER, "api_surface", ROUTE, "books", "module_api_adapter", "app_backend_admin_config"),
    (CONTROLLER, "api_surface", CLIENT, "books", "module_api_adapter", "app_backend_admin_config"),
    (CONTROLLER, "api_surface", ADMIN, None, "app_backend_admin_surface", None),
])
def test_each_scope_retains_the_complete_active_contract(registry, sections, worker, kind, paths, pack, mode, inactive):
    task = _task(worker, kind, paths, pack)
    agent = _agent([*sections[worker], {"id": "custom__guard", "content": "Keep this workspace rule."}])
    original = deepcopy(agent._mozaiks_prompt_sections)
    canonical = registry[worker]
    before = canonical.model_json_schema()
    scope = app_worker_scope(agent, worker, canonical, task, {"task_run_mode": True})
    assert "Keep this workspace rule." in scope.system_message and "[OWNED REPAIR CONTRACT]" in scope.system_message
    assert agent._mozaiks_prompt_sections == original and canonical.model_json_schema() == before
    example, = [json.loads(line) for line in scope.system_message.splitlines() if line.startswith('{"mode":')]
    assert example["mode"] == mode
    model = scope.response_model
    native = get_provider_response_model(model)
    prompted = response_schema_to_ag2(model, {"structured_output_mode": "prompted"})
    prompted_schema = json.loads(prompted.system_prompt.split("```json\n")[1].split("\n```")[0])
    for schema in (TypeAdapter(native).json_schema(), prompted_schema):
        assert set(schema["properties"]) == set(canonical.model_fields) - {inactive}
        assert schema["additionalProperties"] is False
    assert set(TypeAdapter(native).json_schema()["required"]) == set(model.model_fields)
    native.model_validate(example)
    for name, field in model.model_fields.items():
        if name != "mode":
            assert field.annotation == canonical.model_fields[name].annotation
    with pytest.raises(ValidationError):
        model.model_validate({**example, "mode": "module_api_adapter" if mode != "module_api_adapter" else "app_backend_admin_surface"})
    if inactive:
        with pytest.raises(ValidationError):
            model.model_validate({**example, inactive: {}})
        assert canonical.model_validate(example).model_dump()[inactive] is None
    if mode == "service_foundation":
        assert "ModuleContractBundle" not in prompted.system_prompt and "[MODULE INPUTS]" not in scope.system_message
    if mode == "module_contract_bundle":
        assert "fixtures_yaml" in prompted.system_prompt and "js_stubs" in prompted.system_prompt
        assert "[MODULE CHECKS]" in scope.system_message and "[SERVICE INSTRUCTIONS]" not in scope.system_message
    if mode == "module_api_adapter":
        assert example["code_files"][0]["filename"] == paths[0]
        assert ("[MANAGED CLIENT]" in scope.system_message) == (paths == CLIENT)
        assert ("[MODULE ROUTE]" in scope.system_message) == (paths == ROUTE)
        assert "record_integration_need" in scope.system_message and "AppBackendAdminConfig" not in prompted.system_prompt
    if mode == "app_backend_admin_surface":
        assert example["code_files"] == [] and "[MODULE ROUTE]" not in scope.system_message


def test_ambiguous_assignments_repairs_and_custom_rosters_keep_the_full_contract(registry, sections):
    agent = _agent(sections[CONTROLLER])
    task = _task(CONTROLLER, "api_surface", ROUTE, "books")
    for ambiguous in (
        _task(CONTROLLER, "api_surface", ADMIN[:1]), _task(CONTROLLER, "api_surface", ROUTE + ADMIN, "books"),
        _task(CONTROLLER, "api_surface", CLIENT + ROUTE, "books"), _task(CONTROLLER, "api_surface", ROUTE, "clubs"),
        _task(CONTROLLER, "api_surface", ["modules/../backend/api.py"], ".."),
        {**task, "current_build_task_type": "module_contract"},
        {**task, "current_build_task": {**task["current_build_task"], "owned_paths": ADMIN}},
    ):
        assert app_worker_scope(agent, CONTROLLER, registry[CONTROLLER], ambiguous, {"task_run_mode": True}) is None
    for context in ({"task_run_mode": False}, {"task_run_mode": True, "bundle_repair_target": CONTROLLER}):
        assert app_worker_scope(agent, CONTROLLER, registry[CONTROLLER], task, context) is None
    assert app_worker_scope(_agent([]), CONTROLLER, registry[CONTROLLER], task, {"task_run_mode": True}) is None


@pytest.mark.asyncio
async def test_app_build_corrects_with_same_schema_and_persists_canonical_output(registry, sections):
    task = _task(CONFIG, "service_foundation", FOUNDATION)
    task["depends_on"] = ["books"]
    dependency = {"_ag2_task_lifecycle": {"events": [{"result": "old reply"}]}, "module": {"name": "Books"}}
    payload = json.loads(next(s["content"] for s in sections[CONFIG] if s["id"] == "service_foundation__example"))
    payload.pop("module_contract")
    agent = _agent(sections[CONFIG])
    agent.ask = AsyncMock(return_value=SimpleNamespace(body=json.dumps({**payload, "mode": "module_contract_bundle"})))
    twin = agent._mozaiks_correction_agent = SimpleNamespace(ask=AsyncMock(return_value=SimpleNamespace(body=json.dumps(payload))))
    batch = task_batches.load_task_batches_config("AppGenerator", workflows_root=ROOT).batches[0]
    rejected = {**payload, "module_contract": None}
    admitted = await task_batches._run_one_task(
        workflow_name="AppGenerator", batch=batch, task=task, all_task_items=[task],
        base_context={"app_build_plan": {"build_tasks": [task]}}, completed_task_outputs={"books": dependency},
        current_batch_outputs={}, agents={CONFIG: agent}, chat_id="scope", app_id="scope",
        user_id="owner", semaphore=asyncio.Semaphore(1), fresh_agents_per_task=False,
        agents_factory=None, context_authority_policy=None,
        prior_failure={"attempts": 1, "error": "Check owned files", "rejected_output": rejected},
    )
    assert agent.ask.await_count == twin.ask.await_count == 1
    call, correction = agent.ask.await_args.kwargs, twin.ask.await_args.kwargs
    assert call["response_schema"] is correction["response_schema"]
    assert call["dependencies"][TaskWorkerScope] is correction["dependencies"][TaskWorkerScope]
    assert TaskBatchEnvelope not in correction["dependencies"]
    assert call["variables"]["dependency_task_outputs"]["books"] == dependency
    envelope = call["dependencies"][TaskBatchEnvelope]
    assert json.loads(envelope.payload)["dependency_task_outputs"] == {"books": {"module": {"name": "Books"}}}
    assert "old reply" not in agent.ask.await_args.args[0]
    assert "MUST equal" not in agent.ask.await_args.args[0]
    assert correction["variables"]["current_build_task"] == task
    assert "old reply" in TaskBatchEnvelope.from_context(call["variables"]).payload
    assert json.loads(agent.ask.await_args.args[0].split("[REJECTED TASK OUTPUT]")[-1].splitlines()[-1]) == payload
    assert rejected["module_contract"] is None
    seen = []
    middleware = MozaiksPromptMiddleware(
        None, None, agent_name=CONFIG, base_system_message="Default instructions",
        middleware_functions=[lambda worker, _: seen.append(worker.context_variables)],
        context_bridge={}, context_variables=["dependency_task_outputs"],
    )
    context = SimpleNamespace(variables=correction["variables"], dependencies=correction["dependencies"], prompt=[])
    await middleware.on_llm_call(AsyncMock(), [], context)
    message, = context.prompt
    assert "[SERVICE INSTRUCTIONS]" in message and "Books" in message
    assert "old reply" not in message and "See dependency_task_outputs" not in message
    assert seen[0]["dependency_task_outputs"]["books"] == dependency
    assert admitted["module_contract"] is None
    assert admitted["_ag2_task_lifecycle"]["events"][-1]["result"] == registry[CONFIG].model_validate(payload).model_dump(mode="json")


def test_reload_retires_worker_wire_models_without_evicting_other_workflows(monkeypatch, sections):
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(ROOT))
    for key in (
        "_workflow_models", "_workflow_registries", "_workflow_structured_agents",
        "_provider_response_model_cache", "_task_response_models",
    ):
        monkeypatch.setattr(structured, key, {})
    other = next(iter(get_structured_outputs_for_workflow("AgentGenerator").values()))
    other_wire = get_provider_response_model(other)
    agent = _agent(sections[CONFIG])
    task = _task(CONFIG, "service_foundation", FOUNDATION)
    for _ in range(2):
        canonical = get_structured_outputs_for_workflow("AppGenerator")[CONFIG]
        first = app_worker_scope(agent, CONFIG, canonical, task, {"task_run_mode": True})
        second = app_worker_scope(agent, CONFIG, canonical, task, {"task_run_mode": True})
        assert first.response_model is second.response_model
        get_provider_response_model(first.response_model)
        structured.invalidate_workflow_structured_outputs("appgenerator")
        assert canonical not in structured._task_response_models
        assert first.response_model not in structured._provider_response_model_cache
        assert get_provider_response_model(other) is other_wire
    canonical = get_structured_outputs_for_workflow("AppGenerator")[CONFIG]
    app_worker_scope(agent, CONFIG, canonical, task, {"task_run_mode": True})
    assert canonical in structured._task_response_models
    structured.invalidate_all_workflow_structured_outputs()
    assert not structured._task_response_models
    assert not structured._provider_response_model_cache
