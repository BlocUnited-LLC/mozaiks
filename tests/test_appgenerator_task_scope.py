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
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from mozaiksai.core.workflow.outputs import structured
from mozaiksai.core.workflow.outputs.structured import (
    get_provider_response_model,
    get_structured_outputs_for_workflow,
)

ROOT = Path(__file__).resolve().parents[1] / "factory_app/workflows"
CONFIG = "ConfigMiddlewareAgent"
CONTROLLER = "ControllerAgent"
PAGE = "AppSchemaAgent"
ADMIN = ["services/admin_config.py", "services/routes/admin.py"]
FOUNDATION = ["services/config.py"]
ROUTE = ["modules/books/backend/api.py"]
CLIENT = ["services/integrations/books_client.py"]


@pytest.fixture(scope="module")
def sections():
    roster = yaml.safe_load((ROOT / "AppGenerator/agents.yaml").read_text(encoding="utf-8"))
    return {row["name"]: row["prompt_sections"] for row in roster["agents"] if row["name"] in (CONFIG, CONTROLLER, PAGE)}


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


def _page_assignment(*, custom=False, extra=()):
    paths = ["ui/route_manifest.json", "ui/index.js", "ui/pages/custom/deal_room.jsx"] if custom else ["ui/pages/customers.yaml"]
    task = _task(PAGE, "page_bundle", [*paths, *extra])
    page = (
        {"name": "Deal room", "route": "/deal-room", "ui_surface": "custom_react_page"} if custom
        else {"name": "Customers", "route": "/customers", "ui_surface": "declarative_page"}
    )
    return task, {
        "app_plan_ready": True,
        "task_run_mode": True, "build_mode": "initial", "current_build_task_id": task["task_id"],
        "current_build_task_type": task["task_type"], "current_task": deepcopy(task), "current_build_task": deepcopy(task),
        "app_build_plan": {"build_tasks": [deepcopy(task["current_build_task"])], "pages": [page]},
    }


def _custom_output(canonical):
    from tests.test_appgenerator_save_app_schema import _custom_route_bundle

    bundle = _custom_route_bundle()
    bundle["page_files"][0]["path"] = "ui/pages/custom/deal_room.jsx"
    return canonical.model_validate({
        "agent_message": "Generated the deal room.", "pages": [], "custom_route_bundle": bundle,
    }).model_dump(mode="json")


def test_reviewed_custom_plan_dispatch_uses_compact_schema(registry, sections, monkeypatch, tmp_path):
    from tests.test_app_plan_review import _context, _plan, detach, review_app_build_plan
    from tests.test_factory_pack_selection import _enable_managed

    _enable_managed(tmp_path, monkeypatch)
    plan = _plan()
    plan["pages"][0]["ui_surface"] = "custom_react_page"
    context = _context("custom_react_page")
    assert review_app_build_plan(AppBuildPlan=plan, context_variables=context)["outcome"] == "ready"
    base = detach(context.snapshot())
    items = base["app_task_batch_items"]
    task, = [row for row in items if row["task_type"] == "page_bundle"]
    assert {"app.json", "ui/pages/custom/reports.jsx"} <= set(task["owned_paths"])
    batch = task_batches.load_task_batches_config("AppGenerator", workflows_root=ROOT).batches[0]
    ctx = task_batches._build_task_context(
        task=task, batch=batch, all_task_items=items, base_context=base,
        completed_task_outputs={}, current_batch_outputs={}, chat_id=None, app_id=None, user_id=None,
    )
    scope = app_worker_scope(_agent(sections[PAGE]), PAGE, registry[PAGE], task, ctx)
    assert scope is not None and scope.omitted_list == "pages"
    assert scope.response_model.model_fields["journeys"].annotation is type(None)
    assert scope.response_model.model_fields["manifest"].annotation == registry[PAGE].model_fields["manifest"].annotation


def _registered_pages(*, custom=True, extra=(), foreign=()):
    task, ctx = _page_assignment(custom=custom, extra=extra)
    plan = ctx["app_build_plan"]
    if foreign:
        plan["pages"].append({"name": "Directory", "route": "/directory", "ui_surface": "declarative_page"})
        plan["build_tasks"].append({
            **task["current_build_task"], "task_id": "directory", "owned_paths": ["ui/pages/directory.yaml", *foreign],
        })
    ctx["app_task_batch_items"] = [batch_item_for_plan_task(deepcopy(row)) for row in plan["build_tasks"]]
    return task, ctx


