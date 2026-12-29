"""App-owned handoff values fail closed before any Commerce status mutation."""

from __future__ import annotations

import copy
from types import ModuleType
from unittest.mock import AsyncMock

import pytest
import yaml

from mozaiksai.core.runtime.composition.module_executor import ModuleResult
from mozaiksai.core.workflow.outputs.structured import invalidate_workflow_structured_outputs
from mozaiksai.core.workflow.workflow_manager import workflow_manager
from tests.fixtures.commerce_workflows import commerce_workflow_fixture, threshold_revision


def test_threshold_revision_changes_only_the_two_fulfillment_limits():
    original = commerce_workflow_fixture()["bundle_entries"]
    expected = copy.deepcopy(original)
    revised = threshold_revision(original)
    assert original == expected
    changed = []
    for entry in expected:
        for file in entry["files"]:
            if entry["workflow_name"] in ("PaidOrderReview", "Fulfillment") and file["filename"] == "context_variables.yaml":
                changed.append(entry["workflow_name"])
                settings = yaml.safe_load(file["content"])
                source = settings["definitions"]["fulfillment_limit_amount"]["source"]
                assert source == {"type": "config", "default": 10000}
                source["default"] = 1000
                file["content"] = yaml.safe_dump(settings, sort_keys=False)
    assert sorted(changed) == ["Fulfillment", "PaidOrderReview"]
    assert revised == expected
    with pytest.raises(ValueError, match="standard fulfillment policy"):
        threshold_revision(revised)


class _Context(dict):
    def set(self, key, value):
        self[key] = value


@pytest.fixture
def fulfillment(monkeypatch):
    fixture = commerce_workflow_fixture()
    entries = {entry["workflow_name"]: entry for entry in fixture["bundle_entries"]}
    configurations = {name: {file["filename"].removesuffix(".yaml"): yaml.safe_load(file["content"])
                            for file in entry["files"] if file["filename"].endswith(".yaml")}
                      for name, entry in entries.items()}
    monkeypatch.setattr(workflow_manager, "get_config", lambda name: configurations[name])
    invalidate_workflow_structured_outputs("PaidOrderReview")
    tool = ModuleType("commerce_fulfillment_fixture_tool")
    source = next(file["content"] for file in entries["Fulfillment"]["files"]
                  if file["filename"] == "tools/operations.py")
    exec(compile(source, "Fulfillment/tools/operations.py", "exec"), tool.__dict__)
    record = {"order_id": "order-1", "status": "paid", "payment": {"status": "paid"},
              "updated_at": "2026-12-02T02:00:00+00:00", "total_amount": 2500, "currency": "USD"}
    request = {"schema_version": "commerce.fulfillment_request.v1", "order_id": "order-1",
               "order_updated_at": record["updated_at"], "source_event_id": "paid-event-1",
               "total_amount": 2500, "currency": "USD", "decision": "approve", "reason": "Approved amount."}
    context = _Context(paid_order=request, fulfillment_limit_amount=10000, structured_output={
        "schema_version": "commerce.fulfillment_result.v1", "order_id": "order-1", "outcome": "fulfilled",
        "note": "Record local fixture fulfillment state.", "agent_message": "Fulfillment state recorded.",
    })

    async def dispatch(module, action, params):
        assert module == "commerce"
        assert params["order_id"] == "order-1"
        if action == "get_order":
            return ModuleResult(success=True, data={"order": copy.deepcopy(record)})
        assert action == "update_order_status"
        assert params["status"] == "fulfilled"
        record["status"] = "fulfilled"
        return ModuleResult(success=True, data={"success": True, "order": copy.deepcopy(record)})

    boundary = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr(tool, "dispatch_workflow_module_action", boundary)
    yield tool.save_result, context, record, boundary
    invalidate_workflow_structured_outputs("PaidOrderReview")


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("schema_version", "commerce.fulfillment_request.v2"),
    ("order_id", 12),
    ("order_updated_at", None),
    ("source_event_id", {"id": "forged"}),
    ("total_amount", "2500"),
    ("total_amount", True),
    ("total_amount", 2500.0),
    ("total_amount", float("nan")),
    ("currency", ["USD"]),
    ("decision", "ship"),
    ("reason", ["approved"]),
    ("undeclared_authority", "commerce.orders.manage"),
])
async def test_full_handoff_schema_rejects_tampered_values_before_backend_read(fulfillment, field, value):
    save, context, _, boundary = fulfillment
    context["paid_order"][field] = value
    with pytest.raises(ValueError):
        await save(context)
    boundary.assert_not_awaited()
    assert "fulfillment_result" not in context


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["order_updated_at", "source_event_id", "decision", "reason"])
async def test_incomplete_handoff_is_rejected_before_backend_read(fulfillment, missing):
    save, context, _, boundary = fulfillment
    del context["paid_order"][missing]
    with pytest.raises(ValueError):
        await save(context)
    boundary.assert_not_awaited()
    assert "fulfillment_result" not in context


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,outcome", [("approve", "fulfilled"), ("review_required", "review_required")])
async def test_changed_pending_order_version_blocks_every_outcome(fulfillment, decision, outcome):
    save, context, record, boundary = fulfillment
    context["paid_order"]["decision"] = decision
    context["structured_output"]["outcome"] = outcome
    record["updated_at"] = "2026-12-02T02:01:00+00:00"
    with pytest.raises(ValueError, match="ineligible_or_stale"):
        await save(context)
    assert [call.args[1] for call in boundary.await_args_list] == ["get_order"]
    assert "fulfillment_result" not in context


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["cancelled", "refunded", "checkout_pending", "payment_failed", "expired"])
@pytest.mark.parametrize("decision,outcome", [("approve", "fulfilled"), ("review_required", "review_required")])
async def test_ineligible_canonical_state_blocks_approval_and_review_save(fulfillment, status, decision, outcome):
    save, context, record, boundary = fulfillment
    record["status"] = status
    context["paid_order"]["decision"] = decision
    context["structured_output"]["outcome"] = outcome
    with pytest.raises(ValueError, match="canonical_paid_order_required"):
        await save(context)
    assert [call.args[1] for call in boundary.await_args_list] == ["get_order"]
    assert "fulfillment_result" not in context


