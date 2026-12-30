"""Business services tasks are steered to the two-file handler split (live AppGenerator chat 601d2f56 at OSS 157b92ec).

The canonical contract ships every generated module with ``backend/base_handler.py``
(the implementation base class) and ``backend/handler.py`` (the exact
``module.yaml`` ``module.handler`` class, a workspace subclass). The planner
gave ``tt_business_services_crm_core`` ownership of base_handler.py but an
initial_message that read "Implement backend/handler.py, backend/service.py,
backend/repo.py, backend/policy.py for CRM Core". ServiceAgent's only worked
example showed a flat handler.py, so the worker wrote a flat ``CrmCoreModule``
plus a policy copy. Attempt 1 was rejected only for the policy copy, because
the policy rejection stopped validation before the ownership check; attempt 2
dropped the policy and was rejected for the missing base_handler.py with no
round left, which ended the run.

The fixture holds the planner's crm_core tasks from the AG2 WAL, the crm_core
data_contract surface, and the recorded failure.
"""

from __future__ import annotations

import ast
import json
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools import app_plan_review
from factory_app.workflows.AppGenerator.tools.app_plan_review import review_app_build_plan
from factory_app.workflows.AppGenerator.tools.hydrate_app_build_plan_context import (
    hydrate_app_build_plan_context,
)
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge, _compose_prompt_sections
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.module_policy import render_module_policy
from mozaiksai.core.workflow.generator_support.module_revision import bind_module_generation_context
from mozaiksai.core.workflow.generator_support.module_write_actions import close_module_actions
from tests import test_appgenerator_module_write_actions as writes
from tests.reviewed_pack_fixture import reviewed_pack_fixture
from tests.test_continuous_deterministic_materialization import _load_models

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
LIVE = FIXTURES / "business_services_split_live_601d2f56.json"
REVIEW_FIXTURE = FIXTURES / "appplan_review_live_20eb8742.json"
NOTE = "Handler split ("


@pytest.fixture(autouse=True)
def _load_factory_contracts():
    _load_models()


def _live() -> dict:
    return json.loads(LIVE.read_text(encoding="utf-8"))


def _task(plan: dict, task_type: str) -> dict:
    return next(task for task in plan["build_tasks"] if task["task_type"] == task_type)


def _authored_segment(message: str) -> str:
    return message.split("Author and emit:", 1)[1].split(". Code renders", 1)[0] if "Author and emit:" in message else ""


def test_fixture_records_the_live_evidence():
    live = _live()
    services = _task(live, "business_services")
    assert "modules/crm_core/backend/base_handler.py" in services["owned_paths"]
    assert "base_handler" not in services["initial_message"]
    assert "backend/policy.py" in services["initial_message"]
    failure = live["live_task_failure"]
    assert failure["recoverable"] is False and failure["attempts"] == 2
    assert "did not emit required owned_paths: ['modules/crm_core/backend/base_handler.py']" in failure["error"]
    assert "modules/crm_core/backend/base_handler.py" not in failure["rejected_output_paths"]
    assert live["live_module_handler"] == "backend.handler:CrmCoreModule"


def test_plan_review_restates_the_split_in_the_live_business_services_task():
    live = _live()
    plan = {"build_tasks": deepcopy(live["build_tasks"])}
    context = ContextVariablesBridge({"data_contract": live["data_contract"]})

    repairs = app_plan_review._restate_handler_split(plan, context)

    message = _task(plan, "business_services")["initial_message"]
    assert message.startswith(_task(live, "business_services")["initial_message"])
    assert NOTE in message
    # The class the module contract later declared live, and the split around it.
    assert live["live_module_handler"] in message
    assert "class CrmCoreBaseModule" in message
    assert "class CrmCoreModule(CrmCoreBaseModule)" in message
    assert "from .base_handler import CrmCoreBaseModule" in message
    authored = _authored_segment(message)
    for name in ("base_handler", "handler", "service", "repo"):
        assert f"modules/crm_core/backend/{name}.py" in authored
    assert "policy.py" not in authored
    assert "do not author them: modules/crm_core/backend/policy.py, modules/crm_core/backend/schemas.py" in message
    assert "constructed CRUD and read methods to CrmCoreModule" in message
    assert "protected app-wide writes to implement with their declared request contracts" in message
    # Both tasks name one class.
    assert live["live_module_handler"] in _task(plan, "module_contract")["initial_message"]
    assert len(repairs) == 2
    # Idempotent: a second review pass adds nothing.
    assert app_plan_review._restate_handler_split(plan, context) == []