@pytest.mark.parametrize("custom", [False, True])
async def test_page_assignment_references_only_the_exact_reviewed_row(registry, sections, custom):
    from factory_app.workflows.AppGenerator.tools.hook_primitive_catalog import (
        inject_primitive_catalog,
    )
    from mozaiksai.core.workflow.ui_primitives import get_component_ui_primitive_names

    task, ctx = _registered_pages(custom=custom, foreign=["config/shell.json"])
    plan = ctx["app_build_plan"]
    owner, sibling = plan["build_tasks"]
    owner.update(initial_message="Compose an asymmetric gallery.", acceptance_criteria=["Keep the search interaction."])
    sibling["initial_message"] = "Retain the directory filters."
    task = batch_item_for_plan_task(deepcopy(owner))
    ctx.update(
        current_task=task, current_build_task=deepcopy(task), current_task_id=task["task_id"],
        current_task_batch_id="app_build_tasks", dependency_task_outputs={},
        app_task_batch_items=[batch_item_for_plan_task(deepcopy(row)) for row in plan["build_tasks"]],
    )
    before = deepcopy(ctx)
    scope = app_worker_scope(_agent(sections[PAGE]), PAGE, registry[PAGE], task, ctx)
    envelope = TaskBatchEnvelope.from_context(ctx, include_lifecycle=False, prompt_field="initial_message")
    seen = []
    middleware = MozaiksPromptMiddleware(
        None, None, agent_name=PAGE, base_system_message="", context_bridge={},
        middleware_functions=[lambda worker, _: seen.append(worker.context_variables), inject_primitive_catalog],
        context_variables=["app_build_plan", "current_build_task", "dependency_task_outputs"],
    )

    async def render(variables, *, correction=False):
        deps = {TaskWorkerScope: scope}
        if not correction:
            deps[TaskBatchEnvelope] = envelope
        call = SimpleNamespace(variables=variables, dependencies=deps, prompt=[])
        await middleware.on_llm_call(AsyncMock(), [], call)
        return call.prompt[0]

    message = await render(ctx)
    assert "See current_task and [initial_message]" in message
    catalog = "Per-primitive config contract"
    assert (catalog in message) is not custom
    if custom:
        assert ", ".join(get_component_ui_primitive_names()) in message
        assert "primitives_hint" not in message
        assert "[APPROVED PAGE ACTION INVENTORY]" in message and "[AVAILABLE PAGE WORKFLOWS]" in message
        assert "React state updater" in message and "expected_updated_at" in message
        assert "DataTable columns do not execute" in message and "semantic theme tokens" in message
    assert sibling["initial_message"] in message
    combined = message + envelope.prompt(task["initial_message"], echo_identity=False)
    assert combined.count(owner["initial_message"]) == combined.count(owner["acceptance_criteria"][0]) == 1
    assert ctx == before and seen[0]["app_build_plan"] == plan and seen[0]["current_build_task"] == task
    correction = await render(ctx, correction=True)
    assert owner["initial_message"] in correction and catalog in correction
    for change in ("plan", "task", "duplicate", "dependency"):
        drift = deepcopy(ctx)
        if change == "plan":
            drift["app_build_plan"]["build_tasks"][0]["extra"] = True
        elif change == "task":
            drift["current_build_task"]["initial_message"] = "Another brief."
        elif change == "duplicate":
            drift["app_build_plan"]["build_tasks"].append(owner)
        else:
            drift["dependency_task_outputs"]["additional"] = {"value": 1}
        fallback = await render(drift)
        assert owner["initial_message"] in fallback and catalog in fallback
    if custom:
        overlay = [*sections[PAGE], {"id": "custom", "content": "Keep the display typeface."}]
        scope = app_worker_scope(_agent(overlay), PAGE, registry[PAGE], task, ctx)
        extended = await render(ctx)
        assert catalog in extended and "Keep the display typeface." in extended


