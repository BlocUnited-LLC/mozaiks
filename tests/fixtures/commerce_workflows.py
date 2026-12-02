"""Deterministic captured outputs for the Commerce Factory qualification.

These are authored fixtures, not captured live model responses. They exercise the
existing PatternSelection, WorkflowBundleBuilderOutput and PackMetadataOutput
boundaries. Common Commerce capability templates are resolved by the caller and
are never copied here. The pinned handoff requires the registry/input owner from
PR 1167; authenticated live workflow transport is required for module dispatch.
Commerce status writes have no compare-and-swap contract: the reread rejects
already-observed staleness but cannot make a later concurrent update atomic.
"""
from __future__ import annotations

import copy
import json
import textwrap
from typing import Any

import yaml

PACK_NAME = "Commerce Operations"
VARIANTS = {
    "standard": {"minimum_description_length": 12, "fulfillment_limit_amount": 10000},
    "careful": {"minimum_description_length": 80, "fulfillment_limit_amount": 1000},
}
PAID_ORDER_INPUT = {
    "name": "paid_order",
    "workflow": "PaidOrderReview",
    "source": {"kind": "context", "context_key": "fulfillment_request"},
}

_TOOL_PREFIX = '''from __future__ import annotations

from mozaiksai.core.workflow.module_tools import dispatch_workflow_module_action
from mozaiksai.core.workflow.context.frozen import detach


async def _commerce(action, params):
    result = await dispatch_workflow_module_action("commerce", action, params)
    if not result.success:
        raise PermissionError(result.error or "commerce_action_denied")
    if not isinstance(result.data, dict):
        raise ValueError("commerce_action_returned_invalid_data")
    return result.data


def _output(context_variables):
    result = detach(context_variables.get("structured_output"))
    if not isinstance(result, dict):
        raise ValueError("validated_structured_output_required")
    return result


'''

_LISTING_TOOLS = _TOOL_PREFIX + '''async def load_record(context_variables=None):
    event = detach(context_variables.get("source_event")) or {}
    product_id = (event.get("payload") or {}).get("product_id") or context_variables.get("product_id")
    if event:
        if event.get("version") != 1 or event.get("type") != "domain.commerce.product.created":
            raise ValueError("product_event_version_mismatch")
        context_variables.set("product_id", product_id)
        context_variables.set("trigger_event_id", event["id"])
    if not isinstance(product_id, str) or not product_id:
        raise ValueError("product_id_required")
    record = (await _commerce("get_product", {"product_id": product_id})).get("product")
    if not isinstance(record, dict) or record.get("product_id") != product_id:
        raise ValueError("visible_product_required")
    context_variables.set("product_snapshot", record)
    return {"status": "ready"}


async def save_result(context_variables=None):
    output = _output(context_variables)
    product_id = context_variables.get("product_id")
    record = (await _commerce("get_product", {"product_id": product_id})).get("product")
    if not isinstance(record, dict) or record != detach(context_variables.get("product_snapshot")):
        raise ValueError("product_changed_after_review")
    if output["product_id"] != product_id:
        raise ValueError("review_product_mismatch")
    if output["decision"] == "publish":
        minimum = context_variables.get("minimum_description_length")
        if len(str(record.get("description") or "")) < minimum:
            raise ValueError("publication_description_policy_failed")
        if record.get("status") == "draft":
            saved = await _commerce("update_product", {"product_id": product_id, "status": "active"})
            if saved.get("success") is not True:
                raise ValueError("publication_not_confirmed")
            outcome = "published"
        elif record.get("status") == "active":
            outcome = "already_published"
        else:
            raise ValueError("archived_product_cannot_publish")
    else:
        outcome = "review_required"
    context_variables.set("listing_review", {**output, "outcome": outcome})
    return {"status": "saved"}
'''

