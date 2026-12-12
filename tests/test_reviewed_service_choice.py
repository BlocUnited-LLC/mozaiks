from __future__ import annotations

import asyncio
import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools import reviewed_service_choice as service
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    access_policy_sha256,
    collection_read_grants,
)
from mozaiksai.core.workflow.generator_support.module_account_data import (
    account_data_handler_path,
    materialize_task_module_account_handlers,
)
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    materialize_module_schemas,
)
from tests.test_appgenerator_module_write_actions import (
    BACKEND,
    MANIFEST,
    MODULE,
    SCHEMAS,
    _closed,
    _contract,
    _files,
    _plan,
)
from tests.test_appgenerator_module_write_actions import _output as module_output
from tests.test_module_contract_raw_companions import _batch


def _output(files):
    return {"code_files": [{"filename": path, "content": text} for path, text in files.items()]}


@pytest.fixture
def reviewed_service(monkeypatch):
    old = _contract()
    base = _files(old)
    base["data/contract.json"] = json.dumps(old)
    custom = {"id": "summarize_tasks", "description": "Task count", "handler_method": "summarize_tasks",
              "ask_context_safe": True, "output_schema": {"type": "object", "required": ["count"],
              "properties": {"count": {"type": ["integer", "null"]}}}}
    def declare(files):
        doc = yaml.safe_load(files[MANIFEST])
        doc["actions"].append(deepcopy(custom))
        files[MANIFEST] = yaml.safe_dump(doc)
    declare(base)
    base[BACKEND + "/base_handler.py"] = (
        "class BaseHandler:\n    async def summarize_tasks(self, ctx):\n        from . import service\n"
        "        return await service.summarize_tasks(ctx)\n"
    )
    handler = BACKEND + "/handler.py"
    base[handler] = base[handler].replace("class TaskManagementHandler:", "from .base_handler import BaseHandler\n\nclass TaskManagementHandler(BaseHandler):")
    base[BACKEND + "/service.py"] += "\nasync def summarize_tasks(ctx):\n    return {'count': None}\n"
    data = deepcopy(old)
    data["surfaces"][0]["collections"][0]["read_grant"] = "verified_teammate"
    surfaces = {"surfaces": [{"surface_id": MODULE, "owner": "app", "surface_kind": "module", "primary_entities": ["Task"],
                              "owned_mutations": ["grant_task_read", "revoke_task_read"], "custom_reads": ["summarize_tasks"]}]}
    next_files = extract_code_file_map_from_payload(_closed(module_output([custom]), contract=data, design_surface_map=surfaces))
    next_files.update(materialize_module_schemas(next_files, app_build_plan=_plan(), data_contract=data))
    policy = {"roles": [], "grants": []}
    summary = {"experience_spec": {"pages": []}, "surface_map": surfaces, "data_contract": data, "access_policy": policy,
               "access_policy_review": {"build_id": "refined", "target_app_id": "app", "status": "approved",
                                        "review_id": "review", "reviewed_by": "owner",
                                        "policy_sha256": access_policy_sha256(policy, {"pages": []}, read_grants=collection_read_grants(data))}}
    task = {"task_id": "services", "task_type": "business_services", "capability_pack_id": MODULE, "surface_id": MODULE,
            "surface_kind": "module", "initial_agent": "ServiceAgent", "initial_message": "Add sharing, preserve the task count",
            "owned_paths": [BACKEND + "/" + name + ".py" for name in ("base_handler", "handler", "service", "repo", "policy")],
            "depends_on": ["manifest", "models"], "acceptance_criteria": ["Owner can grant and revoke reads."]}
    plan = _plan()
    plan["capability_packs"][0]["surface_id"] = MODULE
    plan["build_tasks"] = [task, {"task_id": "manifest", "task_type": "module_contract", "owned_paths": [MANIFEST]},
                           {"task_id": "models", "task_type": "data_models", "owned_paths": [SCHEMAS]}]
    dispatched = {**deepcopy(task), "current_build_task": deepcopy(task)}
    binding = {"build_id": "refined", "target_app_id": "app", "phase": "refinement", "build_registry_id": "registry"}
    context = {"build_mode": "revision", "workflow_sequence": "design_revision", "revision_scope": "feature",
               "change_intent": {"requires_app_contract_revision": True}, "run_build_binding": binding,
               "refinement_request": "Share a single task with the teammate I choose and let me revoke it.",
               "refinement_request_meta": {"build_family": "app_bundle", "build_record_id": "accepted"},
               "app_build_plan": plan, "design_surface_map": surfaces, "revision_source_artifact_version_id": "accepted",
               "data_contract": data, "app_task_batch_items": [dispatched], "user_id": "owner", "generated_files": dict(base),
               "subscription_contract": {"contract_required": False}, "design_docs_build_artifact": {
                   "_id": "design", "app_id": "app", "build_family": "design_docs", "build_key": "design_docs",
                   "source_workflow": "DesignDocs", "lifecycle_status": "draft",
                   "commit_metadata": {"author_user_id": "owner", "metadata": {"summary_payload": summary}},
               }}
    record = SimpleNamespace(id="accepted", build_family="app_bundle", build_key="app_bundle",
                             commit_metadata=SimpleNamespace(metadata={"build_id": "before", "bundle_name": "tasks"}),
                             files_manifest=[SimpleNamespace(path="tasks/tasks.zip", content_type="application/zip", sha256="e" * 64)])
    baseline = AsyncMock(return_value=(record, base))
    monkeypatch.setattr(service, "read_revision_source", baseline)
    # The ordinary retained-source authoring hint reads through the same immutable-source boundary.
    monkeypatch.setattr("factory_app.workflows._shared.revision_app_source.read_revision_source", baseline)
    dependencies = {"manifest": _output({MANIFEST: next_files[MANIFEST]}), "models": _output({SCHEMAS: next_files[SCHEMAS]})}
    return dispatched, context, dependencies


