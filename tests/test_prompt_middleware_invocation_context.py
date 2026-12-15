from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.context_utils import TaskBatchEnvelope
from mozaiksai.core.workflow.execution.middleware import MozaiksPromptMiddleware


def test_worker_references_only_declared_mirrors_and_keeps_typed_hooks_and_templates():
    task = {"task_id": "a", "owned_paths": ["page.yaml"]}
    variables = {
        "current_task_batch_id": "build", "current_task_id": "a", "current_task": task,
        "current_build_task": task, "dependency_task_outputs": {"module": "accepted"},
    }
    envelope = TaskBatchEnvelope.from_context(variables)
    seen = []

    def render(*, exposures=(), batch="build"):
        runner = MozaiksPromptMiddleware(
            None, None, agent_name="Worker", base_system_message="Generate.",
            middleware_functions=[lambda agent, history: seen.append(agent.context_variables)],
            context_bridge=ContextVariablesBridge({}), context_variables=["current_build_task"],
            context_exposures=exposures,
        )
        call = SimpleNamespace(
            variables={**variables, "current_task_batch_id": batch},
            dependencies={TaskBatchEnvelope: envelope}, prompt=[],
        )

        async def receive(_events, run):
            return run.prompt[0]

        return asyncio.run(runner.on_llm_call(receive, [], call))

    message = render()
    assert "See current_task" in message and "page.yaml" not in message
    assert "DEPENDENCY_TASK_OUTPUTS" not in message and "accepted" not in message
    assert seen == [{"current_build_task": task}]
    assert "page.yaml" in render(batch="another")
    assert "page.yaml" in render(exposures=[{"variables": ["current_build_task"], "template": "{current_build_task}"}])


def test_scoped_brief_references_only_exact_task_mirrors():
    task = {"task_id": "a", "name": "Review", "brief": "Create a custom review."}
    dependencies = {"source": {"files": ["source.py"], "_ag2_task_lifecycle": {"events": ["prior reply"]}}}
    variables = {
        "current_task_batch_id": "build", "current_task_id": "a", "current_task": task,
        "current_build_task": task, "dependency_task_outputs": dependencies,
    }
    envelope = TaskBatchEnvelope.from_context(variables, include_lifecycle=False, prompt_field="brief")
    prompt = envelope.prompt(task["brief"], echo_identity=False, response_fields={"workflow_name": "name"})
    assert prompt.count(task["brief"]) == 1 and "source.py" in prompt and "prior reply" not in prompt
    view = envelope.exposure_context(variables, variables)
    assert "See current_task" in view["current_build_task"]
    assert "See dependency_task_outputs" in view["dependency_task_outputs"]
    changed = {**variables, "current_build_task": {**task, "brief": "A different assignment."}}
    assert envelope.exposure_context(changed, changed) is changed


def test_first_planner_call_carries_verified_login_and_module_task_ownership(tmp_path, monkeypatch):
    from factory_app.workflows.AppGenerator.tools.hook_file_contract_context import (
        inject_cookie_cutter_contracts_context,
    )
    from tests.test_revision_result_module_coverage import _case

    root = Path(__file__).resolve().parents[1] / "factory_app"
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(root / "workflows"))
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(root / "build_context"))
    ctx, _ = _case(tmp_path)
    ctx["upstream_workflow_bundle_artifact_version_id"] = ctx["workflow_bundle_artifact_version_id"]
    ctx.update(revision_source_artifact_version_id="approved-source", retained_feature_login={
        "source_artifact_version_id": "approved-source", "auth_strategy": "basic-login", "auth_mode": "brokered_oidc",
    }, revision_result_module_coverage={"tasks": {"module_contract": True, "data_models": True, "business_services": True}})

    async def outbound(state):
        hook = MozaiksPromptMiddleware(None, None, middleware_functions=[inject_cookie_cutter_contracts_context],
                                       agent_name="AppPlanAgent", base_system_message="Plan the approved app.",
                                       context_bridge=ContextVariablesBridge(state))
        async def receive(_events, run):
            return run.prompt[0]
        # Runtime-only state supplied in the invocation cannot replace the closed hook inputs.
        run = SimpleNamespace(variables={"retained_feature_login": {"auth_strategy": "third-party"}},
                              dependencies={}, prompt=[])
        return await hook.on_llm_call(receive, [], run)

    text = asyncio.run(outbound(ctx))
    auth = json.dumps({"auth_strategy": "basic-login", "auth_mode": "brokered_oidc", "roles": []}, sort_keys=True)
    assert auth in text
    assert "data_models can own only modules/tasks/backend/schemas.py" in text
    assert "capability_pack_id and surface_id tasks, surface_kind module" in text
    assert "modules/tasks/backend/account_data_handler.py belongs to business_services" in text
    assert "approved-source" not in text
    assert auth not in asyncio.run(outbound({**ctx, "revision_source_artifact_version_id": "different-source"}))