_PAID_TOOLS = _TOOL_PREFIX + '''async def load_record(context_variables=None):
    event = detach(context_variables.get("source_event")) or {}
    order_id = (event.get("payload") or {}).get("order_id") or context_variables.get("order_id")
    if event:
        if event.get("version") != 1 or event.get("type") != "domain.commerce.order.paid":
            raise ValueError("paid_event_version_mismatch")
        context_variables.set("order_id", order_id)
        context_variables.set("trigger_event_id", event["id"])
    if not isinstance(order_id, str) or not order_id:
        raise ValueError("order_id_required")
    record = (await _commerce("get_order", {"order_id": order_id})).get("order")
    if (not isinstance(record, dict) or record.get("order_id") != order_id
            or (record.get("payment") or {}).get("status") != "paid"
            or record.get("status") not in {"paid", "processing", "fulfilled"}):
        raise ValueError("visible_paid_order_required")
    context_variables.set("order_snapshot", record)
    return {"status": "ready"}


async def save_result(context_variables=None):
    output = _output(context_variables)
    request = output["request"]
    order_id = context_variables.get("order_id")
    record = (await _commerce("get_order", {"order_id": order_id})).get("order")
    if not isinstance(record, dict) or record != detach(context_variables.get("order_snapshot")):
        raise ValueError("order_changed_after_review")
    expected = {"order_id": order_id, "order_updated_at": record["updated_at"],
                "total_amount": record["total_amount"], "currency": record["currency"],
                "source_event_id": context_variables.get("trigger_event_id")}
    if any(request[key] != value for key, value in expected.items()):
        raise ValueError("fulfillment_request_provenance_mismatch")
    decision = request["decision"]
    if record["status"] in {"processing", "fulfilled"}:
        if decision != "already_processed":
            raise ValueError("processed_order_requires_noop")
    elif decision == "already_processed":
        raise ValueError("unprocessed_order_cannot_claim_noop")
    elif decision == "approve" and record["total_amount"] > context_variables.get("fulfillment_limit_amount"):
        raise ValueError("fulfillment_amount_policy_failed")
    context_variables.set("fulfillment_request", request)
    context_variables.set("payment_review", output)
    return {"status": "saved"}
'''

_FULFILLMENT_TOOLS = _TOOL_PREFIX + '''import json

from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs


async def save_result(context_variables=None):
    output = _output(context_variables)
    # Validate the entire admitted value against its producer's closed business
    # schema. The router's object projection alone does not type nested fields.
    models, _ = load_workflow_structured_outputs("PaidOrderReview")
    request = models["FulfillmentRequest"].model_validate_json(
        json.dumps(detach(context_variables.get("paid_order")), allow_nan=False), strict=True,
    ).model_dump(mode="json")
    order_id = request["order_id"]
    if output["order_id"] != order_id:
        raise ValueError("fulfillment_order_mismatch")
    record = (await _commerce("get_order", {"order_id": order_id})).get("order")
    if (not isinstance(record, dict) or record.get("order_id") != order_id
            or (record.get("payment") or {}).get("status") != "paid"
            or record.get("status") not in {"paid", "processing", "fulfilled"}
            or record.get("total_amount") != request["total_amount"]
            or record.get("currency") != request["currency"]):
        raise ValueError("canonical_paid_order_required")
    if record["status"] == "paid" and record.get("updated_at") != request["order_updated_at"]:
        raise ValueError("fulfillment_request_is_ineligible_or_stale")
    if record["status"] in {"processing", "fulfilled"}:
        expected = "already_processed"
    elif request["decision"] == "review_required":
        expected = "review_required"
    elif (request["decision"] == "approve" and record["status"] == "paid"
          and record["total_amount"] <= context_variables.get("fulfillment_limit_amount")):
        expected = "fulfilled"
    else:
        raise ValueError("fulfillment_request_is_ineligible_or_stale")
    if output["outcome"] != expected:
        raise ValueError("fulfillment_outcome_mismatch")
    if expected == "fulfilled":
        # Commerce currently exposes no compare-and-swap setter. This reread
        # cannot protect against another writer changing state after it returns.
        saved = await _commerce("update_order_status", {
            "order_id": order_id, "status": "fulfilled", "note": output["note"],
        })
        if saved.get("success") is not True:
            raise ValueError("fulfillment_not_confirmed")
    context_variables.set("fulfillment_result", output)
    return {"status": "saved"}
'''


def _field(kind: str, description: str, values: list[str] | None = None) -> dict:
    return {"type": kind, "description": description, **({"values": values} if values else {})}


def _information(kind: str = "object") -> dict:
    return {"type": kind, "persisted": True, "model_visible": True,
            "writer_ids": ["deterministic_tool"], "source": {"type": "computed"}}


def _caller_id() -> dict:
    return {"type": "string", "persisted": True, "model_visible": True,
            "writer_ids": ["caller_input", "transition_router", "deterministic_tool"], "source": {"type": "state", "default": ""}}