def test_plan_review_keeps_a_handler_class_the_plan_already_names():
    live = _live()
    plan = {"build_tasks": deepcopy(live["build_tasks"])}
    contract = _task(plan, "module_contract")
    contract["initial_message"] += " module.handler is backend.handler:CrmHandler."
    before = contract["initial_message"]

    app_plan_review._restate_handler_split(plan, ContextVariablesBridge({"data_contract": live["data_contract"]}))

    message = _task(plan, "business_services")["initial_message"]
    assert "`backend.handler:CrmHandler`" in message
    assert "class CrmHandler(CrmBaseHandler)" in message
    assert contract["initial_message"] == before


def _review(owns_base_handler: bool) -> dict:
    fixture = json.loads(REVIEW_FIXTURE.read_text(encoding="utf-8"))
    variables = deepcopy(fixture["context_variables"])
    # Exercise handler splitting for the approved free app. The archived
    # provider claim is unchanged on disk and is not authorized in this scenario.
    variables["capability_packs"] = []
    context = ContextVariablesBridge(reviewed_pack_fixture(variables, []))
    plan = deepcopy(fixture["AppBuildPlan"])
    plan["capability_packs"] = [pack for pack in plan["capability_packs"]
                                if pack["capability_source"] != "managed_capability"]
    services = _task(plan, "business_services")
    if owns_base_handler:
        services["owned_paths"].insert(1, "modules/customer_registry/backend/base_handler.py")
    result = review_app_build_plan(AppBuildPlan=plan, context_variables=context)
    assert result["outcome"] == "ready", result
    return detach(context.get("app_build_plan"))


def test_real_plan_review_restates_the_split_for_a_task_owning_base_handler():
    cached = _review(owns_base_handler=True)
    assert cached["initial_workspace_handlers"] == ["customer_registry"]
    message = _task(cached, "business_services")["initial_message"]
    assert NOTE in message
    assert "`backend.handler:CustomerRegistryModule`" in message
    assert "class CustomerRegistryModule(CustomerRegistryBaseModule)" in message
    assert "modules/customer_registry/backend/base_handler.py" in _authored_segment(message)
    assert "modules/customer_registry/backend/handler.py" not in _authored_segment(message)
    # Code renders the account-data handler of a module owning per_user collections.
    assert "modules/customer_registry/backend/account_data_handler.py" not in _authored_segment(message)
    assert "modules/customer_registry/backend/account_data_handler.py" in message.split("do not author them:", 1)[1]
    assert "backend.handler:CustomerRegistryModule" in _task(cached, "module_contract")["initial_message"]


def test_real_plan_review_leaves_a_task_without_base_handler_alone():
    cached = _review(owns_base_handler=False)
    assert NOTE not in _task(cached, "business_services")["initial_message"]


def _revision_services_task() -> dict:
    return {
        "task_id": "task_crm_core_services", "task_type": "business_services", "capability_pack_id": "crm_core",
        "initial_agent": "ServiceAgent", "initial_message": "Add the follow-up reminder action to CRM Core.",
        "owned_paths": [f"modules/crm_core/backend/{name}.py" for name in ("base_handler", "handler", "service", "repo")],
        "depends_on": [],
    }


def test_revision_note_uses_the_baseline_module_handler_not_the_naming_rule():
    """A revision plan has no module_contract task; the baseline module.yaml already names the class."""
    live = _live()
    plan = {"build_tasks": [_revision_services_task()]}
    baseline = yaml.safe_dump({
        "schema_version": "mozaiks.module.v1",
        "module": {"id": "crm_core", "handler": "backend.handler:CRMCoreModule"},
        "actions": [],
    })
    context = ContextVariablesBridge({
        "build_mode": "revision", "data_contract": live["data_contract"],
        "generated_files": {"modules/crm_core/module.yaml": baseline},
    })

    app_plan_review._restate_handler_split(plan, context)

    message = plan["build_tasks"][0]["initial_message"]
    assert "The existing module.yaml declares module.handler `backend.handler:CRMCoreModule`." in message
    assert "class CRMCoreModule(CRMCoreBaseModule)" in message
    assert "CrmCoreModule" not in message
    assert "naming rule" not in message


