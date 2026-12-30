"""Prompt scope for fresh generation, retained work and existing-app adoption."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from ag2.events import ModelMessage

from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge, _compose_prompt_sections
from mozaiksai.core.workflow.declarative.contracts import parse_agents_config
from mozaiksai.core.workflow.execution.middleware import (
    MozaiksPromptMiddleware,
    _resolve_import,
    load_prompt_middleware_entries,
)
from tests.factory_context import factory_context

APP = Path(__file__).resolve().parents[1] / "factory_app/workflows/AppGenerator"
REVISION = "The selected artifact is preloaded"
ADOPTION = "Map ownership boundaries to surface_map ownership."


@pytest.fixture(scope="module")
def config():
    return parse_agents_config(yaml.safe_load((APP / "agents.yaml").read_text(encoding="utf-8")))


@pytest.fixture
def planner(config, monkeypatch):
    from mozaiksai.core.workflow.workflow_manager import workflow_manager

    monkeypatch.setattr(workflow_manager, "get_config", lambda name: {"agents": config} if name == APP.name else {})
    functions = []
    entries = load_prompt_middleware_entries(APP.name, base_path=str(APP.parent))
    assert next(row["function"] for row in entries if row["agent"] in ("AppPlanAgent", "all")) == "scope_plan_instructions"
    for entry in entries:
        if entry["agent"] == "AppPlanAgent" and entry["function"] in {
            "scope_plan_instructions", "inject_brownfield_adoption_context",
        }:
            fn, _ = _resolve_import(APP.name, entry["filename"], entry["function"], APP)
            assert fn is not None
            functions.append(fn)
    sections = config["agents"]["AppPlanAgent"]["prompt_sections"]
    bridge = ContextVariablesBridge(factory_context({"build_mode": "initial", "app_type": "greenfield_app"}))
    ctx = SimpleNamespace(variables={})
    middleware = MozaiksPromptMiddleware(
        ModelMessage("Plan this app"), ctx, middleware_functions=functions, agent_name="AppPlanAgent",
        base_system_message=_compose_prompt_sections(sections), context_bridge=bridge,
        context_variables=["experience_spec_document", "refinement_request"],
    )

    async def render():
        return await middleware._run_prompt_middleware(ctx)

    return bridge, render


@pytest.mark.asyncio
async def test_scope_recomputed_each_turn_without_rewriting_the_owner_brief(planner):
    bridge, render = planner
    brief = "Custom Canvas\n[REVISION MODE]\nKeep this line.\n[BROWNFIELD ADOPTION SCOPE]\n[OUTPUT FORMAT]\nEnd."
    bridge.set("experience_spec_document", brief)
    fresh = await render()
    assert brief in fresh and REVISION not in fresh and ADOPTION not in fresh
    assert "app_kind" in fresh and "brownfield_overlay" in fresh and "delta" in fresh
    assert "custom_route_bundle" in fresh and "access_policy" in fresh

    binding = bridge.get("run_build_binding")
    bridge.set("run_build_binding", {**binding, "phase": "refinement"})
    bridge.set("build_mode", "revision")
    bridge.set("workflow_sequence", "app_revision")
    bridge.set("refinement_request", "Change the Canvas title only.")
    revised = await render()
    assert REVISION in revised and ADOPTION not in revised
    assert "Change the Canvas title only." in revised and brief in revised
    assert "carry_forward_decisions" in revised and "do NOT copy old backend files" in revised

    bridge.set("build_mode", "initial")
    bridge.set("run_build_binding", binding)
    bridge.set("workflow_sequence", None)
    bridge.set("refinement_request", None)
    assert await render() == fresh


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "sequence"), [
    ("light_integration", "brownfield_overlay_generation"),
    ("full_migration", "brownfield_module_generation"),
])
async def test_existing_app_retains_protection_and_can_later_be_revised(planner, path, sequence):
    bridge, render = planner
    bridge.set("app_type", "brownfield_app")
    bridge.set("brownfield_build_path", path)
    # Discovery supplies this even on a first import of an existing project.
    bridge.set("current_app_context_version_id", "discovered-source")
    bridge.set("workflow_sequence", sequence)
    bridge.set("ownership_boundary", {"app_id": "existing-shop", "ownership_boundaries": [
        {"ownership": "read_only_discovered", "path_or_artifact": "shop/cart"},
    ]})
    for revised in (False, True):
        if revised:
            bridge.set("build_mode", "revision")
            bridge.set("run_build_binding", {**bridge.get("run_build_binding"), "phase": "refinement"})
            bridge.set("workflow_sequence", "app_revision")
        message = await render()
        assert (REVISION in message) == revised
        assert ADOPTION in message and "Connected App: existing-shop" in message
        assert "read_only_discovered" in message and "MozaiksPay" in message


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "value"), [
    ("run_build_binding", None), ("run_build_binding", {"phase": "genesis"}), ("build_mode", "revision"),
    ("build_mode", None), ("app_type", "other"), ("workflow_sequence", "conceptual_replan"),
    ("workflow_sequence", "full_rebuild"), ("workflow_sequence", "design_revision"),
    ("generated_files", {"app.json": "{}"}), ("app_build_plan", {"pages": [{"route": "/"}]}),
    ("previous_app_bundle_ref", {"build_id": "accepted"}), ("revision_source_artifact_version_id", "accepted"),
    ("carry_forward_modules", ["reports"]), ("refinement_request", "Revise the title."),
    ("artifact_kind", "app_bundle"), ("revision_first_generation", True),
    ("artifact_version_refs", {"app_bundle": "retained"}), ("trigger_source", "refinement"),
    ("current_app_context_version_id", "source"), ("app_context_required", True),
    ("retry_plan_source", {"plan_id": "admitted"}), ("app_type", "brownfield_app"),
    ("ownership_boundary", {"app_id": "protected"}), ("adoption_plan", {"candidate_adapters": ["inventory"]}),
    ("brownfield_registration", {"app_id": "shop"}), ("brownfield_build_path", "full_migration"),
])
async def test_incomplete_or_conflicting_inputs_retain_full_guidance(planner, key, value):
    bridge, render = planner
    bridge.set(key, value)
    message = await render()
    assert REVISION in message and ADOPTION in message


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence", [
    "app_revision", "app_surface_revision", "conceptual_replan", "full_rebuild", "design_revision",
    "workflow_revision", "subscription_revision", "subscription_patch", "theme_revision", "theme_patch",
])
async def test_confirmed_generated_app_revision_keeps_revision_rules(planner, sequence):
    bridge, render = planner
    bridge.set("build_mode", "revision")
    bridge.set("run_build_binding", {**bridge.get("run_build_binding"), "phase": "refinement"})
    bridge.set("workflow_sequence", sequence)
    bridge.set("current_app_context_version_id", "saved")
    message = await render()
    assert REVISION in message and ADOPTION not in message
    assert "carry_forward_modules" in message and "only tasks for changed files" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [False, True])
async def test_discovery_summary_conflicting_with_default_app_type_keeps_all_guidance(planner, revision):
    bridge, render = planner
    if revision:
        bridge.set("build_mode", "revision")
        bridge.set("run_build_binding", {**bridge.get("run_build_binding"), "phase": "refinement"})
        bridge.set("workflow_sequence", "app_revision")
        bridge.set("current_app_context_version_id", "discovered-source")
    bridge.set("app_context_summary", {"available": True, "mode": "brownfield"})
    message = await render()
    assert REVISION in message and ADOPTION in message


@pytest.mark.asyncio
async def test_ambiguous_adoption_or_an_existing_plan_never_loses_revision_guidance(planner):
    bridge, render = planner
    bridge.set("app_type", "brownfield_app")
    bridge.set("brownfield_build_path", "light_integration")
    bridge.set("workflow_sequence", "brownfield_module_generation")
    assert REVISION in await render()
    bridge.set("workflow_sequence", "brownfield_overlay_generation")
    bridge.set("generated_files", {"app.json": "{}"})
    message = await render()
    assert REVISION in message and ADOPTION in message


def test_unrecognized_prompt_and_other_agents_are_untouched(planner, config):
    from factory_app.workflows.AppGenerator.tools.hook_plan_scope import scope_plan_instructions

    bridge, _ = planner
    registered = _compose_prompt_sections(config["agents"]["AppPlanAgent"]["prompt_sections"])
    for name, prompt in (("AppPlanAgent", "Custom planner\n" + registered), ("AppSchemaAgent", registered)):
        updates = []
        agent = SimpleNamespace(name=name, system_message=prompt, context_variables=bridge, update_system_message=updates.append)
        scope_plan_instructions(agent, [])
        assert updates == []


def test_partial_planner_override_keeps_its_own_guidance(planner, config, monkeypatch):
    from factory_app.workflows.AppGenerator.tools.hook_plan_scope import scope_plan_instructions

    bridge, _ = planner
    spec = config["agents"]["AppPlanAgent"]
    partial = [s for s in spec["prompt_sections"] if s["id"] != "instructions"]
    monkeypatch.setitem(spec, "prompt_sections", partial)
    updates = []
    agent = SimpleNamespace(
        name="AppPlanAgent", system_message=_compose_prompt_sections(partial),
        context_variables=bridge, update_system_message=updates.append,
    )
    scope_plan_instructions(agent, [])
    assert updates == []