@pytest.mark.parametrize("custom", [True, False])
def test_page_schema_follows_optional_permissions_without_changing_file_ownership(registry, sections, custom):
    from factory_app.workflows.AppGenerator.tools.hook_file_contract_context import (
        _build_file_contracts_body,
    )

    task, ctx = _registered_pages(custom=custom, extra=["brand/theme_config.json"], foreign=["config/shell.json"])
    before = deepcopy(ctx)
    agent = _agent(sections[PAGE])
    canonical = registry[PAGE]
    scope = app_worker_scope(agent, PAGE, canonical, task, ctx)
    agent.name, agent.context_variables, agent.worker_scope = PAGE, ctx, scope
    contract = {"task_contracts": {"page_bundle": {"optional_outputs": [
        "brand/theme_config.json", "config/asset_manifest.json", "config/shell.json", "config/journeys.json",
        "provenance.yaml", "app.json",
    ]}}}
    original = deepcopy(contract)
    instructions = _build_file_contracts_body(agent, contract)
    assert ctx == before and contract == original
    assert "brand/theme_config.json" in instructions and "config/asset_manifest.json" in instructions
    assert "config/shell.json" not in instructions and "config/journeys.json" not in instructions
    model = scope.response_model
    native = get_provider_response_model(model)
    prompted = response_schema_to_ag2(model, {"structured_output_mode": "prompted"})
    for schema in (TypeAdapter(native).json_schema(), json.loads(prompted.system_prompt.split("```json\n")[1].split("\n```")[0])):
        assert ("pages" in schema["properties"]) != custom
        assert {"AppJourneySpec", "AppManifest", "AppShellConfigPatch"}.isdisjoint(schema["$defs"])
        assert {"AppThemeConfigPatch", "AppAssetManifest"} <= schema["$defs"].keys()
        for name in ("journeys", "manifest", "shell_config"):
            assert schema["properties"][name]["type"] == "null" and name in schema["required"]
    payload = _custom_output(canonical) if custom else canonical.model_validate({
        "agent_message": "Drafted.", "pages": [],
    }).model_dump(mode="json")
    if custom:
        payload.pop("pages")
    payload.update(theme_config_patch={"identity": {"tagline": "Portraits at dusk"}},
                   asset_manifest={"version": "1", "assets": []})
    accepted = model.model_validate(payload).model_dump(mode="json")
    assert accepted["theme_config_patch"]["identity"]["tagline"] == "Portraits at dusk"
    assert accepted["asset_manifest"]["assets"] == []
    for cls in (native, model):
        with pytest.raises(ValidationError, match="shell_config"):
            cls.model_validate({**accepted, "shell_config": {}})
    assert canonical.model_fields["shell_config"].annotation is not type(None)


def test_registered_declarative_bundle_preserves_owned_manifest_journeys_and_free_companions(registry, sections):
    task, ctx = _registered_pages(custom=False, extra=["app.json", "config/journeys.json", "ui/pages/gallery.yaml"])
    ctx["app_build_plan"]["pages"].append({"name": "Gallery", "route": "/gallery", "ui_surface": "declarative_page"})
    canonical = registry[PAGE]
    scope = app_worker_scope(_agent(sections[PAGE]), PAGE, canonical, task, ctx)
    assert scope.response_model.model_fields["custom_route_bundle"].annotation is type(None)
    for key in ("manifest", "journeys", "pages", "theme_config_patch", "shell_config", "asset_manifest"):
        assert scope.response_model.model_fields[key].annotation == canonical.model_fields[key].annotation
    assert "My App helps operators" in scope.system_message
    ctx["app_build_plan"]["pages"][1]["ui_surface"] = "custom_react_page"
    assert app_worker_scope(_agent(sections[PAGE]), PAGE, canonical, task, ctx) is None


def test_unverified_dispatch_never_restricts_optional_companions(registry, sections):
    task, ctx = _registered_pages(foreign=["config/shell.json"])
    canonical = registry[PAGE]
    for change in (
        {"app_task_batch_items": []},
        {"app_task_batch_items": [task]},
        {"app_task_batch_items": [task, {**ctx["app_task_batch_items"][1], "depends_on": [None, "bad"]}]},
        {"app_task_batch_results": {"_meta": {"task_inventory_digest": "stale"}}},
        {"app_task_batch_items": [{**task, "initial_message": "different"}, ctx["app_task_batch_items"][1]]},
    ):
        scope = app_worker_scope(_agent(sections[PAGE]), PAGE, canonical, task, {**ctx, **change})
        for key in ("manifest", "journeys", "theme_config_patch", "shell_config", "asset_manifest"):
            assert scope.response_model.model_fields[key].annotation == canonical.model_fields[key].annotation