def test_a_convention_name_is_not_presented_as_declared_authority():
    live = _live()
    plan = {"build_tasks": [_revision_services_task()]}

    app_plan_review._restate_handler_split(plan, ContextVariablesBridge({"data_contract": live["data_contract"]}))

    message = plan["build_tasks"][0]["initial_message"]
    assert "authoritative" not in message
    assert "No declared module.handler exists yet; by the module-contract naming rule it is" in message
    assert "If the accepted module.yaml declares another class, use that class" in message


@pytest.mark.parametrize("collections", [True, False])
def test_an_owned_schemas_file_is_listed_once(collections):
    live = _live()
    task = _revision_services_task()
    task["owned_paths"].append("modules/crm_core/backend/schemas.py")
    contract = live["data_contract"] if collections else {"version": "1", "surfaces": []}

    app_plan_review._restate_handler_split({"build_tasks": [task]}, ContextVariablesBridge({"data_contract": contract}))

    message = task["initial_message"]
    in_authored = "modules/crm_core/backend/schemas.py" in _authored_segment(message)
    excluded = message.split("do not author them:", 1)[1] if "do not author them:" in message else ""
    in_excluded = "modules/crm_core/backend/schemas.py" in excluded
    # Code renders schemas.py for a module owning collections; otherwise the owning task writes it.
    assert (in_authored, in_excluded) == ((False, True) if collections else (True, False))


# --- One rejection reports every problem of the attempt -------------------------------------

MODULE = "task_management"
BACKEND = f"modules/{MODULE}/backend"
MANIFEST = f"modules/{MODULE}/module.yaml"


def _contract() -> dict:
    return {"version": "1", "surfaces": [{
        "surface_id": MODULE, "surface_kind": "module", "collections": [{
            "name": "tasks", "scope": "app", "tenancy": "per_user", "owner_field": "owner_id", "entity": "Task",
            "ownership": {"surface_id": MODULE, "surface_kind": "module"},
            "fields": [{"name": name, "type": "string", "required": True} for name in ("id", "title", "owner_id")],
        }],
    }]}


def _contract_output() -> dict:
    return {"module_contract": {
        "module_id": MODULE,
        "module_yaml": {
            "schema_version": "mozaiks.module.v1",
            "module": {"id": MODULE, "handler": "backend.handler:TaskManagementModule"},
            "actions": [
                *({"id": name, "handler_method": name} for name in ("create_task", "update_task", "delete_task")),
                {"id": "task_summary", "handler_method": "task_summary"},
            ],
        },
    }}


def _service_context() -> dict:
    tasks = [{
        "task_id": "contract", "task_type": "module_contract", "capability_pack_id": MODULE,
        "initial_agent": "ConfigMiddlewareAgent", "initial_message": "Declare task actions.",
        "owned_paths": [MANIFEST], "depends_on": [],
    }, {
        "task_id": "services", "task_type": "business_services", "capability_pack_id": MODULE,
        "initial_agent": "ServiceAgent", "initial_message": "Implement task summary dispatch.",
        "owned_paths": [f"{BACKEND}/{name}.py" for name in ("base_handler", "handler", "service", "repo", "policy")],
        "depends_on": ["contract"],
        "acceptance_criteria": ["policy.py includes per_user isolation matching the approved tenancy."],
    }]
    context = {
        "app_build_plan": {
            "capability_packs": [{
                "capability_pack_id": MODULE, "capability_source": "generated_module", "primary_entities": ["Task"],
            }],
            "pages": [], "build_tasks": tasks,
        },
        "data_contract": _contract(),
        "app_task_batch_items": [{**task, "current_build_task": deepcopy(task)} for task in tasks],
        "design_surface_map": {"surfaces": [{
            "surface_id": MODULE, "surface_kind": "module", "owner": "app", "primary_entities": ["Task"],
            "owned_mutations": ["create_task", "update_task", "delete_task"], "custom_reads": ["task_summary"],
        }]},
    }

    return context