def _operation(agent: str, function: str, success: str, target: str) -> dict:
    return {"agent": agent, "function": function,
            "context_key": f"{function}_status", "attempts_key": f"{function}_attempts",
            "result_field": "status", "error_value": "blocked", "max_attempts": 1,
            "retry_on": [], "retry_without_attempt": [],
            "routes": [{"value": success, "target_agent": target, "termination_reason": None},
                       {"value": "blocked", "target_agent": "terminate", "termination_reason": "workflow_failed"}]}


def _agent(name: str, role: str, instructions: str) -> dict:
    return {"name": name, "structured_outputs_required": True, "max_consecutive_auto_reply": 2,
            "prompt_sections": [{"id": "role", "heading": "[ROLE]", "content": role},
                                {"id": "instructions", "heading": "[INSTRUCTIONS]", "content": instructions}]}


def _bundle(name: str, variant: str) -> dict:
    policy = VARIANTS[variant]
    loading = name != "Fulfillment"
    model_name = f"{name}Result"
    definitions = {key: {"type": "integer", "model_visible": True,
                         "source": {"type": "config", "default": value}}
                   for key, value in policy.items()}
    definitions["trigger_event_id"] = _caller_id()
    definitions["source_event"] = {"type": "object", "persisted": True, "model_visible": False,
        "writer_ids": ["caller_input", "transition_router"], "source": {"type": "state", "default": {}}}
    models: dict[str, Any] = {}
    if loading:
        models["LoadRequest"] = {"type": "model", "fields": {
            "agent_message": _field("str", "Say that the authenticated canonical record will be loaded."),
            "operation": _field("literal", "Request the declared deterministic loader.", ["load"]),
        }}
    if name == "ListingReview":
        definitions.update(product_id=_caller_id(), product_snapshot=_information(), listing_review=_information())
        instructions = (
            "Review only the supplied product_snapshot, which the authenticated Commerce read loaded. "
            "The product_id identifies the requested draft; product_snapshot supplies its actual title, description and status. "
            "Publish only a draft with a clear title and description length at least minimum_description_length. "
            "Otherwise choose review_required and state the missing evidence. Copy product_id exactly. "
            "Return commerce.listing_review.v1. No workflow output grants catalog permissions."
        )
        result_fields = {
            "schema_version": _field("literal", "Version of this app's listing decision.", ["commerce.listing_review.v1"]),
            "product_id": _field("str", "Exact canonical product identifier."),
            "decision": _field("literal", "Review decision under the declared policy.", ["publish", "review_required"]),
            "reason": _field("str", "Brief reason tied to the supplied listing."),
            "agent_message": _field("str", "Brief owner-facing review summary."),
        }
        tools_source, event, capability, identifier = _LISTING_TOOLS, "domain.commerce.product.created", "commerce_workflows.listing.review", "product_id"
        visible = ["product_snapshot", "minimum_description_length"]
    elif name == "PaidOrderReview":
        definitions.update(order_id=_caller_id(), order_snapshot=_information(),
                           fulfillment_request=_information(), payment_review=_information())
        instructions = (
            "Review the canonical order_snapshot loaded through the authenticated Commerce backend. "
            "The event only selected the order; it does not establish payment authority. "
            "Copy order_id, updated_at as order_updated_at, total_amount and currency from order_snapshot, "
            "and copy trigger_event_id as source_event_id. Use request schema commerce.fulfillment_request.v1. "
            "Choose already_processed for processing/fulfilled orders, approve for a paid order at or below "
            "fulfillment_limit_amount, otherwise review_required. Never execute a payment or refund. "
            "The request is informational; fulfillment must reread the canonical order and enforce permissions."
        )
        models["FulfillmentRequest"] = {"type": "model", "fields": {
            "schema_version": _field("literal", "Version of the cross-workflow business payload.", ["commerce.fulfillment_request.v1"]),
            "order_id": _field("str", "Exact canonical order identifier."),
            "order_updated_at": _field("str", "Exact version timestamp observed in the canonical order."),
            "source_event_id": _field("str", "Exact authenticated event envelope identifier, or page request identifier."),
            "total_amount": _field("int", "Canonical total in minor currency units."),
            "currency": _field("str", "Canonical currency."),
            "decision": _field("literal", "Review under the approved fulfillment amount policy.", ["approve", "review_required", "already_processed"]),
            "reason": _field("str", "Brief decision reason."),
        }}
        result_fields = {"agent_message": _field("str", "Brief owner-facing payment review summary."),
                         "request": _field("FulfillmentRequest", "Typed informational request for the exact next workflow.")}
        tools_source, event, capability, identifier = _PAID_TOOLS, "domain.commerce.order.paid", "commerce_workflows.order.review", "order_id"
        visible = ["order_snapshot", "trigger_event_id", "fulfillment_limit_amount"]
    else:
        definitions.update({
            "workflow_inputs": {"type": "object", "persisted": True, "model_visible": False,
                                "authority_class": "closed_writer_routing_state", "writer_ids": ["transition_router"],
                                "source": {"type": "state"}},
            "paid_order": {"type": "object", "source": {"type": "data_reference", "required": True,
                            "snapshot": {"context_key": "workflow_inputs", "path": "inputs.paid_order.value"}}},
            "fulfillment_result": _information(),
        })
        instructions = (
            "Use only the required paid_order projection, the exact completed review request admitted by the router. "
            "It is informational and grants no permissions. Reject missing/foreign schema versions. "
            "Copy order_id exactly. Choose fulfilled only for decision approve at or below fulfillment_limit_amount; "
            "choose review_required for that decision and already_processed for that decision. "
            "The tool rereads canonical payment/order state and authorizes the Commerce action using this session's "
            "authenticated user before saving. Never claim a shipment, charge, refund, or external delivery. "
            "Fulfilled here records the Commerce fulfillment state only."
        )
        result_fields = {
            "schema_version": _field("literal", "Version of this app's fulfillment output.", ["commerce.fulfillment_result.v1"]),
            "order_id": _field("str", "Exact admitted paid_order identifier."),
            "outcome": _field("literal", "Record only the declared Commerce state or no-op.", ["fulfilled", "review_required", "already_processed"]),
            "note": _field("str", "Short fulfillment status note; no external shipment claim."),
            "agent_message": _field("str", "Brief owner-facing completion summary."),
        }
        tools_source, event, capability, identifier = _FULFILLMENT_TOOLS, None, None, None
        visible = ["paid_order", "fulfillment_limit_amount"]
    models[model_name] = {"type": "model", "fields": result_fields}
    agents = [_agent("ResultAgent", f"Produce the {name} typed business result.", instructions)]
    registry = {"ResultAgent": model_name}
    projections = {"ResultAgent": {"variables": visible}}
    if loading:
        agents.insert(0, _agent("LoaderAgent", "Request the permissioned canonical Commerce record.",
                               "Return LoadRequest with operation load. The tool uses the declared record identifier "
                               "and this run's authenticated session. Do not infer order/product facts from the event."))
        registry["LoaderAgent"] = "LoadRequest"
        projections["LoaderAgent"] = {"variables": [identifier]}
    triggers = [{"type": "chat", "description": "Authenticated operator review with active workflow transport."}]
    if event:
        triggers.append({"type": "event", "event": event, "capability_id": capability,
                         "description": f"Review the canonical Commerce {identifier} after this committed business event."})
    tool_bindings = [{"agent": "ResultAgent", "file": "operations.py", "function": "save_result",
                      "description": "Validate and save the typed result through existing Commerce policy.",
                      "tool_type": "Agent_Tool", "auto_tool_call": True}]
    outcomes = [_operation("ResultAgent", "save_result", "saved", "terminate")]
    if loading:
        tool_bindings.insert(0, {"agent": "LoaderAgent", "file": "operations.py", "function": "load_record",
                                 "description": "Load the canonical record through authenticated Commerce dispatch.",
                                 "tool_type": "Agent_Tool", "auto_tool_call": True})
        outcomes.insert(0, _operation("LoaderAgent", "load_record", "ready", "ResultAgent"))
    documents = {
        "orchestrator.yaml": {"schema_version": "mozaiks.orchestrator.v1", "workflow_name": name,
                              "max_turns": 8, "human_in_the_loop": False, "workflow_startup_mode": "AgentDriven",
                              "orchestration_pattern": "ag2_network", "initial_agent": "LoaderAgent" if loading else "ResultAgent",
                              "initial_message": f"Run the authenticated {name} review using its supplied canonical inputs.",
                              "triggers": triggers},
        "agents.yaml": {"agents": agents},
        "transition_graph.yaml": {"transition_rules": []},
        "context_variables.yaml": {"definitions": definitions, "agents": projections},
        "structured_outputs.yaml": {"schema_version": "mozaiks.structured_outputs.v1", "registry": registry, "models": models},
        "tools.yaml": {"tools": tool_bindings, "lifecycle_tools": []},
        "middleware.yaml": {"prompt_middleware": []},
        "ui_config.yaml": {"visual_agents": ["ResultAgent"]},
    }
    files = [{"filename": path, "content": yaml.safe_dump(value, sort_keys=False), "installRequirements": []} for path, value in documents.items()]
    files += [{"filename": "tools/__init__.py", "content": "", "installRequirements": []},
              {"filename": "tools/operations.py", "content": textwrap.dedent(tools_source), "installRequirements": []}]
    return {"workflow_name": name, "pattern_id": 1, "pattern_name": "Pipeline",
            "agent_message": f"Prepared {name} from deterministic commerce fixtures.",
            "outcome_plans": outcomes, "statusbar_middleware": [], "files": files}


