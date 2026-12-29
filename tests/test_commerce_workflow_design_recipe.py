"""The commerce recipe crosses the existing selected-pack DesignDocs boundary."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from factory_app.workflows._shared.pack_selection import pin_pack_choices
from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
    PackIntegrityError,
    verify_pack_integrity,
)
from factory_app.workflows.DesignDocs.tools import (
    hook_selected_pack_design_context,
    save_design_doc,
)
from mozaiksai.core.session.build_context import load_trusted_build_context
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.authority import build_context_authority_policy
from mozaiksai.core.workflow.context.frozen import detach
from tests import test_designdocs_monetization_inventory as inventory
from tests.test_designdocs_selected_pack_context import HEADER, WORKFLOW, _prompt, _prompt_runner

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "factory_app/build_context/commerce"
persistence = inventory.persistence


@pytest.fixture
def commerce_context(tmp_path, monkeypatch):
    root = tmp_path / "build_context"
    shutil.copytree(PACK, root / "commerce", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(root))
    monkeypatch.setenv("MOZAIKS_FACTORY_APP_PATH", str(ROOT / "factory_app"))
    definitions = yaml.safe_load((WORKFLOW / "context_variables.yaml").read_text())["definitions"]
    policy = build_context_authority_policy(workflow_name="DesignDocs", definitions=definitions)
    trusted = load_trusted_build_context(policy, build_context_root=root)
    context = inventory._context(monetized=False).snapshot()
    context.update(trusted)
    context["workflow_name"] = "DesignDocs"
    context["pack_selection"] = pin_pack_choices(context, ["commerce"])
    return ContextVariablesBridge(context)


def test_pinned_commerce_recipe_reaches_real_design_prompt_without_implementations(commerce_context):
    before = commerce_context.snapshot()
    prompt = _prompt(_prompt_runner(commerce_context))
    identity, = detach(commerce_context.get("pack_selection"))
    verified = verify_pack_integrity(PACK, "commerce")
    assert identity == {key: verified[key] for key in ("pack_id", "version", "digest")}
    assert identity["version"] == "0.1.21"
    assert prompt.count(HEADER) == 1
    contract = yaml.safe_load((PACK / "contract.yaml").read_text())
    for boundary in contract["runtime_boundaries"]:
        assert boundary["rule"] in prompt
    assert "Pack module actions (module commerce)." in prompt
    for action in ("get_product", "update_product", "get_order", "get_order_summary",
                   "update_order_status", "record_checkout_result"):
        assert f"\n  {action}: " in prompt
    assert '"api_surface":"internal"' in prompt
    assert "commerce.catalog.manage" in prompt and "commerce.orders.manage" in prompt
    assert '"collection":"products"' in prompt and '"collection":"orders"' in prompt
    assert "Only when the approved concept" in prompt
    assert "ListingReview and PaidOrderReview have no workflow prerequisites" in prompt
    assert "Fulfillment requires the exact completed PaidOrderReview output" in prompt
    assert "never query latest" in prompt
    assert "transport-free auto-advance" in prompt
    for implementation in ("class CommerceService", "async def create_product", '"indexes":', "source_path"):
        assert implementation not in prompt
    assert str(PACK) not in prompt
    assert commerce_context.snapshot() == before


def test_recipe_section_is_replaced_in_place_and_cleared_after_reselection(commerce_context):
    agent = SimpleNamespace(
        name="DesignDocsAgent", context_variables=commerce_context,
        system_message=f"Design the approved app.\n\n{HEADER}\nSTALE RECIPE\n\n[OTHER CONTRACT]\nKeep this.",
    )
    agent.update_system_message = lambda value: setattr(agent, "system_message", value)
    hook_selected_pack_design_context.inject_selected_pack_design_context(agent, [])
    first = agent.system_message
    hook_selected_pack_design_context.inject_selected_pack_design_context(agent, [])
    assert agent.system_message == first
    assert first.count(HEADER) == 1 and "STALE RECIPE" not in first
    assert first.endswith("[OTHER CONTRACT]\nKeep this.")
    commerce_context.set("pack_selection", [])
    hook_selected_pack_design_context.inject_selected_pack_design_context(agent, [])
    assert "ListingReview" not in agent.system_message
    assert "No current selected-pack contracts" in agent.system_message
    assert agent.system_message.endswith("[OTHER CONTRACT]\nKeep this.")
    assert HEADER not in _prompt(_prompt_runner(commerce_context))


def test_named_read_scopes_in_projection_match_the_commerce_manifest(commerce_context):
    prompt = _prompt(_prompt_runner(commerce_context))
    module = yaml.safe_load((PACK / "templates/modules/commerce/module.yaml").read_text())
    actions = {action["id"]: action for action in module["actions"]}
    for action, expected in {
        "get_product": ["commerce.catalog.read"],
        "update_product": ["commerce.catalog.manage"],
        "get_order": ["commerce.orders.read"],
        "get_order_summary": ["commerce.orders.read"],
        "update_order_status": ["commerce.orders.manage"],
    }.items():
        line = next(line for line in prompt.splitlines() if line.startswith(f"  {action}: "))
        projection = json.loads(line.split(": ", 1)[1])
        assert projection["permissions"] == actions[action]["permissions"] == expected
    assert "draft visibility additionally requires commerce.catalog.manage" in prompt
    assert "commerce.orders.manage for an operator's all-order view" in prompt
    assert "Read permission is never implied by manage" in prompt


@pytest.mark.parametrize("field", ["version", "digest"])
def test_changed_recipe_pin_requires_a_new_review(commerce_context, field):
    selected = detach(commerce_context.get("pack_selection"))
    selected[0][field] = "0.1.17" if field == "version" else "sha256:" + "0" * 64
    commerce_context.set("pack_selection", selected)
    agent = SimpleNamespace(name="DesignDocsAgent", context_variables=commerce_context, system_message="")
    with pytest.raises(PackIntegrityError, match="changed; renew design review"):
        hook_selected_pack_design_context.inject_selected_pack_design_context(agent, [])
    assert "ListingReview" not in _prompt(_prompt_runner(commerce_context))


def _commerce_design(*, workflows: bool):
    bundle = inventory._bundle(pricing=False)
    bundle.update(
        agent_message="Review the Store and its requested workflow boundaries.",
        frontend_markdown="# Store\nCatalog and order pages use the commerce module actions.",
        backend_markdown=(
            "# Commerce workflows\nListingReview and PaidOrderReview are independent. "
            "Fulfillment requires only the exact completed PaidOrderReview output; "
            "the app-owned registry declares typed inputs and pins its admitted snapshot. "
            "The review is commerce.fulfillment_request.v1 with order_id, order_updated_at, source_event_id, "
            "currency and reason strings, total_amount integer, and decision approve|review_required|already_processed. "
            "Backend policy authorizes commerce.get_order and commerce.update_order_status."
        ) if workflows else "# Store\nDeterministic commerce module; no AI workflows requested.",
        database_markdown="# Data\nRetain the selected commerce pack collections and module_action writes.",
        data_contract="selected_pack_data",
    )
    bundle["experience_spec"]["pages"] = [{
        "name": "Store", "ui_surface": "declarative_page", "route": "/store", "layout": "full-width",
        "intent": "Browse the catalog and review orders through existing commerce actions.",
        "sections": [{"id": "products", "primitive": "ResourceTable", "intent": "List commerce products"}],
    }]
    bundle["surface_map"]["surfaces"] = [{
        "surface_id": "commerce", "label": "Store", "surface_kind": "module", "owner": "app",
        "source_capability_packs": ["commerce"], "primary_entities": ["Product", "Cart", "Order", "CheckoutRequest"],
        "owned_pages": ["Store"], "notes": "Keep pack-owned commerce state and action permissions.",
    }]
    if workflows:
        bundle["surface_map"]["surfaces"].extend({
            "surface_id": surface_id, "label": name, "surface_kind": "workflow", "owner": "app",
            "source_capability_packs": ["commerce"], "primary_entities": [], "owned_pages": [],
            "workflow_triggers": triggers, "notes": note,
        } for surface_id, name, triggers, note in (
            ("listing_review", "ListingReview", ["commerce.listing.review"],
             "Independent draft-product review; product.created v1 or authenticated operator page."),
            ("paid_order_review", "PaidOrderReview", ["commerce.order.review"],
             "Independent paid-order review; order.paid v1 or authenticated order-review page."),
            ("fulfillment", "Fulfillment", [],
             "Requires exact PaidOrderReview result via typed app-registry inputs; no ListingReview prerequisite."),
        ))
    return bundle


@pytest.mark.parametrize("workflows", [False, True], ids=["deterministic-store", "coordinated-reviews"])
def test_saved_design_keeps_requested_workflows_and_same_common_commerce_data(
    commerce_context, persistence, monkeypatch, workflows,
):
    commerce_context.set("concept_blueprint", {"agentic_capabilities": [
        "Review draft listings and paid orders; coordinate fulfillment using the paid-order review.",
    ] if workflows else []})
    cards = []

    async def approve(_tool, payload, **_kwargs):
        cards.append(payload)
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    monkeypatch.setattr(save_design_doc, "use_ui_tool", approve)
    bundle = _commerce_design(workflows=workflows)
    result = inventory._save(commerce_context, bundle)
    assert result["outcome"] == "saved", result
    summary = persistence[2].await_args.kwargs["summary_payload"]
    surfaces = summary["surface_map"]["surfaces"]
    assert {row["label"] for row in surfaces if row["surface_kind"] == "workflow"} == (
        {"ListingReview", "PaidOrderReview", "Fulfillment"} if workflows else set()
    )
    assert summary["access_policy_review"]["pack_identities"] == detach(commerce_context.get("pack_selection"))
    assert any("Selected pack commerce version 0.1.21" in item for item in cards[0]["checkpoints"])
    writes = persistence[0].upsert_design_doc.await_args_list
    backend = next(call.kwargs for call in writes if call.kwargs["kind"] == "backend")
    assert backend["content"].startswith(bundle["backend_markdown"])
    contract = persistence[0].save_data_contract.await_args.kwargs["data_contract"]
    commerce = next(row for row in contract["surfaces"] if row["surface_id"] == "commerce")
    assert {row["name"] for row in commerce["collections"]} == {"products", "carts", "orders", "checkout_requests"}
    assert all(row["lifecycle"]["write_mode"] == "module_action" for row in commerce["collections"])


def _smoke_harness():
    """The documented browser qualification script, loaded without running it."""
    import importlib.util

    path = ROOT / "scripts/smoke_commerce_workflow_recipe.py"
    spec = importlib.util.spec_from_file_location("smoke_commerce_workflow_recipe_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_smoke_harness_checkout_calls_satisfy_the_commerce_action_schemas():
    """Both qualification variants seed a checkout; the calls must pass the pack's own input schemas."""
    from mozaiksai.core.runtime.composition.schema_validation import validate_json_schema

    harness = _smoke_harness()
    module = yaml.safe_load((PACK / "templates/modules/commerce/module.yaml").read_text())
    schemas = {action["id"]: action["input_schema"] for action in module["actions"]}
    result = harness.checkout_result_params("order-1", "run-1")

    assert validate_json_schema(harness.CHECKOUT_START_PARAMS, schemas["start_checkout"]) is None
    assert validate_json_schema(result, schemas["record_checkout_result"]) is None
    assert result["provider"] == "mozaikspay"
    # The schemas the harness follows still refuse a buyer-chosen or foreign provider.
    assert validate_json_schema({"payment_provider": "mozaikspay"}, schemas["start_checkout"]) is not None
    assert validate_json_schema({**result, "provider": "isolated_fixture"}, schemas["record_checkout_result"]) is not None
    source = (ROOT / "scripts/smoke_commerce_workflow_recipe.py").read_text(encoding="utf-8")
    assert '"start_checkout", dict(CHECKOUT_START_PARAMS)' in source
    assert "checkout_result_params(" in source.split('"record_checkout_result"', 1)[1].split("\n", 1)[0]


def test_order_detail_page_is_shipped_once_by_the_selected_pack(commerce_context):
    from factory_app.workflows._shared.generated_ui_contract import (
        resolve_registered_component_files,
    )
    from mozaiksai.core.workflow.generator_support.code_files import planned_page_path
    from mozaiksai.core.workflow.generator_support.module_action_inventory import (
        pack_owned_output_paths,
    )
    from tests.fixtures.commerce_workflows import commerce_design_bundle

    pages = commerce_design_bundle()["experience_spec"]["pages"]
    detail, = [page for page in pages if page["route"] == "/orders/:orderId"]
    expected = planned_page_path(detail)
    assert expected in pack_owned_output_paths(commerce_context)
    files = {
        path: (PACK / "templates" / path).read_text(encoding="utf-8")
        for path in ("ui/index.js", expected)
    }
    components, warnings = resolve_registered_component_files(files, source_label="Commerce")
    assert not warnings
    assert components["CommerceOrderDetail"] == {expected}