async def _run_services_attempt(
    monkeypatch, authored: dict[str, str], *, service_requests=None, initial=False, write_enabled=False,
) -> dict:
    context = _service_context()
    if write_enabled:
        context["data_contract"] = writes._contract()
    if initial:
        context.update(build_mode="initial", workflow_sequence="build")
        plan = context["app_build_plan"]
        if write_enabled:
            plan["build_tasks"].insert(1, {
                "task_id": "models", "task_type": "data_models", "capability_pack_id": MODULE,
                "initial_agent": "ModelAgent", "initial_message": "Render approved schemas.",
                "owned_paths": [f"{BACKEND}/schemas.py"], "depends_on": ["contract"],
            })
            plan["build_tasks"][-1]["depends_on"].append("models")
        app_plan_review._restate_handler_split(plan, context)
        bind_module_generation_context(plan, context)
        context["app_task_batch_items"] = [
            {**task, "current_build_task": deepcopy(task)} for task in plan["build_tasks"]
        ]

    async def run(_runner, request):
        if request.task_id == "contract":
            output = _contract_output()
        else:
            assert request.task_id == "services"
            if service_requests is not None:
                service_requests.append(request)
            output = {"python_files": [{
                "path": path, "content": source, "purpose": "Custom task behavior", "contract_refs": [],
                "kind": "handler" if path.endswith("handler.py") else Path(path).stem,
            } for path, source in authored.items()]} if initial else {
                "code_files": [{"filename": path, "content": source} for path, source in authored.items()],
            }
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output=deepcopy(output))

    monkeypatch.setattr(task_batches.AG2TaskBatchRunner, "run", run)
    config = task_batches.load_task_batches_config("AppGenerator", workflows_root=ROOT / "factory_app" / "workflows")

    async def checkpoint(_updates):
        return None

    await task_batches.execute_task_batches_for_trigger(
        workflow_name="AppGenerator", trigger_agent="AppPlanAgent", batches_config=config,
        agents={"ConfigMiddlewareAgent": object(), "ModelAgent": object(), "ServiceAgent": object()}, context_variables=context,
        chat_id="handler-split", app_id="handler-split", user_id="owner",
        fresh_agents_per_task=False, parent_channel_id="handler-split-parent", checkpoint=checkpoint,
    )
    return context["app_task_batch_results"]


_FLAT_HANDLER = (
    "class TaskManagementModule:\n"
    "    async def task_summary(self, ctx, **params):\n"
    "        from . import service\n"
    "        return await service.task_summary(ctx)\n"
)
_SERVICE = (
    "async def task_summary(ctx):\n"
    "    from . import repo\n"
    "    result = await repo.list_tasks(ctx)\n"
    "    return {'total': result['total']}\n"
)
_POLICY_COPY = "def scoped_query(context, filters=None):\n    return dict(filters or {})\n"


@pytest.mark.asyncio
async def test_rejection_reports_the_policy_copy_and_the_missing_base_handler_together(monkeypatch):
    """Live attempt 1: flat handler.py plus a policy copy, no base_handler.py."""
    results = await _run_services_attempt(monkeypatch, {
        f"{BACKEND}/handler.py": _FLAT_HANDLER,
        f"{BACKEND}/service.py": _SERVICE,
        f"{BACKEND}/policy.py": _POLICY_COPY,
    })
    rejected = results["_failed"]["services"]
    assert rejected["failure_kind"] == "output_rejected"
    error = rejected["error"]
    assert f"{BACKEND}/policy.py: policy.py is rendered from data_contract; omit model-authored policy source" in error
    assert f"did not emit required owned_paths: ['{BACKEND}/base_handler.py']" in error
    # The retained candidate is the worker's own output, for the bounded correction.
    assert rejected["recoverable"] is True


@pytest.mark.asyncio
async def test_a_lone_policy_copy_is_still_reported_exactly(monkeypatch):
    base = (
        "class TaskManagementBaseModule:\n"
        "    async def task_summary(self, ctx, **params):\n"
        "        from . import service\n"
        "        return await service.task_summary(ctx)\n"
    )
    handler = (
        "from .base_handler import TaskManagementBaseModule\n\n\n"
        "class TaskManagementModule(TaskManagementBaseModule):\n"
        '    """Workspace extensions."""\n'
    )
    results = await _run_services_attempt(monkeypatch, {
        f"{BACKEND}/base_handler.py": base,
        f"{BACKEND}/handler.py": handler,
        f"{BACKEND}/service.py": _SERVICE,
        f"{BACKEND}/policy.py": _POLICY_COPY,
    })
    assert results["_failed"]["services"]["error"] == (
        f"{BACKEND}/policy.py: policy.py is rendered from data_contract; omit model-authored policy source"
    )