@pytest.mark.asyncio
async def test_valid_exact_request_dispatches_the_existing_status_action(fulfillment):
    save, context, record, boundary = fulfillment
    assert await save(context) == {"status": "saved"}
    assert [call.args[1] for call in boundary.await_args_list] == ["get_order", "update_order_status"]
    assert record["status"] == "fulfilled"
    assert context["fulfillment_result"] == context["structured_output"]


@pytest.mark.asyncio
async def test_current_review_request_persists_without_status_write(fulfillment):
    save, context, record, boundary = fulfillment
    context["paid_order"]["decision"] = "review_required"
    context["structured_output"]["outcome"] = "review_required"
    assert await save(context) == {"status": "saved"}
    assert [call.args[1] for call in boundary.await_args_list] == ["get_order"]
    assert record["status"] == "paid"
    assert context["fulfillment_result"]["outcome"] == "review_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["processing", "fulfilled"])
async def test_previously_processed_order_is_a_noop_even_when_its_version_advanced(fulfillment, status):
    save, context, record, boundary = fulfillment
    record.update(status=status, updated_at="2026-12-02T02:02:00+00:00")
    context["structured_output"]["outcome"] = "already_processed"
    assert await save(context) == {"status": "saved"}
    assert [call.args[1] for call in boundary.await_args_list] == ["get_order"]
    assert record["status"] == status
    assert context["fulfillment_result"]["outcome"] == "already_processed"


@pytest.mark.asyncio
async def test_backend_permission_denial_never_persists_a_completion(fulfillment):
    save, context, _, boundary = fulfillment
    boundary.side_effect = None
    boundary.return_value = ModuleResult(success=False, error="permission_denied")
    with pytest.raises(PermissionError, match="permission_denied"):
        await save(context)
    boundary.assert_awaited_once_with("commerce", "get_order", {"order_id": "order-1"})
    assert "fulfillment_result" not in context