@pytest.mark.parametrize("custom", [True, False])
def test_verified_page_instructions_preserve_shared_rules_and_workspace_design(registry, sections, custom):
    extra = ["app.json", "config/journeys.json", "brand/theme_config.json"]
    task, ctx = _registered_pages(custom=custom, extra=extra)
    roster = [*sections[PAGE], {"id": "app_schema__react_studio", "content": "Keep the hand-painted map."}]
    before = deepcopy(roster)
    scope = app_worker_scope(_agent(roster), PAGE, registry[PAGE], task, ctx)
    message = scope.system_message
    assert roster == before
    assert "unless you own app.json and config/journeys.json respectively" in message
    assert "When assigned only a declarative page" not in message
    assert "meta.ai_context" not in message
    for rule in (
        "Keep the hand-painted map.", "captured_theme_config", "design_surface_map", "record version",
        "APPROVED PAGE ACTION INVENTORY", "entitlement_gate", "RecordWorkflowAction", "meta.routeAuth",
        "custom route IDs", "journey_id", "subscription_contract", "admin/admin_registry.yaml",
    ):
        assert rule in message
    for rule in ("[CUSTOM REACT IMPLEMENTATION]", "RECORD_CONFLICT", "isInsufficientTokensError",
                 "meta.nav_group", "meta.requiresRole", "meta.ask_context", "ask_context_safe: true",
                 "expected_updated_at", "moduleAction('module_id/action_id', input)", "PERMISSION_DENIED"):
        assert (rule in message) == custom
    for rule in ("[DECLARATIVE PAGE CONFIGURATION]", "pagination_mode: server", "config.empty.retry_label",
                 "Set `roles` to null", "Set `navigation`", "Set `shell_mode`",
                 "initial_values_key: selected_row", "State coverage rules", "action is one of five shapes"):
        assert (rule in message) != custom


@pytest.mark.parametrize("custom", [True, False])
def test_incomplete_prompt_sections_and_unverified_dispatch_keep_all_guidance(registry, sections, custom):
    task, ctx = _registered_pages(custom=custom)
    roster = sections[PAGE]
    kept = "app_schema__react" if custom else "app_schema__declarative"
    other = "[DECLARATIVE PAGE CONFIGURATION]" if custom else "[CUSTOM REACT IMPLEMENTATION]"
    for supplied, context in (
        (roster, {**ctx, "app_task_batch_items": []}),
        ([s for s in roster if s["id"] != kept], ctx),
        ([*roster, {"id": kept, "content": "Extra design instructions."}], ctx),
    ):
        scope = app_worker_scope(_agent(supplied), PAGE, registry[PAGE], task, context)
        assert other in scope.system_message
    for overrides in ({"bundle_repair_target": PAGE}, {"task_run_mode": False}):
        assert app_worker_scope(_agent(roster), PAGE, registry[PAGE], task, {**ctx, **overrides}) is None