def _assign_service_path(task, context, path):
    for owner in (task, task["current_build_task"], context["app_build_plan"]["build_tasks"][0]):
        owner["owned_paths"].append(path)


def _assign_accepted_account_handler(task, context):
    path = account_data_handler_path(MODULE)
    _assign_service_path(task, context, path)
    _, baseline = service.read_revision_source.return_value
    accepted = materialize_task_module_account_handlers(
        {}, task=task, app_build_plan=context["app_build_plan"], data_contract=json.loads(baseline["data/contract.json"]),
    )
    baseline[path] = context["generated_files"][path] = accepted[path]
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["use_compiled", "author_module"])
@pytest.mark.parametrize("owns_account_handler", [False, True])
async def test_reviewed_sharing_enters_the_service_worker_and_uses_normal_file_admission(
    reviewed_service, monkeypatch, decision, owns_account_handler,
):
    task, context, dependencies = reviewed_service
    if owns_account_handler:
        _assign_accepted_account_handler(task, context)
    offers = []
    async def reply(request):
        if request.response_model is None:
            return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output=_output({
                path: content for path, content in context["generated_files"].items()
                if path in task["owned_paths"] and not path.endswith("/policy.py")
            }))
        assert request.agent_name == "ServiceAgent" and request.response_model.__name__ == "ReviewedModuleChoice"
        evidence = json.loads(request.prompt)
        offers.append(evidence)
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output={
            "candidate_sha256": evidence["candidate_sha256"], "decision": decision,
        })
    runner = AsyncMock(side_effect=reply)
    monkeypatch.setattr(task_batches.AG2TaskBatchRunner, "run", runner)
    result = await task_batches._run_one_task(
        workflow_name="AppGenerator", batch=_batch(), task=task, all_task_items=[task],
        base_context=context, completed_task_outputs=dependencies, current_batch_outputs={},
        agents={"ServiceAgent": object()}, chat_id="refinement", app_id="app", user_id="owner",
        semaphore=asyncio.Semaphore(1), fresh_agents_per_task=False, agents_factory=None, context_authority_policy=None,
    )
    [offer] = offers
    assert runner.await_count == (1 if decision == "use_compiled" else 2)
    assert offer["source_build_id"] == "before" and offer["source_artifact_version_id"] == "accepted"
    assert offer["source_bundle_sha256"] == "e" * 64
    assert offer["refinement_request"] == context["refinement_request"]
    assert offer["reviewed_new_actions"] == ["grant_task_read", "revoke_task_read"]
    assert offer["unchanged_custom_actions"] == ["summarize_tasks"] and "dependency_graph" in offer
    files = {f["filename"]: f["content"] for f in result["code_files"]}
    assert set(files) == set(task["owned_paths"])
    assert "return {'count': None}" in files[BACKEND + "/service.py"]
    assert "set_read_grantee" in files[BACKEND + "/repo.py"]
    if owns_account_handler:
        rendered = materialize_task_module_account_handlers(
            {}, task=task, app_build_plan=context["app_build_plan"], data_contract=context["data_contract"],
        )
        path = account_data_handler_path(MODULE)
        assert files[path] == rendered[path]
        assert offer["compiled_sha256"][path] == hashlib.sha256(rendered[path].encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "custom_access", "custom_schema", "native_input", "entitlement", "custom_addition", "missing_sibling", "changed_source",
    "custom_account_handler", "unrecognized_helper",
])
async def test_incompatible_sharing_keeps_ordinary_service_authoring(reviewed_service, fault):
    task, context, deps = reviewed_service
    emitted = deps["manifest"]["code_files"][0]
    manifest = yaml.safe_load(emitted["content"])
    action = next(a for a in manifest["actions"] if a["id"] == "summarize_tasks")
    if fault == "custom_access":
        action["ask_context_safe"] = False
    elif fault == "custom_schema":
        action["output_schema"]["properties"]["count"]["type"] = "integer"
    elif fault == "native_input":
        create = next(a for a in manifest["actions"] if a["id"] == "create_task")
        create["input_schema"]["required"].append("description")
    elif fault == "entitlement":
        action["entitlement_gate"] = "tasks.paid"
    elif fault == "custom_addition":
        manifest["actions"].append({**action, "id": "email_summary"})
    elif fault == "missing_sibling":
        del deps["models"]
    elif fault == "custom_account_handler":
        path = _assign_accepted_account_handler(task, context)
        _, baseline = service.read_revision_source.return_value
        baseline[path] = context["generated_files"][path] = "# App-specific account handling\n" + baseline[path]
    elif fault == "unrecognized_helper":
        path = BACKEND + "/other_handler.py"
        _assign_service_path(task, context, path)
        _, baseline = service.read_revision_source.return_value
        baseline[path] = context["generated_files"][path] = "class OtherHandler:\n    pass\n"
    else:
        context["generated_files"][BACKEND + "/service.py"] += "# newer work\n"
    emitted["content"] = yaml.safe_dump(manifest)
    assert await service.reviewed_service_offer(task, context, {**context, "dependency_task_outputs": deps}) is None