_BASE = (
    "class TaskManagementBaseModule:\n"
    "    async def task_summary(self, ctx, **params):\n"
    "        from . import service\n"
    "        return await service.task_summary(ctx)\n"
)


@pytest.mark.asyncio
async def test_initial_split_renders_only_the_empty_subclass_and_preserves_authored_extensions(monkeypatch, tmp_path):
    custom = {f"{BACKEND}/base_handler.py": _BASE, f"{BACKEND}/service.py": _SERVICE}
    requests = []
    results = await _run_services_attempt(monkeypatch, custom, initial=True, service_requests=requests)
    assert results["_meta"]["status"] == "completed", results.get("_failed")
    task = detach(requests[0].context_variables)["current_build_task"]
    assert "unless FILE CONTRACTS CONTEXT supplies the empty subclass" in task["initial_message"]
    assert f"{BACKEND}/handler.py" not in _authored_segment(task["initial_message"])
    assert f"{BACKEND}/handler.py" in task["owned_paths"]
    files = {row["filename"]: row["content"] for row in results["services"]["code_files"]}
    assert files[f"{BACKEND}/base_handler.py"] == _BASE
    assert _SERVICE.strip() in files[f"{BACKEND}/service.py"]
    path = f"{BACKEND}/handler.py"
    assert "from .base_handler import TaskManagementBaseModule" in files[path]
    [handler] = [node for node in ast.parse(files[path]).body if isinstance(node, ast.ClassDef)]
    assert handler.name == "TaskManagementModule"
    assert [ast.unparse(base) for base in handler.bases] == ["TaskManagementBaseModule"]
    methods = {method.name for method in handler.body if isinstance(method, ast.AsyncFunctionDef)}
    assert methods == {"list_tasks", "get_tasks"}
    empty, _ = writes._import_backend(tmp_path, monkeypatch, files, "initial_split")
    assert empty.TaskManagementModule.task_summary is empty.TaskManagementBaseModule.task_summary
    assert await empty.TaskManagementModule().task_summary(writes._context(writes._RawCollection(), "a")) == {"total": 0}
    override = (
        "from .base_handler import TaskManagementBaseModule\n\n"
        "class TaskManagementModule(TaskManagementBaseModule):\n"
        "    async def task_summary(self, ctx, **params):\n"
        "        summary = await super().task_summary(ctx, **params)\n"
        "        return {'label': f\"My tasks ({summary['total']})\"}\n"
    )
    results = await _run_services_attempt(monkeypatch, {**custom, path: override}, initial=True, write_enabled=True)
    assert results["_meta"]["status"] == "completed", results.get("_failed")
    files = {row["filename"]: row["content"] for key in ("models", "services") for row in results[key]["code_files"]}
    assert f"{BACKEND}/schemas.py" in files
    assert override in files[path]
    customized, _ = writes._import_backend(tmp_path, monkeypatch, files, "customized_split")
    instance = customized.TaskManagementModule()
    storage = writes._RawCollection()
    owner, other = writes._context(storage, "a"), writes._context(storage, "b")
    await instance.create_task(owner, title="Private task")
    assert await instance.task_summary(owner) == {"label": "My tasks (1)"}
    assert await instance.task_summary(other) == {"label": "My tasks (0)"}


@pytest.mark.asyncio
async def test_missing_handler_needs_the_declared_base_class(monkeypatch):
    results = await _run_services_attempt(monkeypatch, {
        f"{BACKEND}/base_handler.py": _BASE.replace("TaskManagementBaseModule", "OtherModule"),
        f"{BACKEND}/service.py": _SERVICE,
    }, initial=True)
    assert "define class TaskManagementBaseModule" in results["_failed"]["services"]["error"]
    results = await _run_services_attempt(monkeypatch, {
        f"{BACKEND}/base_handler.py": _BASE, f"{BACKEND}/handler.py": "  ", f"{BACKEND}/service.py": _SERVICE,
    }, initial=True)
    assert "omit an empty file" in results["_failed"]["services"]["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"build_mode": "revision"}, {"revision_source_artifact_version_id": "existing"},
    {"workflow_sequence": "full_rebuild"}, {"brownfield_build_path": "existing"},
    {"run_build_binding": {"phase": "revision"}}, {"brownfield_registration": {"workspace": "existing"}},
])
async def test_resumed_plan_drops_stale_initial_handler_authority(change):
    context = _service_context()
    context["build_mode"] = "initial"
    plan = context["app_build_plan"]
    app_plan_review._restate_handler_split(plan, context)
    bind_module_generation_context(plan, context)
    assert plan["initial_workspace_handlers"] == [MODULE]
    wire = deepcopy(plan)
    app_plan_review.strip_reviewed_plan_fields(wire)
    assert "initial_workspace_handlers" not in wire
    context.update(change)
    await hydrate_app_build_plan_context(context)
    assert "initial_workspace_handlers" not in context["app_build_plan"]