def test_custom_scope_removes_only_declarative_output_and_preserves_design(registry, sections):
    from factory_app.workflows.AppGenerator.tools.hook_file_contract_context import (
        _build_file_contracts_body,
    )

    task, ctx = _page_assignment(custom=True, extra=(
        "app.json", "brand/theme_config.json", "config/journeys.json", "config/shell.json", "config/asset_manifest.json",
    ))
    canonical = registry[PAGE]
    agent = _agent([*sections[PAGE], {"id": "studio_style", "content": "Keep the asymmetric timeline."}])
    original = deepcopy(agent._mozaiks_prompt_sections)
    scope = app_worker_scope(agent, PAGE, canonical, task, ctx)
    assert scope is not None and scope.omitted_list == "pages"
    assert "Keep the asymmetric timeline." in scope.system_message
    assert "Omit the top-level pages" in scope.system_message and "moduleAction" in scope.system_message
    assert "Generated the app manifest and Activity page" not in scope.system_message
    assert agent._mozaiks_prompt_sections == original
    contract = yaml.safe_load((ROOT.parent / "build_context/AppGenerator/file_contracts.yaml").read_text(encoding="utf-8"))
    agent.name, agent.context_variables, agent.worker_scope = PAGE, ctx, scope
    instructions = _build_file_contracts_body(agent, contract)
    assert "ui/pages/custom/deal_room.jsx" in instructions and "ui/pages/*.yaml" not in instructions
    agent.worker_scope = None
    assert "ui/pages/*.yaml" in _build_file_contracts_body(agent, contract)

    model = scope.response_model
    assert app_worker_scope(agent, PAGE, canonical, task, ctx).response_model is model
    native = get_provider_response_model(model)
    prompted = response_schema_to_ag2(model, {"structured_output_mode": "prompted"})
    for schema in (TypeAdapter(native).json_schema(), json.loads(prompted.system_prompt.split("```json\n")[1].split("\n```")[0])):
        assert set(schema["properties"]) == set(canonical.model_fields) - {"pages"}
        assert schema["additionalProperties"] is False
        assert "AppPageSchema" not in schema["$defs"]
        assert "pages" in schema["$defs"]["AppManifest"]["properties"]
    for key, field in model.model_fields.items():
        assert field.annotation == canonical.model_fields[key].annotation
    compact = _custom_output(canonical)
    compact.pop("pages")
    with pytest.raises(ValidationError, match="pages"):
        canonical.model_validate(compact)
    for cls in (native, model):
        cls.model_validate(compact)
        for conflict in ([], None, [{"route": "/extra"}]):
            with pytest.raises(ValidationError, match="pages"):
                cls.model_validate({**compact, "pages": conflict})


def test_custom_projection_requires_exact_plan_ownership(registry, sections, monkeypatch):
    from factory_app.workflows.AppGenerator.tools import task_worker_scope

    task, ctx = _page_assignment(custom=True)
    agent = _agent(sections[PAGE])
    plan = ctx["app_build_plan"]
    page, = plan["pages"]
    for override in (
        {"app_plan_ready": False}, {"app_plan_ready": None},
        {"build_mode": "revision"}, {"bundle_repair_target": PAGE}, {"revision_scope": "feature"},
        {"current_build_task": {**task, "owned_paths": []}},
        {"app_build_plan": {**plan, "pages": [page, {**page, "route": "/second"}]}},
        {"app_build_plan": {**plan, "pages": [page, {**page, "route": "/other/deal-room"}]}},
        {"app_build_plan": {**plan, "pages": [{**page, "ui_surface": "declarative_page"}]}},
        {"app_build_plan": {**plan, "build_tasks": [task, {"task_id": "other", "owned_paths": ["ui/index.js"]}]}},
    ):
        assert app_worker_scope(agent, PAGE, registry[PAGE], task, {**ctx, **override}) is None
    for extra in ("ui/pages/customers.yaml", "ui/index.js", "ui/pages/custom/extra.jsx", "unknown"):
        other, context = _page_assignment(custom=True, extra=[extra])
        assert app_worker_scope(agent, PAGE, registry[PAGE], other, context) is None
    other, context = _page_assignment(custom=True, extra=["ui/pages/custom/extra.jsx"])
    context["app_build_plan"]["pages"].append({**page, "name": "Extra", "route": "/extra"})
    assert app_worker_scope(agent, PAGE, registry[PAGE], other, context).omitted_list == "pages"
    supplied = _agent([{"id": "app_schema__example", "content": json.dumps({
        **_custom_output(registry[PAGE]), "pages": [{"route": "/other"}],
    })}])
    assert app_worker_scope(supplied, PAGE, registry[PAGE], task, ctx) is None
    for missing in task["owned_paths"]:
        other, context = _page_assignment(custom=True)
        for row in (other, other["current_build_task"], context["app_build_plan"]["build_tasks"][0]):
            row["owned_paths"] = [path for path in row["owned_paths"] if path != missing]
        context.update(current_task=other, current_build_task=other)
        assert app_worker_scope(agent, PAGE, registry[PAGE], other, context) is None
    monkeypatch.setattr(task_worker_scope, "pack_owned_output_paths", lambda _: {"ui/pages/custom/deal_room.jsx"})
    assert app_worker_scope(agent, PAGE, registry[PAGE], task, ctx) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("owns_manifest", [False, True])