def commerce_workflow_fixture(variant: str = "standard") -> dict[str, Any]:
    """Return independent captured planning outputs; performs no IO/model calls."""
    if variant not in VARIANTS:
        raise ValueError(f"Unknown commerce workflow variant: {variant}")
    specs = [{"name": name, "role": "supporting" if name == "Fulfillment" else "primary",
              "description": description, "design_surface_id": {"ListingReview": "listing_review", "PaidOrderReview": "paid_order_review", "Fulfillment": "fulfillment"}[name],
              "pattern_id": 1, "pattern_name": "Pipeline", "initial_agent": "WorkflowBundleBuilderAgent",
              "initial_message": f"Generate {name}: {description}",
              "depends_on": ["PaidOrderReview"] if name == "Fulfillment" else [],
              "inputs": [copy.deepcopy(PAID_ORDER_INPUT)] if name == "Fulfillment" else [],
              "result_write_plans": []}
             for name, description in [("ListingReview", "Review a draft listing through canonical Commerce policy."),
                                       ("PaidOrderReview", "Review a paid order and publish a pinned fulfillment request."),
                                       ("Fulfillment", "Consume the exact review request and record fulfillment state.")]]
    entries = [_bundle(spec["name"], variant) for spec in specs]
    graph = {"version": 3, "pack_name": PACK_NAME,
             "description": "Independent listing/payment triggers and one exact paid-order handoff.",
             "artifact_dependency_graph": {}, "entrypoints": [], "transitions": [],
             "workflows": [{"id": spec["name"], "description": spec["description"],
                            "startup_mode": "AgentDriven", "interaction_mode": "agent_directed",
                            "launch_behavior": "auto_start", "handoff_style": "continuous_chat",
                            "dependencies": [{"id": dep, "scope": "user", "gating": "required", "reason": None}
                                             for dep in spec["depends_on"]], "inputs": spec["inputs"]}
                           for spec in specs],
             "workflow_sequences": [{"id": "paid_order", "description": "Review before fulfillment.",
                                      "affected_declarative_families": [],
                                      "steps": [{"workflows": ["PaidOrderReview"], "transition": None},
                                                {"workflows": ["Fulfillment"], "transition": None}]}]}
    metadata = copy.deepcopy(graph)
    metadata["artifact_dependency_graph"] = json.dumps(metadata["artifact_dependency_graph"])
    results = {entry["workflow_name"].lower(): {**copy.deepcopy(entry),
                "_task_id": entry["workflow_name"].lower(), "_worker_agent": "WorkflowBundleBuilderAgent"}
               for entry in entries}
    results["_meta"] = {"batch_id": "workflow_generation_tasks", "task_count": len(entries)}
    return {"variant": variant, "review_policy": dict(VARIANTS[variant]),
            "fixture_provenance": "authored deterministic responses; no live provider calls",
            "pattern_selection": {"PatternSelection": {"pack_name": PACK_NAME, "is_multi_workflow": True,
                "pack_partition_reason": "Listing review and paid-order review have independent business triggers; fulfillment consumes one exact paid-order review.",
                "workflows": specs}},
            "pack_name": PACK_NAME, "workflows_spec": copy.deepcopy(specs), "bundle_entries": entries,
            "workflow_bundle_results": results, "pack_metadata": {"PackMetadata": {"workflow_graph": metadata}},
            "workflow_registry": graph, "app_files": _receiver_files()}


