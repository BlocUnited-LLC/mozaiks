"""AppGenerator admits the files its serializers actually supply, including on retry."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.code_file_utils import (
    extract_code_file_map_from_payload,
)
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.outputs.structured import (
    get_provider_response_model,
    get_structured_outputs_for_workflow,
)

WORKFLOWS = Path(__file__).resolve().parents[1] / "factory_app/workflows"


@pytest.fixture(scope="module")
def examples():
    roster = yaml.safe_load((WORKFLOWS / "AppGenerator/agents.yaml").read_text(encoding="utf-8"))
    def worker_examples(row):
        for section in row["prompt_sections"]:
            if section["id"].endswith("__example"):
                yield json.loads(section["content"])
            elif section["id"] == "output_format":
                for raw in re.findall(r"```json\n(.*?)\n```", section["content"], re.S):
                    yield json.loads(raw)

    return {
        row["name"]: list(worker_examples(row))
        for row in roster["agents"]
        if row["name"] in {
            "DatabaseAgent", "ConfigMiddlewareAgent", "ModelAgent", "FrontendStubAgent",
            "ControllerAgent", "RefinementHarnessAgent", "AdminRegistryAgent",
        }
    }


def test_file_examples_fit_strict_provider_and_acceptance_models(monkeypatch, examples):
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(WORKFLOWS))
    models = get_structured_outputs_for_workflow("AppGenerator")
    assert len(examples) == 7
    for name, cases in examples.items():
        assert cases, name
        for case in cases:
            wire = get_provider_response_model(models[name]).model_validate(case)
            models[name].model_validate(wire.model_dump(mode="json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("agent", "kind", "paths"), [
    ("ControllerAgent", "api_surface", ["services/admin_config.py", "services/routes/admin.py"]),
    ("RefinementHarnessAgent", "refinement_harness", ["config/refinement_policy.yaml", "refinement_harness/config/harness.yaml"]),
])
async def test_typed_example_supplies_only_approved_files_and_survives_reload(monkeypatch, examples, agent, kind, paths):
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(WORKFLOWS))
    model = get_structured_outputs_for_workflow("AppGenerator")[agent]
    candidate = model.model_validate(examples[agent][-1]).model_dump(mode="json")
    assert not candidate.get("code_files")
    expected = extract_code_file_map_from_payload(candidate)
    assert set(expected) == set(paths)
    config = task_batches.load_task_batches_config("AppGenerator", workflows_root=WORKFLOWS)
    calls = []

    async def run(_runner, request):
        calls.append(request.agent_name)
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output=json.loads(json.dumps(candidate)))

    monkeypatch.setattr(task_batches.AG2TaskBatchRunner, "run", run)

    async def admit(owned):
        task = {
            "task_id": kind, "task_type": kind, "initial_agent": agent, "capability_pack_id": None,
            "owned_paths": owned, "initial_message": "Create the approved files.", "depends_on": [],
        }
        return await task_batches._run_one_task(
            workflow_name="AppGenerator", batch=config.batches[0], task=task, all_task_items=[task],
            base_context={"app_build_plan": {"build_tasks": [task]}}, completed_task_outputs={},
            current_batch_outputs={}, agents={agent: object()}, chat_id="typed", app_id="typed",
            user_id="owner", semaphore=asyncio.Semaphore(1), fresh_agents_per_task=False,
            agents_factory=None, context_authority_policy=None,
        )

    admitted = await admit(paths)
    assert calls == [agent]
    assert {f["filename"]: f["content"] for f in admitted["code_files"]} == expected
    restored = json.loads(json.dumps(admitted))
    assert {f["filename"]: f["content"] for f in _merge_code_files([restored])} == expected
    with pytest.raises(task_batches._TaskRejected, match="outside owned_paths") as rejected:
        await admit(paths[:1])
    assert rejected.value.evidence["rejected_output"] == candidate


def test_admin_worker_cannot_supply_raw_files_in_place_of_typed_config():
    with pytest.raises(ValueError, match="app_backend_admin_config"):
        extract_code_file_map_from_payload({
            "mode": "app_backend_admin_surface",
            "app_backend_admin_config": None,
            "code_files": [{"filename": "services/admin_config.py", "content": "untrusted = True"}],
        })


@pytest.mark.parametrize("path", ["services/admin_config.py", "services/routes/admin.py"])
def test_module_adapter_cannot_bypass_admin_codegen(path):
    with pytest.raises(ValueError, match="app_backend_admin_surface"):
        extract_code_file_map_from_payload({
            "mode": "module_api_adapter",
            "app_backend_admin_config": None,
            "code_files": [{"filename": path, "content": "untrusted = True"}],
        })
