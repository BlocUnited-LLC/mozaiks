"""Materialize declared facade pages before the planner freezes approved scope."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from factory_app.workflows._shared import surface_ownership
from factory_app.workflows._shared.pack_selection import pin_pack_choices
from factory_app.workflows.AppGenerator.tools.app_plan_review import (
    review_app_build_plan,
    validate_plan_coverage,
)
from factory_app.workflows.DesignDocs.tools import save_design_doc
from mozaiksai.core.session.build_context import discover_pack_descriptors
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
from mozaiksai.core.workflow.declarative.contracts import ToolOutcomeSpec
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome
from tests.test_app_plan_review import _plan
from tests.test_continuous_deterministic_materialization import _load_models

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def registered_offering_and_review(monkeypatch, tmp_path):
    from tests.test_factory_pack_selection import _enable_managed

    _enable_managed(tmp_path, monkeypatch)
    async def approve(_tool, payload, **kwargs):
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}
    monkeypatch.setattr(save_design_doc, "use_ui_tool", AsyncMock(side_effect=approve))


def _bundle(*, pricing: bool, subscription: bool = False) -> dict:
    pages = [{
        "name": "Reports", "ui_surface": "declarative_page", "route": "/reports", "layout": "full-width",
        "intent": "Review reports", "sections": [{
            "id": "reports", "primitive": "DataTable", "intent": "Read reports",
        }],
    }]
    surfaces = [{
        "surface_id": "reports", "label": "Reports", "surface_kind": "module", "owner": "app",
        "primary_entities": ["Report"], "owned_pages": ["Reports"],
        "notes": None,
    }]
    if pricing:
        pages.append({
            "name": "Subscriptions", "ui_surface": "declarative_page", "route": "/pricing", "layout": "full-width",
            "intent": "Compare plans and manage subscription", "sections": [{
                "id": "plans", "primitive": "SurfaceCard",
                "intent": "Compare available plans and select a subscription",
            }],
        })
        surfaces.append({
            "surface_id": "pricing", "label": "Subscriptions", "surface_kind": "ui_only", "owner": "app",
            "primary_entities": [], "owned_pages": ["Subscriptions"], "notes": None,
        })
    if subscription:
        for name in ("Billing", "Usage"):
            pages.append({
                "name": name, "ui_surface": "declarative_page", "route": f"/{name.lower()}", "layout": "full-width",
                "intent": f"Manage {name.lower()}", "sections": [{
                    "id": name.lower(), "primitive": "SurfaceCard", "intent": f"Show {name.lower()} status",
                }],
            })
        surfaces[-1].update(
            surface_id="billing_portal", surface_kind="module",
            owned_pages=["Subscriptions", "Billing", "Usage"],
        )
    return {
        "agent_message": "Design the approved reports and subscription surfaces.",
        "frontend_markdown": "# Frontend\nApproved reports and subscription experience.",
        "backend_markdown": "# Backend\nReports module and managed subscription integration.",
        "database_markdown": "# Database\nReport persistence.",
        "experience_spec": {
            "navigation_model": "Top-level routes", "brand_direction": "Professional",
            "pages": pages,
        },
        "surface_map": {"surfaces": surfaces},
        "data_contract": {
            "version": "1", "app_id": None, "artifact_version_id": None,
            "surfaces": [{"surface_id": "reports", "surface_kind": "module", "collections": []}],
            "policies": {"default_scope_field": "app_id", "allow_destructive_migrations": False},
        },
    }


def _context(
    *, monetized: bool, brownfield: str | None = None, subscription: bool = False, selected_provider: bool = False,
) -> ContextVariablesBridge:
    context = ContextVariablesBridge({
        "workflow_name": "DesignDocs", "pack_selection": [],
        "run_build_binding": {
            "build_registry_id": "pricing_registry", "target_app_id": "reports-app",
            "build_id": "pricing_build", "phase": "genesis",
        },
        "chat_id": "pricing_chat", "user_id": "owner", "build_mode": "initial",
        "monetization_enabled": monetized, "brownfield_build_path": brownfield,
        "concept_blueprint": {
            "agentic_capabilities": [],
            "monetization_intent": {
                "monetized": monetized, "subscription_contract_likely": subscription,
                "money_flow_summary": "Recurring subscription" if subscription else "No subscription",
            },
        },
        "design_docs_save_outcome": "blocked", "design_docs_save_attempts": 0,
        "design_docs_save_feedback": "", "app_plan_attempts": 0,
        "app_plan_outcome": "blocked",
    })
    if selected_provider:
        context.set("pack_selection", pin_pack_choices(context, ["mozaikspay"]))
    return context


def _save(context: ContextVariablesBridge, bundle: dict) -> dict:
    tools = yaml.safe_load(
        (ROOT / "factory_app/workflows/DesignDocs/tools.yaml").read_text(encoding="utf-8")
    )["tools"]
    entry = next(tool for tool in tools if tool["function"] == "save_design_docs_bundle")
    wrapped = wrap_tool_outcome(
        save_design_doc.save_design_docs_bundle, ToolOutcomeSpec.model_validate(entry["outcome"]),
    )
    result = asyncio.run(wrapped(context_variables=StructuredOutputOverlay(context, bundle)))
    if result.get("outcome") == "saved":
        # This storage fixture records the same immutable summary downstream launch loads.
        saved = save_design_doc.persist_summary_artifact.await_args.kwargs
        if pin := context.get("concept_artifact_version_id"):
            assert saved["canonical_inputs_version"] == {"concept": pin}
            assert saved["input_artifact_kinds"] == ()
            assert saved["build_binding"].target_app_id == context.get("run_build_binding")["target_app_id"]
        summary = deepcopy(saved["summary_payload"])
        context.set("design_docs_artifact", {
            "app_id": context.get("run_build_binding")["target_app_id"],
            "build_family": "design_docs", "build_key": "design_docs", "source_workflow": "DesignDocs",
            "lifecycle_status": "current", "commit_metadata": {
                "author_user_id": context.get("user_id"), "metadata": {"summary_payload": summary}},
        })
    return result


@pytest.fixture
def persistence(monkeypatch):
    """Only replace storage; validation, context writes, and outcome routing stay real."""
    store = Mock()
    store.mark_design_doc_status = AsyncMock()
    store.upsert_design_doc = AsyncMock()
    store.save_data_contract = AsyncMock()
    store_factory = Mock(return_value=store)
    summary = AsyncMock(return_value=Mock(id="reviewed-design"))
    monkeypatch.setattr(save_design_doc, "AG2PersistenceManager", Mock())
    monkeypatch.setattr(save_design_doc, "BuilderArtifactStore", store_factory)
    monkeypatch.setattr(save_design_doc, "persist_summary_artifact", summary)
    return store, store_factory, summary


@pytest.fixture
def approve_replay_concept(monkeypatch, persistence):
    """Give these stock-build fixtures a new, scripted review. No historical approval is inferred."""
    from factory_app.workflows.ValueEngine.tools import manifest
    from mozaiksai.core import artifacts
    from mozaiksai.core.artifacts import summary_artifacts
    from tests.test_dependency_graph_harness_cycle import MemoryBuildRecords

    records = MemoryBuildRecords()
    store = persistence[0]
    store.save_concept = AsyncMock()
    store.finish_concept_review = AsyncMock(return_value=True)
    monkeypatch.setattr(summary_artifacts, "get_artifact_store", lambda: records)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: records)
    monkeypatch.setattr(manifest, "BuilderArtifactStore", lambda: store)
    monkeypatch.setattr(manifest.AppRegistryService, "apply_approved_concept_identity",
                        AsyncMock(return_value={"success": True}))

    async def approve(_tool, payload, **kwargs):
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    monkeypatch.setattr(manifest, "use_ui_tool", approve)

    def review(inputs):
        value = {key: inputs[key] for key in ("app_id", "user_id", "run_build_binding")}
        value.update(workflow_name="ValueEngine", chat_id="replay-value", structured_output=inputs["concept_blueprint"])
        result = asyncio.run(manifest.save_value_manifest(value))
        assert result["outcome"] == "approved", result
        projected = store.save_concept.await_args.kwargs["concept_record"]
        review = store.finish_concept_review.await_args.kwargs
        assert projected["review_id"] == review["review_id"]
        store.get_concept = AsyncMock(return_value={**projected, **review})
        return value["concept_artifact_version_id"]

    return review


def test_design_prompt_delegates_facades_using_projected_monetization_signals():
    workflow = ROOT / "factory_app/workflows/DesignDocs"
    context = yaml.safe_load((workflow / "context_variables.yaml").read_text(encoding="utf-8"))
    agent = yaml.safe_load((workflow / "agents.yaml").read_text(encoding="utf-8"))["agents"][0]
    variables = context["agents"]["DesignDocsAgent"]["variables"]
    assert {"monetization_enabled", "concept_blueprint"} <= set(variables)
    assert context["definitions"]["monetization_enabled"]["source"]["default"] is False
    sections = {section["id"]: section["content"] for section in agent["prompt_sections"]}
    guidance = " ".join(sections["monetization_surfaces"].split())
    assert "monetization_enabled: true" in guidance
    assert "Otherwise, include Pricing at /pricing in experience_spec.pages" in guidance
    assert "concept_blueprint.monetization_intent" in guidance
    assert "monetization_enabled is false, do not add" in guidance
    assert "one primary surface_map owner" in guidance
    assert "the save boundary materializes" in guidance
    assert "You do not need to reproduce these pack-declared designs" in guidance
    assert "same route is preserved, not duplicated" in guidance


def test_monetized_approved_inventory_persists_pricing_through_real_bridge(persistence):
    store, _, summary = persistence
    context = _context(monetized=True)
    bundle = _bundle(pricing=True)

    assert isinstance(context.get("concept_blueprint"), MappingProxyType)
    overlay = StructuredOutputOverlay(context, bundle)
    assert isinstance(overlay.get("concept_blueprint"), MappingProxyType)
    # Structured output is a detached transient payload; durable bridge reads freeze.
    assert isinstance(overlay.get("structured_output"), dict)

    result = _save(context, bundle)

    assert result["outcome"] == "saved", result
    assert result["page_count"] == 2
    assert isinstance(context.get("experience_spec"), MappingProxyType)
    assert detach(context.get("experience_spec"))["pages"] == bundle["experience_spec"]["pages"]
    assert ("Subscriptions", "/pricing") in {
        (page["name"], page["route"]) for page in context.get("experience_spec")["pages"]
    }
    ui_document = next(
        call.kwargs for call in store.upsert_design_doc.await_args_list
        if call.kwargs["kind"] == "ui_schema"
    )
    assert ui_document["extra_fields"]["experience_spec"] == detach(context.get("experience_spec"))
    assert summary.await_args.kwargs["summary_payload"]["experience_spec"] == detach(context.get("experience_spec"))


def test_missing_pricing_is_refused_before_storage_and_retry_saves_it(persistence):
    _, store_factory, _ = persistence
    context = _context(monetized=True)

    refused = _save(context, _bundle(pricing=False))

    assert refused["outcome"] == "revise", refused
    assert refused.get("outcome_error") is None
    assert "/pricing" in refused["error"]
    assert "/pricing" in context.get("design_docs_save_feedback")
    assert context.get("design_docs_save_attempts") == 1
    assert context.get("design_docs_save_outcome") == "revise"
    assert context.get("experience_spec") is None
    store_factory.assert_not_called()

    accepted = _save(context, _bundle(pricing=True))

    assert accepted["outcome"] == "saved", accepted
    assert context.get("design_docs_save_attempts") == 2
    assert context.get("design_docs_save_outcome") == "saved"
    assert any(page["route"] == "/pricing" for page in context.get("experience_spec")["pages"])


@pytest.mark.parametrize("owners", [0, 2])
def test_pricing_requires_one_surface_owner_by_page_name(persistence, owners):
    _, store_factory, _ = persistence
    context = _context(monetized=True)
    bundle = _bundle(pricing=True)
    bundle["surface_map"]["surfaces"][1]["owned_pages"] = []
    for index in range(owners):
        bundle["surface_map"]["surfaces"][index]["owned_pages"].append("Subscriptions")

    result = _save(context, bundle)

    assert result["outcome"] == "revise", result
    assert "Subscriptions" in result["error"]
    assert "owner" in result["error"].lower()
    store_factory.assert_not_called()


@pytest.mark.parametrize("subscription", [False, True])
def test_free_app_saves_unchanged_inventory_without_pricing(persistence, subscription):
    context = _context(monetized=False, subscription=subscription)
    bundle = _bundle(pricing=False)
    expected = deepcopy(bundle["experience_spec"])

    result = _save(context, bundle)

    assert result["outcome"] == "saved", result
    assert detach(context.get("experience_spec")) == expected
    assert {page["route"] for page in context.get("experience_spec")["pages"]}.isdisjoint(
        {"/pricing", "/billing", "/usage"},
    )
    assert detach(context.get("design_surface_map")) == bundle["surface_map"]


def test_free_app_cannot_acquire_a_pricing_page(persistence):
    _, store_factory, _ = persistence
    context = _context(monetized=False)

    result = _save(context, _bundle(pricing=True))

    assert result["outcome"] == "revise", result
    assert "/pricing" in result["error"]
    assert context.get("experience_spec") is None
    store_factory.assert_not_called()


def test_disabled_monetization_ignores_stale_subscription_intent(persistence, monkeypatch):
    context = _context(monetized=True, subscription=True)
    context.set("monetization_enabled", False)
    bundle = _bundle(pricing=False)
    pack_path = Mock(wraps=surface_ownership.workflow_context_path)
    monkeypatch.setattr(surface_ownership, "workflow_context_path", pack_path)

    result = _save(context, bundle)

    assert result["outcome"] == "saved", result
    assert detach(context.get("experience_spec")) == bundle["experience_spec"]
    assert detach(context.get("design_surface_map")) == bundle["surface_map"]
    assert all(call.args[0] != "mozaikspay" for call in pack_path.call_args_list)


@pytest.mark.parametrize("monetized,pricing", [(True, False), (False, True)])
def test_existing_app_inventory_is_preserved_for_brownfield(persistence, monetized, pricing):
    context = _context(monetized=monetized, brownfield="extend", subscription=True)
    bundle = _bundle(pricing=pricing)

    result = _save(context, bundle)

    assert result["outcome"] == "saved", result
    assert detach(context.get("experience_spec")) == bundle["experience_spec"]


def test_refinement_preserves_existing_inventory_without_synthesizing_pages(persistence):
    context = _context(monetized=True, subscription=True)
    binding = detach(context.get("run_build_binding"))
    binding["phase"] = "refinement"
    context.set("run_build_binding", binding)
    bundle = _bundle(pricing=False)

    result = _save(context, bundle)

    assert result["outcome"] == "saved", result
    assert detach(context.get("experience_spec")) == bundle["experience_spec"]


def test_subscription_design_materializes_omitted_facade_pages(persistence):
    store, _, summary = persistence
    _load_models()
    context = _context(monetized=True, subscription=True, selected_provider=True)
    bundle = _bundle(pricing=False)
    app_page = deepcopy(bundle["experience_spec"]["pages"][0])

    result = _save(context, bundle)

    assert result["outcome"] == "saved", result
    experience = detach(context.get("experience_spec"))
    assert experience["pages"][0] == app_page
    assert {(page["name"], page["route"]) for page in experience["pages"]} == {
        ("Reports", "/reports"), ("Pricing", "/pricing"),
        ("Billing", "/billing"), ("Usage", "/usage"),
    }
    assert result["page_count"] == len(experience["pages"]) == 4
    models, _ = load_workflow_structured_outputs("DesignDocs")
    models["ExperienceSpec"].model_validate(experience)
    surface_map = detach(context.get("design_surface_map"))
    models["DesignSurfaceMap"].model_validate(surface_map)
    facade = next(surface for surface in surface_map["surfaces"] if surface["surface_id"] == "billing_portal")
    assert facade["surface_kind"] == "module"
    assert facade["owner"] == "app"
    assert facade["primary_entities"] == []
    contract = yaml.safe_load(
        (ROOT / "factory_app/build_context/mozaikspay/contract.yaml").read_text(encoding="utf-8"),
    )
    declared_pages = {page["route"]: page for page in contract["facades"][0]["pages"]}
    for page in experience["pages"][1:]:
        assert page["sections"]
        header = next(section for section in page["sections"] if section["primitive"] == "PageHeader")
        assert json.loads(header["config_hint"])["title"] == declared_pages[page["route"]]["name"]
        assert all(action in page["intent"] for action in declared_pages[page["route"]]["primary_actions"])
        owners = [
            surface["surface_id"] for surface in context.get("design_surface_map")["surfaces"]
            if page["name"] in surface["owned_pages"]
        ]
        assert owners == ["billing_portal"]
    ui_document = next(
        call.kwargs for call in store.upsert_design_doc.await_args_list
        if call.kwargs["kind"] == "ui_schema"
    )
    assert ui_document["extra_fields"]["experience_spec"] == experience
    assert yaml.safe_load(ui_document["content"])["pages"] == experience["pages"]
    assert summary.await_args.kwargs["summary_payload"]["experience_spec"] == experience


@pytest.mark.parametrize("route,name", [
    ("/pricing", "Subscriptions"), ("/billing", "Account"), ("/usage", "Consumption"),
])
def test_subscription_design_keeps_existing_page_by_route_without_duplication(persistence, route, name):
    context = _context(monetized=True, subscription=True, selected_provider=True)
    bundle = _bundle(pricing=True)
    bundle["experience_spec"]["pages"][1].update(name=name, route=route)
    bundle["surface_map"]["surfaces"][1]["owned_pages"] = [name]
    designed_page = deepcopy(bundle["experience_spec"]["pages"][1])

    result = _save(context, bundle)

    assert result["outcome"] == "saved", result
    experience = detach(context.get("experience_spec"))
    assert [page for page in experience["pages"] if page["route"] == route] == [designed_page]
    assert len(experience["pages"]) == 4
    owners = [
        surface["surface_id"] for surface in context.get("design_surface_map")["surfaces"]
        if designed_page["name"] in surface["owned_pages"]
    ]
    assert owners == ["billing_portal"]


def test_subscription_design_materialization_is_idempotent_on_resave(persistence):
    context = _context(monetized=True, subscription=True, selected_provider=True)
    bundle = _bundle(pricing=False)
    assert _save(context, bundle)["outcome"] == "saved"
    experience = detach(context.get("experience_spec"))
    surface_map = detach(context.get("design_surface_map"))
    bundle["experience_spec"] = deepcopy(experience)
    bundle["surface_map"] = deepcopy(surface_map)

    next_context = _context(monetized=True, subscription=True, selected_provider=True)
    result = _save(next_context, bundle)

    assert result["outcome"] == "saved", result
    assert detach(next_context.get("experience_spec")) == experience
    assert detach(next_context.get("design_surface_map")) == surface_map


def test_subscription_design_rejects_ambiguous_duplicate_routes(persistence):
    _, store_factory, _ = persistence
    context = _context(monetized=True, subscription=True, selected_provider=True)
    bundle = _bundle(pricing=True)
    duplicate = deepcopy(bundle["experience_spec"]["pages"][1])
    duplicate["name"] = "Other pricing design"
    bundle["experience_spec"]["pages"].append(duplicate)

    result = _save(context, bundle)

    assert result["outcome"] == "revise", result
    assert "/pricing must appear exactly once" in result["error"]
    store_factory.assert_not_called()


def test_subscription_design_rejects_page_name_collision_across_routes(persistence):
    _, store_factory, _ = persistence
    context = _context(monetized=True, subscription=True, selected_provider=True)
    bundle = _bundle(pricing=False)
    bundle["experience_spec"]["pages"][0]["name"] = "Billing"
    bundle["surface_map"]["surfaces"][0]["owned_pages"] = ["Billing"]

    result = _save(context, bundle)

    assert result["outcome"] == "revise", result
    assert "Billing" in result["error"]
    assert "/billing" in result["error"]
    assert "rename" in result["error"]
    assert context.get("experience_spec") is None
    store_factory.assert_not_called()


def _monetized_plan(context: ContextVariablesBridge, *, subscription: bool = False) -> dict:
    plan = _plan()
    plan["revenue_model"] = "subscription"
    plan["monetization_provider"] = "mozaiks_pay"
    plan["pages"].append({
        "name": "Subscriptions", "ui_surface": "declarative_page", "route": "/pricing", "purpose": "Compare subscription plans",
        "primary_entities": [], "primary_actions": [], "ui_layout": "full-width",
        "page_type_hint": "landing", "sections_hint": [],
    })
    if not subscription:
        next(task for task in plan["build_tasks"] if task["task_type"] == "page_bundle")["owned_paths"].append(
            "ui/pages/pricing.yaml"
        )
    if subscription:
        pack_root = ROOT / "factory_app/build_context/mozaikspay"
        config = yaml.safe_load((pack_root / "context.yaml").read_text(encoding="utf-8"))
        descriptor = discover_pack_descriptors(pack_root, config)[0]
        context.set("capability_packs", [descriptor])
        plan["capability_packs"].append({
            "capability_pack_id": "mozaikspay", "surface_id": "mozaikspay_managed",
            "surface_kind": "external_integration", "capability_source": "managed_capability",
            "pack_type": "mozaikspay", "label": "MozaiksPay", "summary": "Managed subscription provider",
            "implementation_mode": "external_integration", "primary_entities": [],
        })
        plan["capability_packs"].append({
            "capability_pack_id": "billing_portal", "surface_id": "billing_portal",
            "surface_kind": "module", "capability_source": "generated_module",
            "pack_type": "custom_domain", "label": "Billing Portal", "summary": "Managed billing facade",
            "implementation_mode": "hybrid", "primary_entities": [],
        })
        # The selected pack ships the facade module and the pricing, billing and usage pages
        # from its templates; pack-owned outputs are never model work, so no task builds them.
        for name in ("Billing", "Usage"):
            plan["pages"].append({
                "name": name, "ui_surface": "declarative_page", "route": f"/{name.lower()}", "purpose": f"Manage {name.lower()}",
                "primary_entities": [], "primary_actions": [], "ui_layout": "full-width",
                "page_type_hint": "analytics_dashboard", "sections_hint": [],
            })
    context.set("subscription_contract", {
        "contract_required": True,
        "subscription_config_file": {"plans": [{"plan_id": "free"}, {"plan_id": "pro"}]},
    })
    return plan


@pytest.mark.parametrize("pricing,subscription", [
    (False, False), (True, False), (True, True),
], ids=["omitted", "partial", "complete"])
def test_saved_pricing_inventory_passes_planner_coverage_and_full_review(persistence, pricing, subscription):
    _load_models()
    context = _context(monetized=True, subscription=True, selected_provider=True)
    models, _ = load_workflow_structured_outputs("DesignDocs")
    bundle = models["DesignDocsBundle"].model_validate(
        _bundle(pricing=pricing, subscription=subscription),
    )
    assert _save(context, bundle.model_dump(mode="json"))["outcome"] == "saved"
    plan = _monetized_plan(context, subscription=True)
    pricing_name = "Subscriptions" if pricing else "Pricing"
    next(page for page in plan["pages"] if page["route"] == "/pricing")["name"] = pricing_name

    validate_plan_coverage(plan, context)
    result = review_app_build_plan(AppBuildPlan=plan, context_variables=context)

    assert result["outcome"] == "ready", result
    cached = detach(context.get("app_build_plan"))
    assert {(page["name"], page["route"]) for page in cached["pages"]} == {
        ("Reports", "/reports"), (pricing_name, "/pricing"),
        ("Billing", "/billing"), ("Usage", "/usage"),
    }
    # Assembly writes config/subscriptions.yaml from the approved contract.
    assert all("config/subscriptions.yaml" not in task["owned_paths"] for task in cached["build_tasks"])
    validate_plan_coverage(cached, context)


@pytest.mark.parametrize("invented", ["billing", "usage"])
def test_subscription_contract_cannot_expand_the_approved_inventory(persistence, invented):
    context = _context(monetized=True)
    assert _save(context, _bundle(pricing=True))["outcome"] == "saved"
    plan = _monetized_plan(context)
    plan["pages"].append({"name": invented.title(), "route": f"/{invented}"})
    next(task for task in plan["build_tasks"] if task["task_type"] == "page_bundle")["owned_paths"].append(
        f"ui/pages/{invented}.yaml"
    )

    with pytest.raises(ValueError, match="has no reviewed page|approved name/route inventory"):
        validate_plan_coverage(plan, context)