def _receiver_files() -> dict[str, str]:
    """The generated app owns its two subscriptions and workflow capabilities."""
    module = {"schema_version": "mozaiks.module.v1",
              "module": {"id": "commerce_workflows", "display_name": "Commerce Operations",
                         "version": "1.0.0", "owner": "app", "visibility": "app", "type": "standard",
                         "handler": "backend.handler:CommerceWorkflowsHandler"},
              "capabilities": [
                  {"capability_id": "commerce_workflows.listing.review", "kind": "workflow",
                   "target": "ListingReview", "title": "Review listing"},
                  {"capability_id": "commerce_workflows.order.review", "kind": "workflow",
                   "target": "PaidOrderReview", "title": "Review paid order"},
                  {"capability_id": "fulfillment", "kind": "workflow",
                   "target": "Fulfillment", "title": "Continue fulfillment"},
              ]}
    reactions = {"schema_version": "mozaiks.reactions.v1", "reactions": [
        {"id": "created_product_listing_review", "event_type": "domain.commerce.product.created",
         "target": {"kind": "capability", "capability_id": "commerce_workflows.listing.review"}},
        {"id": "paid_order_review", "event_type": "domain.commerce.order.paid",
         "target": {"kind": "capability", "capability_id": "commerce_workflows.order.review"}},
    ]}
    return {
        "modules/commerce_workflows/module.yaml": yaml.safe_dump(module, sort_keys=False),
        "modules/commerce_workflows/contracts/reactions.yaml": yaml.safe_dump(reactions, sort_keys=False),
        "modules/commerce_workflows/backend/handler.py": (
            'class CommerceWorkflowsHandler:\n'
            '    """Workflow capability identity; business actions remain in Commerce."""\n'
        ),
    }