def test_saved_design_and_pattern_plan_share_exact_commerce_workflow_surfaces():
    from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
    from tests.fixtures.commerce_workflows import commerce_design_bundle

    design = commerce_design_bundle()
    design_models, _ = load_workflow_structured_outputs("DesignDocs")
    design_models["DesignDocsBundle"].model_validate(design)
    fixture = commerce_workflow_fixture()
    generator_models, _ = load_workflow_structured_outputs("AgentGenerator")
    generator_models["PatternSelectionOutput"].model_validate(fixture["pattern_selection"])
    surfaces = {row["label"]: row["surface_id"] for row in design["surface_map"]["surfaces"]
                if row["surface_kind"] == "workflow"}
    assert surfaces == {row["name"]: row["design_surface_id"] for row in fixture["workflows_spec"]}
    assert {page["route"] for page in design["experience_spec"]["pages"]} == {
        "/products", "/products/:productId", "/cart", "/orders", "/orders/:orderId", "/operations",
    }
    assert "Reports" not in str(design)
    assert design["data_contract"] == "selected_pack_data"


def test_receiver_resolves_every_generated_capability_without_a_fulfillment_subscription():
    from factory_app.workflows._shared.workflow_integration import (
        extract_workflow_integration_metadata_from_bundle_entries,
    )

    fixture = commerce_workflow_fixture()
    metadata = extract_workflow_integration_metadata_from_bundle_entries(fixture["bundle_entries"])
    module = yaml.safe_load(fixture["app_files"]["modules/commerce_workflows/module.yaml"])
    capabilities = {entry["capability_id"]: entry["target"] for entry in module["capabilities"]}
    assert {row["capability_id"]: row["workflow_name"] for row in metadata["workflows"]} == capabilities
    reactions = yaml.safe_load(fixture["app_files"]["modules/commerce_workflows/contracts/reactions.yaml"])
    assert {row["target"]["capability_id"] for row in reactions["reactions"]} == {
        "commerce_workflows.listing.review", "commerce_workflows.order.review",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("nested_changed", [False, True], ids=["unchanged-nested-order", "changed-nested-order"])
async def test_paid_review_compares_detached_frozen_snapshot_exactly(monkeypatch, nested_changed):
    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
    from mozaiksai.core.workflow.context.frozen import detach
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
    from tests.fixtures.commerce_workflows import commerce_model_reply

    entry = next(row for row in commerce_workflow_fixture()["bundle_entries"]
                 if row["workflow_name"] == "PaidOrderReview")
    source = next(file["content"] for file in entry["files"] if file["filename"] == "tools/operations.py")
    tool = ModuleType("commerce_paid_review_frozen_snapshot_tool")
    exec(compile(source, "PaidOrderReview/tools/operations.py", "exec"), tool.__dict__)
    record = {"order_id": "order-1", "status": "paid", "payment": {"status": "paid"},
              "updated_at": "2026-12-02T02:00:00+00:00", "total_amount": 2500, "currency": "USD",
              "items": [{"product_id": "product-1", "quantity": 1, "unit_amount": 2500}]}
    boundary = AsyncMock(return_value=ModuleResult(success=True, data={"order": record}))
    monkeypatch.setattr(tool, "dispatch_workflow_module_action", boundary)
    bridge = ContextVariablesBridge({"order_id": "order-1", "trigger_event_id": "paid-event-1",
                                     "fulfillment_limit_amount": 10000})
    loading = StructuredOutputOverlay(bridge, {"operation": "load", "agent_message": "Load the canonical order."})
    assert await tool.load_record(loading) == {"status": "ready"}
    assert isinstance(bridge.get("order_snapshot")["items"], tuple)
    assert isinstance(record["items"], list)
    assert detach(bridge.get("order_snapshot")) == record
    reply = commerce_model_reply("PaidOrderReview", bridge)
    if nested_changed:
        record["items"][0]["quantity"] = 2
    boundary.return_value = ModuleResult(success=True, data={"order": copy.deepcopy(record)})
    reviewing = StructuredOutputOverlay(bridge, reply)
    if nested_changed:
        with pytest.raises(ValueError, match="order_changed_after_review"):
            await tool.save_result(reviewing)
        assert bridge.get("fulfillment_request") is None
        assert bridge.get("payment_review") is None
    else:
        assert await tool.save_result(reviewing) == {"status": "saved"}
        assert detach(bridge.get("fulfillment_request")) == reply["request"]
        assert detach(bridge.get("payment_review")) == reply
    assert [call.args[1] for call in boundary.await_args_list] == ["get_order", "get_order"]
