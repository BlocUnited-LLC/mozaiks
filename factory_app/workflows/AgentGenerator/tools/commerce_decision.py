"""Bind the reviewed Commerce handoff to its deterministic, app-local tools."""

from __future__ import annotations

from typing import Any

import yaml

from .outcome_materialization import WorkflowOutcomePlan


def decision_workflows(workflows: list[dict], surface_map: dict) -> dict[str, str]:
    """Scope this contract by the design and typed edge, never by workflow names or prose."""
    surfaces = {
        row["surface_id"] for row in surface_map.get("surfaces", [])
        if row.get("surface_kind") == "workflow" and "commerce" in (row.get("source_capability_packs") or [])
        and ("domain.commerce.fulfillment_request.v1" in (row.get("events_emitted") or [])
             or {"commerce.order.review", "commerce_workflows.order.review"}.intersection(row.get("workflow_triggers") or []))
    }
    if not surfaces:
        return {}
    producers = {
        binding["workflow"] for item in workflows for binding in item.get("inputs") or []
        if binding["source"]["kind"] == "context" and binding["source"]["context_key"] == "fulfillment_request"
    }
    decisions = {w["name"]: w["design_surface_id"] for w in workflows
                 if w.get("design_surface_id") in surfaces and w["name"] in producers}
    if set(decisions) != producers or any(
        sum(w.get("design_surface_id") == surface for w in workflows) != 1
        for surface in decisions.values()
    ):
        raise ValueError(
            "Bind each fulfillment_request producer to its own reviewed Commerce order-review "
            "design_surface_id before approving the workflow plan."
        )
    return decisions


async def verify_decision_review(context: Any, binding: Any, workflows: list[dict]) -> None:
    """A structurally valid decision tool still requires the exact approved Commerce design."""
    from mozaiksai.core.workflow.context.frozen import detach

    surface_map = detach(context.get("design_surface_map")) or {}
    if not decision_workflows(workflows, surface_map):
        return

    from factory_app.workflows._shared.export_inputs import load_pinned_input_record
    from factory_app.workflows._shared.subscription_revision import subscription_revision_baseline
    from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
        PackIntegrityError,
    )
    from factory_app.workflows.DesignDocs.tools.save_design_doc import verified_design_summary
    from mozaiksai.core.artifacts import get_artifact_store
    from mozaiksai.core.workflow.generator_support.design_access_policy import (
        resolve_design_role_projection,
    )

    revision = subscription_revision_baseline(context)
    record_id = revision.design_record.id if revision else context.get("design_docs_artifact_version_id")
    owner = context.get("user_id")
    if not record_id or not owner:
        raise ValueError("Commerce decision export requires the pinned owner-reviewed design.")
    record = await load_pinned_input_record(
        artifact_store=get_artifact_store(), family="design_docs", record_id=record_id,
        app_id=binding.target_app_id, user_id=owner,
    )
    source = revision.input_binding if revision else binding
    summary = verified_design_summary(record, user_id=owner, build_id=source.build_id)
    try:
        _, roles = resolve_design_role_projection({
            "design_docs_build_artifact": record.model_dump(mode="json", by_alias=True),
            "run_build_binding": source.model_dump(), "design_surface_map": surface_map,
        })
    except PackIntegrityError as exc:
        raise ValueError("The reviewed Commerce pack changed. Renew the DesignDocs review.") from exc
    packs = summary["access_policy_review"].get("pack_identities") or []
    if not any(p["pack_id"] == "commerce" for p in packs) or not any(
        {"commerce.orders.read", "commerce.orders.manage"} <= set(role["permissions"]) for role in roles
    ):
        raise ValueError("Review Commerce with one operator role allowed to read and manage orders.")


DECISION_BRIEF = (
    "Declare operations.py in tools.yaml with automatic load_record on the initial agent then save_result "
    "on the structured decision agent. Factory supplies that file. Use outcome_plans with status ready "
    "to the decision agent, saved to terminate and blocked to workflow_failed for both. "
    "Declare order_id, trigger_event_id, source_event and configured integer fulfillment_limit_amount. "
    "Use only the configured threshold. If missing, flag it for review instead of inventing a limit. "
    "Use persisted computed object outputs order_snapshot, payment_review and fulfillment_request "
    "written only by deterministic_tool. Return request: FulfillmentRequest and agent_message: str. "
    "FulfillmentRequest requires schema_version literal commerce.fulfillment_request.v1, order_id, "
    "order_updated_at, source_event_id, currency and reason as strings, total_amount as integer and "
    "decision literal approve, review_required or already_processed."
)