@pytest.mark.asyncio
async def test_resuming_after_service_completion_keeps_the_dispatched_plan_stable():
    context = _service_context()
    context["build_mode"] = "initial"
    plan = context["app_build_plan"]
    app_plan_review._restate_handler_split(plan, context)
    context["app_task_batch_items"] = [{**t, "current_build_task": deepcopy(t)} for t in plan["build_tasks"]]
    bind_module_generation_context(plan, context)
    dispatched = deepcopy(plan)
    context["generated_files"] = {f"{BACKEND}/handler.py": "# workspace", f"{BACKEND}/base_handler.py": _BASE}
    await hydrate_app_build_plan_context(context)
    assert context["app_build_plan"] == dispatched
    plan.pop("initial_workspace_handlers")
    await hydrate_app_build_plan_context(context)
    assert "initial_workspace_handlers" not in context["app_build_plan"]


def test_contract_infers_only_owned_layers_and_retains_custom_metadata():
    context = _service_context()
    plan = context["app_build_plan"]
    task = plan["build_tasks"][-1]
    task["owned_paths"].append(f"{BACKEND}/helper.py")
    plan["build_tasks"].append({
        "capability_pack_id": MODULE, "task_type": "data_models", "owned_paths": [f"{BACKEND}/schemas.py"],
    })
    output = _contract_output()
    custom = [
        {"path": "backend/service.py", "kind": "service", "purpose": "Custom summary", "contract_refs": ["task_summary"]},
        {"path": "backend/admin.py", "kind": "admin_hook", "purpose": "Panel", "contract_refs": ["admin_yaml"]},
    ]
    output["module_contract"]["python_stubs"] = deepcopy(custom)

    def close(payload):
        return close_module_actions(payload, app_build_plan=plan, data_contract=_contract())

    result = close(output)
    stubs = result["module_contract"]["python_stubs"]
    assert stubs[:2] == custom == output["module_contract"]["python_stubs"]
    assert [stub["path"] for stub in stubs[2:]] == [
        f"backend/{name}.py" for name in ("base_handler", "handler", "repo", "policy", "schemas")
    ]
    assert close(result)["module_contract"]["python_stubs"] == stubs
    task["capability_pack_id"] = "other_module"
    assert close(output)["module_contract"]["python_stubs"] == [*custom, stubs[-1]]
    plan["capability_packs"][0]["capability_source"] = "build_pack"
    assert close(output)["module_contract"]["python_stubs"] == custom
    bind_module_generation_context(plan, {**context, "build_mode": "initial"})
    assert "initial_workspace_handlers" not in plan


@pytest.mark.parametrize("kinds", [["repo"], ["service", "service"]])
def test_ambiguous_standard_stubs_fail_closed(kinds):
    output = _contract_output()
    output["module_contract"]["python_stubs"] = [
        {"path": "backend/service.py", "kind": kind, "purpose": "Summary", "contract_refs": []} for kind in kinds
    ]
    with pytest.raises(ValueError, match="python_stubs"):
        close_module_actions(output, app_build_plan=_service_context()["app_build_plan"], data_contract=_contract())