async def test_custom_projection_corrects_and_reopens_canonical_evidence_without_rewriting_jsx(registry, sections, owns_manifest):
    from tests.test_appschema_scoped_manifest import _manifest

    task, ctx = _page_assignment(custom=True, extra=["app.json"] if owns_manifest else [])
    original = _custom_output(registry[PAGE])
    items = [task]
    if owns_manifest:
        original["manifest"] = {**_manifest(), "custom_routes": ["deal-room"]}
        sibling = batch_item_for_plan_task({
            **task["current_build_task"], "task_id": "directory", "owned_paths": ["ui/pages/customers.yaml"],
        })
        items.append(sibling)
        ctx["app_build_plan"]["pages"].append({"name": "customers", "route": "/customers", "ui_surface": "declarative_page"})
        ctx["app_build_plan"]["build_tasks"].append(sibling["current_build_task"])
    compact = {key: value for key, value in original.items() if key != "pages"}
    agent = _agent(sections[PAGE])
    agent.ask = AsyncMock(return_value=SimpleNamespace(body=json.dumps(original)))
    twin = agent._mozaiks_correction_agent = SimpleNamespace(ask=AsyncMock(return_value=SimpleNamespace(body=json.dumps(compact))))
    batch = task_batches.load_task_batches_config("AppGenerator", workflows_root=ROOT).batches[0]
    args = dict(
        workflow_name="AppGenerator", batch=batch, task=task, all_task_items=items,
        base_context={"app_build_plan": ctx["app_build_plan"], "app_task_batch_items": items,
                      "build_mode": "initial", "app_plan_ready": True,
                      "build_timestamp": "2026-12-20T00:00:00Z"},
        completed_task_outputs={}, current_batch_outputs={}, agents={PAGE: agent}, chat_id="scope", app_id="scope",
        user_id="owner", semaphore=asyncio.Semaphore(1), fresh_agents_per_task=False,
        agents_factory=None, context_authority_policy=None,
    )
    admitted = await task_batches._run_one_task(**args)
    assert agent.ask.await_count == twin.ask.await_count == 1
    assert agent.ask.await_args.args[0].count(task["initial_message"]) == 1
    assert agent.ask.await_args.args[0].startswith("[initial_message]")
    assert TaskBatchEnvelope not in twin.ask.await_args.kwargs["dependencies"]
    assert agent.ask.await_args.kwargs["response_schema"] is twin.ask.await_args.kwargs["response_schema"]
    assert agent.ask.await_args.kwargs["response_schema"].model_fields["journeys"].annotation is type(None)
    assert admitted["_ag2_task_lifecycle"]["events"][-1]["result"] == original
    expected = extract_code_file_map_from_payload(original, build_timestamp=args["base_context"]["build_timestamp"])
    assert {f["filename"]: f["content"] for f in admitted["code_files"]} == expected
    if owns_manifest:
        assert admitted["manifest"]["pages"] == ["customers"]
        assert "app.json" in expected and "ui/pages/customers.yaml" not in expected
    assert expected["ui/pages/custom/deal_room.jsx"] == compact["custom_route_bundle"]["page_files"][0]["content"]

    second = deepcopy(compact)
    second["custom_route_bundle"]["page_files"][0]["content"] = expected["ui/pages/custom/deal_room.jsx"].replace(
        "<h1", "<aside>Investment history</aside><h1",
    )
    agent.ask.return_value = SimpleNamespace(body=second)
    rejected = {"attempts": 1, "error": "Check the assigned paths.", "rejected_output": deepcopy(original)}
    recovered = await task_batches._run_one_task(**args, prior_failure=rejected, recovery_episode=True)
    retry_scope = agent.ask.await_args.kwargs["dependencies"][TaskWorkerScope]
    assert retry_scope.assignment_view is None and retry_scope.omitted_list == "pages"
    assert json.loads(agent.ask.await_args.kwargs["dependencies"][TaskBatchEnvelope].payload)["current_task"][
        "initial_message"
    ] == task["initial_message"]
    shown = agent.ask.await_args.args[0].split("[REJECTED TASK OUTPUT]")[-1].splitlines()[-1]
    assert json.loads(shown) == compact
    assert rejected["rejected_output"] == original and "pages" not in second
    files = {f["filename"]: f["content"] for f in recovered["code_files"]}
    assert files.keys() == expected.keys()
    assert {key for key in files if files[key] != expected[key]} == {"ui/pages/custom/deal_room.jsx"}
    assert files["ui/pages/custom/deal_room.jsx"] == second["custom_route_bundle"]["page_files"][0]["content"]