def materialize_decision(entry: dict[str, Any]) -> dict[str, Any]:
    """Use existing auto-tool and outcome declarations. Never supply missing business policy or decisions."""
    files = {f["filename"]: f["content"] for f in entry["files"]}
    tools = yaml.safe_load(files["tools.yaml"]).get("tools") or []
    operations = [t for t in tools if t.get("file") == "operations.py"]
    bindings = {t["function"]: t["agent"] for t in operations
                if t.get("auto_tool_call") is True and t.get("tool_type") == "Agent_Tool"}
    if len(operations) != 2 or set(bindings) != {"load_record", "save_result"}:
        raise ValueError(DECISION_BRIEF)
    loader, writer = bindings["load_record"], bindings["save_result"]
    if loader == writer or yaml.safe_load(files["orchestrator.yaml"])["initial_agent"] != loader:
        raise ValueError("Start with the Commerce order loader before the decision agent.")
    agents = yaml.safe_load(files["agents.yaml"])["agents"]
    if not any(a["name"] == writer and a.get("structured_outputs_required") is True for a in agents):
        raise ValueError("Require structured output on the Commerce decision agent.")
    outputs = yaml.safe_load(files["structured_outputs.yaml"])
    models = outputs["models"]
    fields = models[outputs["registry"][writer]]["fields"]
    if (fields.get("request", {}).get("type") != "FulfillmentRequest"
            or fields["request"].get("optional") or fields["request"].get("required") is False
            or "default" in fields["request"]):
        raise ValueError("The save_result agent requires a typed FulfillmentRequest request.")
    request = models["FulfillmentRequest"]["fields"]
    if set(request) != set(REQUEST_FIELDS) or any(
        request[k].get("type") != spec["type"] or request[k].get("values") != spec.get("values")
        or request[k].get("optional") or request[k].get("required") is False or "default" in request[k]
        for k, spec in REQUEST_FIELDS.items()
    ):
        raise ValueError("Use the exact required commerce.fulfillment_request.v1 fields in structured_outputs.yaml.")
    definitions = yaml.safe_load(files["context_variables.yaml"])["definitions"]
    for key in ("order_snapshot", "payment_review", "fulfillment_request"):
        slot = definitions.get(key, {})
        if (slot.get("type") != "object" or slot.get("writer_ids") != ["deterministic_tool"]
                or slot.get("source") != {"type": "computed"} or slot.get("persisted") is not True):
            raise ValueError(f"{key} requires a persisted computed object written only by deterministic_tool.")
    limit = definitions.get("fulfillment_limit_amount", {}).get("source", {})
    if (limit.get("type") != "config" or type(limit.get("default")) is not int or limit["default"] < 0
            or not {"order_id", "trigger_event_id", "source_event"} <= definitions.keys()):
        raise ValueError("Require the canonical order inputs and configured fulfillment_limit_amount in minor units.")
    plans = [WorkflowOutcomePlan.model_validate(p) for p in entry.get("outcome_plans", [])]
    for fn, success, target in (("load_record", "ready", writer), ("save_result", "saved", "terminate")):
        plan = next((p for p in plans if p.agent == bindings[fn] and p.function == fn), None)
        if (not plan or plan.result_field != "status" or plan.error_value != "blocked"
                or {(r.value, r.target_agent, r.termination_reason) for r in plan.routes}
                != {(success, target, None), ("blocked", "terminate", "workflow_failed")}):
            raise ValueError(f"Require {fn} success and blocked failure routes in outcome_plans.")
    path = "tools/operations.py"
    if path in files:
        if files[path] != PAID_TOOLS:
            raise ValueError("Remove the conflicting tools/operations.py. Factory supplies the Commerce decision writer.")
        return entry
    tool = {"filename": path, "content": PAID_TOOLS, "installRequirements": []}
    return {**entry, "files": [*entry["files"], tool]}


def _field(kind: str, description: str, values: list[str] | None = None) -> dict:
    return {"type": kind, "description": description, **({"values": values} if values else {})}


REQUEST_FIELDS = {
    "schema_version": _field("literal", "Version of the cross-workflow business payload.", ["commerce.fulfillment_request.v1"]),
    "order_id": _field("str", "Exact canonical order identifier."),
    "order_updated_at": _field("str", "Exact version timestamp observed in the canonical order."),
    "source_event_id": _field("str", "Exact authenticated event envelope identifier, or page request identifier."),
    "total_amount": _field("int", "Canonical total in minor currency units."),
    "currency": _field("str", "Canonical currency."),
    "decision": _field("literal", "Review under the approved fulfillment amount policy.", ["approve", "review_required", "already_processed"]),
    "reason": _field("str", "Brief decision reason."),
}


TOOL_PREFIX = '''from __future__ import annotations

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

PAID_TOOLS = TOOL_PREFIX + '''async def load_record(context_variables=None):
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
    if (request["schema_version"] != "commerce.fulfillment_request.v1"
            or request["decision"] not in {"approve", "review_required", "already_processed"}
            or type(request["total_amount"]) is not int):
        raise ValueError("invalid_fulfillment_request")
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