def commerce_model_reply(workflow: str, context: Any) -> dict[str, Any]:
    """A deterministic provider fixture, never a claim of live model reasoning.

    The caller first invokes the generated loader for review workflows. Context
    values are actual canonical records loaded by the permissioned tool.
    """
    from mozaiksai.core.workflow.context.frozen import detach

    if workflow == "ListingReview":
        record = detach(context.get("product_snapshot"))
        decision = ("publish" if len(record["description"]) >= context.get("minimum_description_length")
                    else "review_required")
        return {"schema_version": "commerce.listing_review.v1", "product_id": record["product_id"],
                "decision": decision, "reason": "Apply the approved listing description policy.",
                "agent_message": "Listing review completed."}
    if workflow == "PaidOrderReview":
        record = detach(context.get("order_snapshot"))
        decision = ("already_processed" if record["status"] in {"processing", "fulfilled"}
                    else "approve" if record["total_amount"] <= context.get("fulfillment_limit_amount")
                    else "review_required")
        return {"agent_message": "Paid order review completed.", "request": {
            "schema_version": "commerce.fulfillment_request.v1", "order_id": record["order_id"],
            "order_updated_at": record["updated_at"], "source_event_id": context.get("trigger_event_id"),
            "total_amount": record["total_amount"], "currency": record["currency"],
            "decision": decision, "reason": "Apply the approved fulfillment amount limit.",
        }}
    if workflow == "Fulfillment":
        request = detach(context.get("paid_order"))
        outcome = {"approve": "fulfilled", "review_required": "review_required",
                   "already_processed": "already_processed"}[request["decision"]]
        return {"schema_version": "commerce.fulfillment_result.v1", "order_id": request["order_id"],
                "outcome": outcome, "note": "Recorded fixture fulfillment state; no external shipment.",
                "agent_message": "Fulfillment state recorded."}
    raise ValueError(f"Unknown commerce workflow: {workflow}")