def test_page_projection_keeps_primitives_and_app_owned_branding(registry, sections):
    task, ctx = _page_assignment()
    canonical = registry[PAGE]
    original = deepcopy(sections[PAGE])
    agent = _agent([*sections[PAGE], {"id": "house_style", "content": "Keep the portrait studio lettering."}])
    scope = app_worker_scope(agent, PAGE, canonical, task, ctx)
    assert scope is not None
    assert "Keep the portrait studio lettering." in scope.system_message
    assert sections[PAGE] == original
    assert "My App helps operators" not in scope.system_message
    example, = [json.loads(line) for line in scope.system_message.splitlines() if line.startswith('{"agent_message":')]
    model = scope.response_model
    assert app_worker_scope(agent, PAGE, canonical, task, ctx).response_model is model
    assert model.model_validate(example).model_dump() == canonical.model_validate(example).model_dump()
    native = get_provider_response_model(model)
    full = json.loads(next(s["content"] for s in original if s["id"] == "app_schema__example"))
    get_provider_response_model(canonical).model_validate(full)
    native.model_validate(example)
    assert full["pages"] == example["pages"]
    prompted = response_schema_to_ag2(model, {"structured_output_mode": "prompted"})
    prompted_schema = json.loads(prompted.system_prompt.split("```json\n")[1].split("\n```")[0])
    inactive = {"manifest", "journeys", "custom_route_bundle"}
    for schema in (TypeAdapter(native).json_schema(), prompted_schema):
        assert set(schema["properties"]) == set(canonical.model_fields)
        assert schema["additionalProperties"] is False
        for key in inactive:
            assert schema["properties"][key]["type"] == "null" and key in schema["required"]
            assert example[key] is None
        assert {"AppManifest", "AppJourneySpec", "AppCustomRouteBundle"}.isdisjoint(schema.get("$defs", {}))
    for name in canonical.model_fields.keys() - inactive:
        assert model.model_fields[name].annotation == canonical.model_fields[name].annotation
    for key in inactive:
        for bad in ({**example, key: [] if key == "journeys" else {}}, {k: v for k, v in example.items() if k != key}):
            with pytest.raises(ValidationError, match=key):
                model.model_validate(bad)
    assert "anyOf" in TypeAdapter(get_provider_response_model(canonical)).json_schema()["properties"]["manifest"]


def test_page_scope_needs_one_unambiguous_initial_declarative_assignment(registry, sections):
    task, ctx = _page_assignment()
    agent = _agent(sections[PAGE])
    plan = ctx["app_build_plan"]
    for override in (
        {"bundle_repair_target": PAGE}, {"build_mode": "revision"}, {"task_run_mode": False},
        {"run_build_binding": {"phase": "refinement"}}, {"revision_scope": "feature"},
        {"subscription_revision_baseline": {"plans": ["starter"]}}, {"workflow_sequence": "refinement"},
        {"current_build_task_id": "other"}, {"current_task": {**task, "owned_paths": ["app.json"]}},
        {"app_build_plan": {**plan, "build_tasks": plan["build_tasks"] * 2}},
        {"app_build_plan": {**plan, "pages": [{**plan["pages"][0], "ui_surface": "custom_react_page"}]}},
    ):
        assert app_worker_scope(agent, PAGE, registry[PAGE], task, {**ctx, **override}) is None
    for paths in (["ui/pages/customers.yaml", "app.json"], ["ui/pages/custom/customers.jsx"],
                  ["config/journeys.json"], ["ui/pages/customers.yaml", "ui/pages/other.yaml"]):
        other = _task(PAGE, "page_bundle", paths)
        context = {**ctx, "current_task": other, "current_build_task": other, "app_build_plan": {**plan, "build_tasks": [other]}}
        assert app_worker_scope(agent, PAGE, registry[PAGE], other, context) is None
    assert app_worker_scope(_agent([]), PAGE, registry[PAGE], task, ctx) is None
    for content in ("### Custom format", "[]", "{}"):
        custom = _agent([{"id": "app_schema__example", "content": content}])
        assert app_worker_scope(custom, PAGE, registry[PAGE], task, ctx) is None
    for key in ("current_build_task_id", "current_build_task_type"):
        assert app_worker_scope(agent, PAGE, registry[PAGE], {**task, key: "stale"}, ctx) is None
    assert app_worker_scope(agent, PAGE, registry[CONFIG], task, ctx) is None