def test_prompt_hooks_receive_task_scoped_variables_without_mutating_workflow_state(monkeypatch):
    from factory_app.workflows.AppGenerator.tools.hook_file_contract_context import (
        inject_cookie_cutter_contracts_context,
    )

    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(repo_root / "factory_app" / "workflows"))
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(repo_root / "factory_app" / "build_context"))

    workflow_context = ContextVariablesBridge({"workflow_value": "root", "current_build_task": None})
    task_context = {
        "current_build_task": {
            "task_type": "business_services",
            "capability_pack_id": "notes",
            "owned_paths": [
                "modules/notes/backend/policy.py",
                "modules/notes/backend/service.py",
            ],
        },
        "unlisted_value": "must-not-reach-prompt-hooks",
    }
    captured_context = {}

    def capture_context(agent, _messages):
        captured_context.update(agent.context_variables)

    runner = MozaiksPromptMiddleware(
        None,
        None,
        middleware_functions=[inject_cookie_cutter_contracts_context, capture_context],
        agent_name="ServiceAgent",
        base_system_message="Generate the assigned backend files.",
        context_bridge=workflow_context,
        context_variables=["current_build_task"],
    )

    prompt = asyncio.run(
        runner._run_prompt_middleware(SimpleNamespace(variables=task_context, prompt=[]))
    )

    assert "final artifact inventory, not a request to author every file" in prompt
    assert (
        "Code-rendered policy artifacts; omit from python_files:\n"
        "  - modules/notes/backend/policy.py"
    ) in prompt
    assert captured_context["workflow_value"] == "root"
    assert captured_context["current_build_task"] == task_context["current_build_task"]
    assert "unlisted_value" not in captured_context
    assert workflow_context.snapshot() == {"workflow_value": "root", "current_build_task": None}


def test_planner_receives_owners_for_reviewed_native_sharing_on_the_first_model_call(tmp_path, monkeypatch):
    from factory_app.workflows.AppGenerator.tools.hook_file_contract_context import (
        inject_cookie_cutter_contracts_context,
    )
    from mozaiksai.core.workflow.generator_support.design_access_policy import (
        access_policy_sha256,
        collection_read_grants,
        explicit_module_writes,
    )
    from tests.test_revision_result_module_coverage import _case, _design

    root = Path(__file__).resolve().parents[1] / "factory_app"
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(root / "workflows"))
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(root / "build_context"))
    ctx, source = _case(tmp_path)
    data, surfaces = ctx["data_contract"], ctx["design_surface_map"]
    data["surfaces"][0]["collections"][0]["read_grant"] = "verified_teammate"
    added = ["grant_task_read", "revoke_task_read"]
    surfaces["surfaces"][0]["owned_mutations"].extend(added)
    _design(ctx, data, surfaces)
    experience = {"pages": [{"route": "/tasks", "name": "Tasks", "ui_surface": "declarative_page"}]}
    summary = ctx["design_docs_build_artifact"]["commit_metadata"]["metadata"]["summary_payload"]
    summary["experience_spec"] = experience
    summary["access_policy_review"]["policy_sha256"] = access_policy_sha256(
        summary["access_policy"], experience, read_grants=collection_read_grants(data), module_writes=explicit_module_writes(data),
    )
    ctx.update(revision_source_artifact_version_id="selected", revision_added_module_actions={"tasks": added},
               revision_changed_page_routes=["/tasks"], experience_spec=experience, generated_files=source,
               refinement_request_meta={"build_family": "app_bundle", "build_record_id": "selected"},
               upstream_workflow_bundle_artifact_version_id=ctx["workflow_bundle_artifact_version_id"],
               retained_feature_login={"source_artifact_version_id": "selected", "auth_strategy": "basic-login",
                                       "auth_mode": "brokered_oidc"})
    source["modules/tasks/backend/base_handler.py"] = "class SelectedBase: pass\n"

    async def outbound(state):
        hook = MozaiksPromptMiddleware(None, None, middleware_functions=[inject_cookie_cutter_contracts_context],
                                       agent_name="AppPlanAgent", base_system_message="Plan the approved app.",
                                       context_bridge=ContextVariablesBridge(state))
        async def receive(_events, run):
            return run.prompt[0]
        run = SimpleNamespace(variables={"revision_added_module_actions": {"wrong": ["grant_secrets_read"]}}, dependencies={}, prompt=[])
        return await hook.on_llm_call(receive, [], run)

    before = asyncio.run(outbound({**ctx, "revision_added_module_actions": {"tasks": ["create_task"]}}))
    sent = asyncio.run(outbound(ctx))
    assert "Reviewed private record sharing" not in before and "grant_secrets_read" not in sent
    assert "Reviewed private record sharing for tasks" in sent and "grant_task_read on collection tasks" in sent
    assert "grant_task_read, revoke_task_read in modules/tasks/module.yaml" in sent
    assert "modules/tasks/contracts/events.yaml" in sent and "modules/tasks/contracts/grant_task_read.yaml" not in sent
    assert "one persistence_contract (DatabaseAgent)" in sent and "owning data/contract.json" in sent
    assert "hidden record metadata" in sent and "separately reviewed migration" in sent
    assert all(f"modules/tasks/backend/{name}.py" in sent for name in ("handler", "base_handler", "service", "policy", "repo", "account_data_handler", "schemas"))
    assert "page_bundle (AppSchemaAgent) owns ui/pages/tasks.yaml" in sent
    assert '"auth_mode": "brokered_oidc", "auth_strategy": "basic-login", "roles": []' in sent