def commerce_design_bundle() -> dict[str, Any]:
    """Authored commerce design response for the real DesignDocs save boundary.

    The caller must supply the matching approved concept's agentic_capabilities
    before save. DesignDocs normalizes away unrequested workflow surfaces.
    """
    from tests.test_designdocs_monetization_inventory import _bundle as design_bundle

    bundle = design_bundle(pricing=False)
    bundle.update(
        agent_message="Review the Commerce catalog, orders and coordinated operator workflows.",
        frontend_markdown=(
            "# Commerce experience\nProducts, Product, Cart and Orders retain the common commerce pack pages. "
            "Operations uses the shared PageHeader actions to start ListingReview and PaidOrderReview. "
            "The paid-order action selects journey paid_order; Fulfillment is its continuation, not a third independent button."
        ),
        backend_markdown=(
            "# Commerce operations\nThe commerce module owns catalog, inventory, cart, checkout requests, orders and fulfillment state. "
            "ListingReview and PaidOrderReview have independent business entries and no workflow prerequisites. "
            "The app-owned commerce_workflows receiver declares commerce_workflows.listing.review and "
            "commerce_workflows.order.review capabilities for product.created v1 and order.paid v1 subscriptions. "
            "Fulfillment has surface id fulfillment and capability fulfillment, no event subscription, and requires only "
            "the exact completed PaidOrderReview.fulfillment_request through the app-owned registry paid_order sequence. "
            "The business payload is commerce.fulfillment_request.v1: schema_version, order_id, order_updated_at, "
            "source_event_id, currency and reason strings; total_amount integer minor units; "
            "decision approve|review_required|already_processed. Its closed producer model validates the complete consumer value. "
            "All record access uses authenticated dispatch to commerce.get_product, commerce.update_product, "
            "commerce.get_order and commerce.update_order_status with current backend permissions. "
            "Canonical pending order timestamps must still match. State writes are not atomic against concurrent writers. "
            "Payment/refund execution remains backend integration-owned. No returns or shipping-carrier subsystem is requested."
        ),
        database_markdown=(
            "# Commerce data\nReuse the selected commerce pack products, carts, orders and checkout_requests collections. "
            "All app records retain module_action write ownership. Review results and exact workflow input snapshots "
            "persist through the existing ChatSessions context; add no commerce collections."
        ),
        data_contract="selected_pack_data",
    )
    bundle["experience_spec"].update(
        navigation_model="Top-level commerce routes with an authenticated Operations page",
        brand_direction="Clear operational commerce interface",
        pages=[{
            "name": name, "ui_surface": "declarative_page", "route": route, "layout": "full-width",
            "intent": intent, "sections": [{"id": section, "primitive": primitive, "intent": intent}],
        } for name, route, section, primitive, intent in (
            ("Products", "/products", "products", "ResourceTable", "Browse and manage the canonical product catalog."),
            ("Product", "/products/:productId", "product", "Panel", "Read one product through Commerce policy."),
            ("Cart", "/cart", "cart", "ResourceTable", "Manage the authenticated viewer's canonical cart."),
            ("Orders", "/orders", "orders", "ResourceTable", "Read authorized orders and their fulfillment state."),
            ("Operations", "/operations", "operations", "PageHeader",
             "Start independent listing review or paid-order review; paid_order continues to Fulfillment."),
        )],
    )
    bundle["surface_map"]["surfaces"] = [
        {"surface_id": "commerce", "label": "Commerce", "surface_kind": "module", "owner": "app",
         "source_capability_packs": ["commerce"], "primary_entities": ["Product", "Cart", "Order", "CheckoutRequest"],
         "owned_pages": ["Products", "Product", "Cart", "Orders"],
         "notes": "Retain the common commerce pack templates, canonical records and backend action permissions."},
        {"surface_id": "commerce_operations", "label": "Operations", "surface_kind": "ui_only", "owner": "app",
         "source_capability_packs": ["commerce"], "primary_entities": [], "owned_pages": ["Operations"],
         "notes": "Two authenticated page actions; Fulfillment is continuation-only and all actions retain backend admission."},
        *[{"surface_id": surface_id, "label": name, "surface_kind": "workflow", "owner": "app",
           "source_capability_packs": ["commerce"], "primary_entities": [], "owned_pages": [],
           "workflow_triggers": triggers, "notes": notes}
          for surface_id, name, triggers, notes in (
              ("listing_review", "ListingReview", ["commerce_workflows.listing.review"],
               "Independent product.created v1 or authenticated operator entry; canonical draft review."),
              ("paid_order_review", "PaidOrderReview", ["commerce_workflows.order.review"],
               "Independent order.paid v1 or authenticated order entry; publish the exact typed fulfillment request."),
              ("fulfillment", "Fulfillment", [],
               "Required PaidOrderReview input; only paid_order continuation with authenticated active transport."),
          )],
    ]
    return bundle