@pytest.mark.asyncio
async def test_page_batch_rejects_extra_journey_and_materializes_custom_copy_on_retry(registry, sections):
    from tests.test_appschema_scoped_manifest import _page

    task, ctx = _page_assignment()
    page = _page()
    page["sections"][0]["config"]["title"] = "Your Portraits"
    payload = registry[PAGE].model_validate({"agent_message": "Updated page.", "pages": [page]}).model_dump(mode="json")
    agent = _agent(sections[PAGE])
    agent.ask = AsyncMock(return_value=SimpleNamespace(body=json.dumps({**payload, "journeys": []})))
    twin = agent._mozaiks_correction_agent = SimpleNamespace(ask=AsyncMock(return_value=SimpleNamespace(body=json.dumps(payload))))
    batch = task_batches.load_task_batches_config("AppGenerator", workflows_root=ROOT).batches[0]
    admitted = await task_batches._run_one_task(
        workflow_name="AppGenerator", batch=batch, task=task, all_task_items=[task],
        base_context={"app_build_plan": ctx["app_build_plan"], "build_mode": "initial"},
        completed_task_outputs={}, current_batch_outputs={}, agents={PAGE: agent}, chat_id="scope", app_id="scope",
        user_id="owner", semaphore=asyncio.Semaphore(1), fresh_agents_per_task=False,
        agents_factory=None, context_authority_policy=None,
    )
    assert agent.ask.await_count == twin.ask.await_count == 1
    call, correction = agent.ask.await_args.kwargs, twin.ask.await_args.kwargs
    assert call["dependencies"][TaskWorkerScope] is correction["dependencies"][TaskWorkerScope]
    assert call["response_schema"] is correction["response_schema"]
    assert admitted["_ag2_task_lifecycle"]["events"][-1]["result"] == payload
    files = extract_code_file_map_from_payload(admitted)
    assert set(files) == {"ui/pages/customers.yaml"}
    assert yaml.safe_load(files["ui/pages/customers.yaml"])["sections"][0]["config"]["title"] == "Your Portraits"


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
        page = get_structured_outputs_for_workflow("AppGenerator")[PAGE]
        combined = structured.task_response_model(page, omit_list="pages", required_nulls=("journeys",))
        wire = get_provider_response_model(combined)
        assert "pages" not in wire.model_fields and wire.model_fields["journeys"].annotation is type(None)
        service = get_structured_outputs_for_workflow("AppGenerator")["ServiceAgent"]
        projected = structured.task_response_model(service, compact_files="python_files")
        get_provider_response_model(projected)
        nested = next(m for m in structured._provider_response_model_cache if m.__name__ == "ImplementedPythonStubSource")
        structured.invalidate_workflow_structured_outputs("appgenerator")
        assert projected not in structured._provider_response_model_cache
        assert nested not in structured._provider_response_model_cache
        assert page not in structured._task_response_models
        assert combined not in structured._provider_response_model_cache
        assert canonical not in structured._task_response_models
        assert first.response_model not in structured._provider_response_model_cache
        assert get_provider_response_model(other) is other_wire
    canonical = get_structured_outputs_for_workflow("AppGenerator")[CONFIG]
    app_worker_scope(agent, CONFIG, canonical, task, {"task_run_mode": True})
    assert canonical in structured._task_response_models
    structured.invalidate_all_workflow_structured_outputs()
    assert not structured._task_response_models
    assert not structured._provider_response_model_cache
