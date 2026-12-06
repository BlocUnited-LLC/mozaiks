"""ServiceAgent emits source once; canonical consumers build the file representation."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from factory_app.workflows.AppGenerator.tools.code_file_utils import save_generated_code
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from tests.test_continuous_deterministic_materialization import _load_models

WORKFLOWS = Path(__file__).resolve().parents[1] / "factory_app/workflows"
SERVICE_PATH = "modules/reports/backend/service.py"
SOURCE = "def summarize_titles(records):\n    return [row['title'] for row in records]\n"


@pytest.fixture(scope="module")
def service_model():
    return _load_models()["ServiceOutput"]


def _payload(path: str = SERVICE_PATH) -> dict:
    return {
        "python_files": [{
            "path": path, "kind": "service", "purpose": "Summarize report titles.",
            "contract_refs": [], "content": SOURCE,
        }],
        "deleted_files": [],
        "agent_message": "Implemented the report helper.",
    }


def test_typed_source_is_sufficient_for_model_validation_and_file_extraction(service_model):
    output = service_model.model_validate(_payload()).model_dump(mode="json")
    assert "code_files" not in output
    assert extract_code_file_map_from_payload(output) == {SERVICE_PATH: SOURCE}


@pytest.mark.parametrize("mirror", [[], [{"filename": SERVICE_PATH, "content": "conflicting source"}]])
def test_service_model_rejects_the_obsolete_authored_mirror(service_model, mirror):
    with pytest.raises(ValidationError) as rejected:
        service_model.model_validate({**_payload(), "code_files": mirror})
    assert any(error["loc"] == ("code_files",) and error["type"] == "extra_forbidden"
               for error in rejected.value.errors())


def test_typed_only_output_reaches_persisted_files_and_keeps_deletion_semantics(service_model):
    obsolete = "modules/reports/backend/old_helper.py"
    payload = {**_payload(), "deleted_files": [obsolete]}
    output = service_model.model_validate(payload).model_dump(mode="json")
    context = ContextVariablesBridge({
        "code_files": [{"filename": obsolete, "content": "old source"}],
        "current_build_task": {"owned_paths": [SERVICE_PATH, obsolete]},
    })

    result = save_generated_code(StructuredOutputOverlay(context, output))

    assert result == {"saved_files": [SERVICE_PATH], "deleted_files": [obsolete]}
    assert context.snapshot()["code_files"] == [{"filename": SERVICE_PATH, "content": SOURCE}]
    assert context.snapshot()["deleted_files"] == [obsolete]
    assert "code_files" not in output


@pytest.mark.parametrize("stale_companion", [False, True])
def test_scoped_handler_compiles_with_its_admitted_companions_among_stock_modules(stale_companion):
    from tests.test_appgenerator_module_write_actions import BACKEND, _closed, _contract, _plan
    from tests.test_content_starter_materialization import APPROVED_DATA, PACK

    files = extract_code_file_map_from_payload(_closed())
    content_manifest = "modules/content/module.yaml"
    files[content_manifest] = (PACK / "templates" / content_manifest).read_text(encoding="utf-8")
    plan, contract = _plan(), _contract()
    plan["capability_packs"].append({"capability_pack_id": "content", "capability_source": "generated_module"})
    contract["surfaces"].extend(deepcopy(APPROVED_DATA["surfaces"]))
    handler, service = f"{BACKEND}/handler.py", f"{BACKEND}/service.py"
    if stale_companion:
        files[service] = "from .schemas import MissingSchema\n"
    context = ContextVariablesBridge({"app_build_plan": plan, "data_contract": contract, "generated_files": files,
                                      "current_build_task": {"owned_paths": [handler]}})
    request = StructuredOutputOverlay(context, {"python_files": [], "code_files": []})
    if stale_companion:
        with pytest.raises(ValueError, match="service.py:1: imports .*MissingSchema"):
            save_generated_code(request)
        assert not context.get("code_files")
    else:
        assert save_generated_code(request)["saved_files"] == [handler]
        rendered = context.get("code_files")[0]["content"]
        assert "async def list_tasks(" in rendered and "async def create_task(" in rendered
    assert context.snapshot()["generated_files"] == files


async def _admit_typed_service(monkeypatch, output, *, owned_paths=None, context=None, prompts=None,
                               agent=None, prior_failure=None):
    task = {
        "task_id": "report_services", "task_type": "business_services", "initial_agent": "ServiceAgent",
        "initial_message": "Implement the report helper.", "owned_paths": owned_paths or [SERVICE_PATH],
        "capability_pack_id": "reports", "depends_on": [],
    }
    context = {**(context or {}), "app_build_plan": {"build_tasks": [task], "capability_packs": [], "pages": []}}

    async def run(_runner, _request):
        if prompts is not None:
            prompts.append(_request.prompt)
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output=deepcopy(output))

    if agent is None:
        monkeypatch.setattr(task_batches.AG2TaskBatchRunner, "run", run)
        agent = object()
    config = task_batches.load_task_batches_config("AppGenerator", workflows_root=WORKFLOWS)
    assert config is not None
    return await task_batches._run_one_task(
        workflow_name="AppGenerator", batch=config.batches[0], task=task, all_task_items=[task],
        base_context=context, completed_task_outputs={}, current_batch_outputs={}, agents={"ServiceAgent": agent},
        chat_id="typed-service", app_id="typed-service", user_id="owner", semaphore=asyncio.Semaphore(1),
        fresh_agents_per_task=False, agents_factory=None, context_authority_policy=None,
        prior_failure=prior_failure, recovery_episode=prior_failure is not None,
    )


@pytest.mark.asyncio
async def test_service_repair_shows_literal_source_and_retains_checkpoint(monkeypatch):
    from tests.test_ui_worker_context_acceptance import _agent

    source = 'def marker():\r\n    return r"\\n"\r\n'
    broken = source + "INCOMPLETE = (\n"
    candidate = _payload()
    candidate["python_files"][0]["content"] = broken
    agent, provider, _, _ = await _agent(monkeypatch, "AppGenerator", "ServiceAgent", {}, candidate)
    with pytest.raises(task_batches._TaskRejected) as rejected:
        await _admit_typed_service(monkeypatch, candidate, agent=agent)
    evidence = rejected.value.evidence
    assert evidence["rejected_output"] == candidate

    fixed = deepcopy(candidate)
    fixed["python_files"][0]["content"] = source
    provider.output = fixed
    admitted = await _admit_typed_service(monkeypatch, fixed, agent=agent, prior_failure=evidence)
    assert extract_code_file_map_from_payload(admitted) == {SERVICE_PATH: source}
    first, retry = [next(message["content"] for message in call["messages"]
                         if "[TASK BATCH CONTEXT]" in message["content"]) for call in provider.calls]
    assert "[REJECTED TASK OUTPUT]" not in first
    display = retry.split("[REJECTED TASK OUTPUT]\n", 1)[1]
    assert display.count(SERVICE_PATH) == 1 and display.count(candidate["agent_message"]) == 1
    assert f"python_files[0].content\n{broken}" in display
    assert evidence["rejected_output"]["python_files"][0]["content"] == broken


def test_service_repair_caps_the_display_of_large_rejections():
    candidate = _payload()
    candidate["python_files"][0]["content"] = "# padding\n" * 5000
    shown = task_batches._service_repair_display(json.dumps(candidate))
    assert len(shown) <= task_batches._VALIDATION_FEEDBACK_LIMIT
    assert shown.endswith("[Rejected output display truncated]")


@pytest.mark.asyncio
@pytest.mark.parametrize("retains_method", [True, False])
async def test_feature_service_worker_retains_selected_custom_read(monkeypatch, retains_method):
    from unittest.mock import AsyncMock

    import yaml

    from factory_app.workflows._shared import revision_app_source

    manifest = "modules/reports/module.yaml"
    handler = "modules/reports/backend/handler.py"
    base = "modules/reports/backend/base_handler.py"
    approved = {"id": "summary", "handler_method": "summarize_titles", "permissions": []}
    selected = {
        manifest: yaml.safe_dump({"module": {"id": "reports", "handler": "backend.handler:Reports"},
                                  "actions": [approved, {"id": "retired_action", "handler_method": "retired_action"}]}),
        base: "class BaseReports:\n    async def summarize_titles(self, ctx):\n        return ['source title']\n",
        handler: "from .base_handler import BaseReports\nclass Reports(BaseReports):\n    pass\n",
    }
    read = AsyncMock(return_value=(None, selected))
    monkeypatch.setattr(revision_app_source, "read_revision_source", read)
    effective = {**selected, manifest: yaml.safe_dump({
        "module": {"id": "reports", "handler": "backend.handler:Reports"},
        "actions": [{**approved, "permissions": ["reviewed_role"]}],
    })}
    context = {
        "build_mode": "revision", "workflow_sequence": "design_revision",
        "revision_source_artifact_version_id": "selected-app", "generated_files": effective,
        "design_surface_map": {"surfaces": [{"owner": "app", "surface_id": "reports", "surface_kind": "module",
                                             "custom_reads": ["summary"]}]},
    }
    output = {"code_files": [
        {"filename": handler, "content": selected[handler]},
        {"filename": base, "content": selected[base] if retains_method else "class BaseReports:\n    pass\n"},
    ]}
    prompts = []
    run = _admit_typed_service(monkeypatch, output, owned_paths=[handler, base], context=context, prompts=prompts)
    if retains_method:
        result = await run
        assert extract_code_file_map_from_payload(result)[base] == selected[base]
    else:
        with pytest.raises(task_batches._TaskRejected, match="does not implement it"):
            await run
    evidence = prompts[0].split("[RETAINED CUSTOM IMPLEMENTATIONS]")[-1]
    assert '"summary":"summarize_titles"' in evidence
    assert "source title" in evidence and "retired_action" not in evidence


@pytest.mark.asyncio
async def test_task_admission_materializes_internal_code_files_from_typed_source(service_model, monkeypatch):
    output = service_model.model_validate(_payload()).model_dump(mode="json")

    admitted = await _admit_typed_service(monkeypatch, output)

    assert admitted["code_files"] == [{"filename": SERVICE_PATH, "content": SOURCE}]
    assert admitted["python_files"] == output["python_files"]
    assert "code_files" not in output


@pytest.mark.asyncio
async def test_typed_only_task_still_rejects_files_outside_its_ownership(service_model, monkeypatch):
    foreign = "modules/other/backend/service.py"
    output = service_model.model_validate(_payload(foreign)).model_dump(mode="json")

    with pytest.raises(task_batches._TaskRejected) as rejected:
        await _admit_typed_service(monkeypatch, output)

    assert rejected.value.evidence["failure_kind"] == "output_rejected"
    assert foreign in rejected.value.evidence["error"]