@pytest.mark.asyncio
async def test_service_worker_sees_only_authored_paths_while_batch_still_renders_policy(monkeypatch):
    requests = []
    handler = "from .base_handler import TaskManagementBaseModule\n\nclass TaskManagementModule(TaskManagementBaseModule):\n    \"\"\"Workspace extensions.\"\"\"\n"
    results = await _run_services_attempt(monkeypatch, {
        f"{BACKEND}/base_handler.py": _BASE,
        f"{BACKEND}/handler.py": handler,
        f"{BACKEND}/service.py": _SERVICE,
    }, service_requests=requests)

    policy = f"{BACKEND}/policy.py"
    paths = [f"{BACKEND}/{name}.py" for name in ("base_handler", "handler", "service", "repo")]
    request, = requests
    variables = request.context_variables
    envelope = json.loads(request.prompt[request.prompt.index("{"):])
    for worker_task in (variables["current_task"], variables["current_build_task"], envelope["current_task"]):
        assert "current_build_task" not in worker_task
        assert worker_task["owned_paths"] == paths
        assert worker_task["factory_rendered_paths"] == [policy]
        assert "per_user isolation" in worker_task["acceptance_criteria"][0]
    assert variables["owned_paths"] == paths
    assert "Factory implements current_task.factory_rendered_paths" in request.prompt
    assert variables["app_build_plan"]["build_tasks"][-1]["owned_paths"] == [*paths, policy]
    assert results["_meta"]["status"] == "completed"
    assert results["services"]["_owned_paths"] == [*paths, policy]
    emitted = {f["filename"]: f["content"] for f in results["services"]["code_files"]}
    assert emitted[policy] == render_module_policy(MODULE, _contract()["surfaces"][0]["collections"])


@pytest.mark.asyncio
async def test_rejection_reports_an_unowned_file_and_a_missing_file_together(monkeypatch):
    results = await _run_services_attempt(monkeypatch, {
        f"{BACKEND}/handler.py": _FLAT_HANDLER,
        f"{BACKEND}/service.py": _SERVICE,
        f"{BACKEND}/helpers.py": "def label(value):\n    return str(value)\n",
    })
    error = results["_failed"]["services"]["error"]
    assert f"emitted files outside owned_paths: ['{BACKEND}/helpers.py']" in error
    assert f"did not emit required owned_paths: ['{BACKEND}/base_handler.py']" in error


@pytest.mark.asyncio
async def test_a_policy_copy_travels_with_a_later_python_rejection(monkeypatch):
    results = await _run_services_attempt(monkeypatch, {
        f"{BACKEND}/base_handler.py": _BASE,
        f"{BACKEND}/handler.py": "from .base_handler import TaskManagementBaseModule\n\nclass TaskManagementModule(:\n",
        f"{BACKEND}/service.py": _SERVICE,
        f"{BACKEND}/policy.py": _POLICY_COPY,
    })
    error = results["_failed"]["services"]["error"]
    assert error.startswith(
        f"{BACKEND}/policy.py: policy.py is rendered from data_contract; omit model-authored policy source\n"
    )
    assert f"{BACKEND}/handler.py" in error.split("\n", 1)[1]


# --- ServiceAgent prompt shows the split, never the flat shape -----------------------------------

def _service_agent_prompt() -> str:
    agents = yaml.safe_load((ROOT / "factory_app/workflows/AppGenerator/agents.yaml").read_text(encoding="utf-8"))
    agent = next(item for item in agents["agents"] if item["name"] == "ServiceAgent")
    return _compose_prompt_sections(agent["prompt_sections"])


def test_service_agent_worked_example_is_the_handler_split():
    prompt = _service_agent_prompt()
    example = json.loads(prompt.split("```json", 1)[1].split("```", 1)[0])
    python_files = {entry["path"]: entry for entry in example["python_files"]}
    base = python_files["modules/task_manager/backend/base_handler.py"]
    handler = python_files["modules/task_manager/backend/handler.py"]
    assert base["kind"] == handler["kind"] == "handler"
    assert "class TaskManagerBaseModule:" in base["content"]
    assert "from .base_handler import TaskManagerBaseModule" in handler["content"]
    assert "class TaskManagerModule(TaskManagerBaseModule):" in handler["content"]
    assert "async def" not in handler["content"]
    assert "code_files" not in example
    # No example or rule presents a flat module.handler class.
    assert "class TaskManagerModule:" not in prompt
    assert "`backend/handler.py` â€” action adapter only" not in prompt


def test_service_agent_split_is_conditional_on_owning_base_handler():
    """ExistingAppDiscovery hands off business_services tasks that own handler.py without base_handler.py."""
    prompt = " ".join(_service_agent_prompt().split())
    assert (
        "When it is not owned, `backend/handler.py` defines that class with the dispatch directly; "
        "do not create base_handler.py."
    ) in prompt
    assert "This example is for a task whose `current_build_task.owned_paths` include `backend/base_handler.py`." in prompt
    assert "When base_handler.py is not owned, omit its entries" in prompt
    assert "a workspace subclass of that base when base_handler.py is owned, otherwise the dispatch class itself" in prompt
