"""Reviewed Commerce output obligation through the production AgentGenerator boundary."""

from __future__ import annotations

import copy
from types import ModuleType
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.AgentGenerator.tools.commerce_decision import DECISION_BRIEF
from factory_app.workflows.AgentGenerator.tools.pattern_selection import (
    pattern_selection,
    selection_fingerprint,
)
from factory_app.workflows.AgentGenerator.tools.workflow_quality_gate import (
    materialize_bundle_entries,
    prepare_workflow_bundle_repair,
    run_workflow_bundle_quality_gate,
)
from mozaiksai.core.runtime.composition.module_executor import ModuleResult
from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
from tests.fixtures.commerce_workflows import (
    commerce_design_bundle,
    commerce_model_reply,
    commerce_workflow_fixture,
)
from tests.test_commerce_workflow_fixture import _Context


def _case():
    f = commerce_workflow_fixture("careful")
    ctx = _Context(design_surface_map=commerce_design_bundle()["surface_map"])
    response = pattern_selection(**f["pattern_selection"], context_variables=ctx)
    assert ctx.get("PatternSelection"), response
    ctx["workflow_plan_review"] = {"status": "approved", "selection_hash": selection_fingerprint(ctx["PatternSelection"])}
    ctx["workflow_bundle_results"] = f["workflow_bundle_results"]
    entries = f["bundle_entries"]
    producer = next(row for row in entries if row["workflow_name"] == "PaidOrderReview")
    return entries, producer, ctx


def _file(entry, filename):
    return next(f for f in entry["files"] if f["filename"] == filename)


def _compile(entries, ctx):
    return materialize_bundle_entries(entries, ctx["workflows_spec"], context_variables=ctx)


def _gate(entries, ctx):
    return run_workflow_bundle_quality_gate(bundle_entries=entries, context_variables=ctx)


@pytest.mark.parametrize("trigger", ["commerce.order.review", "commerce_workflows.order.review"])
def test_both_reviewed_triggers_require_the_writer(trigger):
    entries, producer, ctx = _case()
    surface = next(s for s in ctx["design_surface_map"]["surfaces"] if s["surface_id"] == "paid_order_review")
    surface["workflow_triggers"] = [trigger]
    assert _gate(entries, ctx)["passed"]
    tool = _file(producer, "tools/operations.py")
    line = '    context_variables.set("fulfillment_request", request)\n'
    assert line in tool["content"]
    tool["content"] = tool["content"].replace(line, "")
    gate = _gate(entries, ctx)
    assert not gate["passed"]
    assert any("Commerce decision writer" in e for e in gate["errors"])


@pytest.mark.parametrize("defect", ["missing", "wrong", "ambiguous"])
def test_commerce_handoff_requires_exact_producer_before_review_and_on_replay(defect):
    from factory_app.workflows.AgentGenerator.tools.pack_metadata import record_pack_metadata

    entries, _, ctx = _case()
    for workflows in (ctx["PatternSelection"]["workflows"], ctx["workflows_spec"]):
        if defect == "ambiguous":
            workflows[0]["design_surface_id"] = "paid_order_review"
        else:
            workflows[1]["design_surface_id"] = None if defect == "missing" else "listing_review"
    fresh = _Context(design_surface_map=ctx["design_surface_map"])
    result = pattern_selection(PatternSelection=ctx["PatternSelection"], context_variables=fresh)
    assert result["outcome"] == "invalid" and "design_surface_id" in result["error"]
    assert not fresh.get("PatternSelection")

    # A saved plan may predate the selection check. A matching fingerprint alone is insufficient.
    ctx["workflow_plan_review"]["selection_hash"] = selection_fingerprint(ctx["PatternSelection"])
    gate = _gate(entries, ctx)
    assert not gate["passed"] and any("design_surface_id" in e for e in gate["errors"])
    assert record_pack_metadata(context_variables=ctx)["outcome"] == "blocked"
    assert not ctx.get("workflow_registry")


def test_other_packs_can_use_the_same_context_key_without_a_commerce_writer():
    from factory_app.workflows.AgentGenerator.tools.commerce_decision import decision_workflows

    _, _, ctx = _case()
    for surface in ctx["design_surface_map"]["surfaces"]:
        surface["source_capability_packs"] = ["custom"]
    assert decision_workflows(ctx["workflows_spec"], ctx["design_surface_map"]) == {}


def test_only_reviewed_commerce_writer_is_supplied_once():
    entries, producer, ctx = _case()
    assert [w["name"] for w in ctx["workflows_spec"] if DECISION_BRIEF in w["initial_message"]] == ["PaidOrderReview"]
    implementation = _file(producer, "tools/operations.py")
    producer["files"].remove(implementation)
    before = copy.deepcopy(entries)
    result = _gate(entries, ctx)
    assert result["passed"], result["errors"]
    compiled = _compile(entries, ctx)
    assert entries == before and _compile(compiled, ctx) == compiled
    paid = next(e for e in compiled if e["workflow_name"] == "PaidOrderReview")
    assert _file(paid, "tools/operations.py") == implementation
    ctx["workflow_plan_review"]["status"] = "pending"
    assert not _gate(entries, ctx)["passed"]
    ctx["workflow_plan_review"]["status"] = "approved"
    ctx["workflows_spec"][1]["design_surface_id"] = "listing_review"
    assert not _gate(entries, ctx)["passed"]
    with pytest.raises(ValueError, match="design_surface_id"):
        _compile(entries, ctx)


@pytest.mark.parametrize("defect", ["missing", "noop", "manual", "schema", "writer", "failure", "limit", "untyped"])
def test_defect_repairs_only_the_producer(defect):
    entries, producer, ctx = _case()
    source = _file(producer, "tools/operations.py")
    if defect == "noop":
        source["content"] = source["content"].split("async def save_result(")[0] + (
            "async def save_result(context_variables=None):\n    return {'status': 'saved'}\n"
        )
    elif defect == "missing":
        producer["files"].remove(source)
        _file(producer, "tools.yaml")["content"] = "tools: []"
        producer["outcome_plans"] = []
    elif defect == "untyped":
        file = _file(producer, "agents.yaml")
        agents = yaml.safe_load(file["content"])
        agents["agents"][1]["structured_outputs_required"] = False
        file["content"] = yaml.safe_dump(agents)
    elif defect == "failure":
        producer["outcome_plans"][1]["routes"][1]["termination_reason"] = "workflow_complete"
    else:
        filename = {"manual": "tools", "schema": "structured_outputs"}.get(defect, "context_variables") + ".yaml"
        f = _file(producer, filename)
        doc = yaml.safe_load(f["content"])
        if defect == "manual":
            doc["tools"][1]["auto_tool_call"] = False
        elif defect == "schema":
            del doc["models"]["FulfillmentRequest"]["fields"]["order_updated_at"]
        elif defect == "writer":
            doc["definitions"]["fulfillment_request"]["writer_ids"] = ["caller_input"]
        else:
            del doc["definitions"]["fulfillment_limit_amount"]
        f["content"] = yaml.safe_dump(doc)
    gate = _gate(entries, ctx)
    assert not gate["passed"] and any("Commerce decision writer" in e for e in gate["errors"])
    repair = prepare_workflow_bundle_repair(quality_gate=gate, bundle_entries=entries, context_variables=ctx)
    assert repair["failed_workflows"] == ["PaidOrderReview"]


@pytest.mark.asyncio
@pytest.mark.parametrize("amount,expected", [(1000, "approve"), (1001, "review_required")])
async def test_generated_writer_rechecks_order_before_persisting(amount, expected):
    entries, producer, ctx = _case()
    producer["files"].remove(_file(producer, "tools/operations.py"))
    paid = next(e for e in _compile(entries, ctx) if e["workflow_name"] == "PaidOrderReview")
    tool = ModuleType("test_commerce_decision")
    exec(compile(_file(paid, "tools/operations.py")["content"], "operations.py", "exec"), tool.__dict__)
    order = {"order_id": "order-1", "payment": {"status": "paid"}, "status": "paid", "updated_at": "v1",
             "total_amount": amount, "currency": "USD"}
    slot = _Context(order_id="order-1", trigger_event_id="event-1", fulfillment_limit_amount=1000)
    dispatch = tool.dispatch_workflow_module_action = AsyncMock(return_value=ModuleResult(success=True, data={"order": order}))
    assert await tool.load_record(slot) == {"status": "ready"}
    reply = commerce_model_reply("PaidOrderReview", slot)
    for field, value in (("decision", "skip"), ("schema_version", "v2"), ("total_amount", True)):
        invalid = copy.deepcopy(reply)
        invalid["request"][field] = value
        with pytest.raises(ValueError, match="invalid_fulfillment_request"):
            await tool.save_result(StructuredOutputOverlay(slot, invalid))
    if expected == "review_required":
        tampered = copy.deepcopy(reply)
        tampered["request"]["decision"] = "approve"
        with pytest.raises(ValueError, match="fulfillment_amount_policy_failed"):
            await tool.save_result(StructuredOutputOverlay(slot, tampered))
    dispatch.return_value = ModuleResult(success=False, error="permission_denied")
    with pytest.raises(PermissionError):
        await tool.save_result(StructuredOutputOverlay(slot, reply))
    assert "fulfillment_request" not in slot and "payment_review" not in slot
    dispatch.return_value = ModuleResult(success=True, data={"order": order})
    assert await tool.save_result(StructuredOutputOverlay(slot, reply)) == {"status": "saved"}
    assert slot["fulfillment_request"]["decision"] == expected and slot["payment_review"] == reply
    assert all(call.args == ("commerce", "get_order", {"order_id": "order-1"}) for call in dispatch.await_args_list)


def _export_inputs(reviewed, failure, monkeypatch):
    from factory_app.workflows.DesignDocs.tools.save_design_doc import _experience_spec_to_yaml
    from mozaiksai.core.workflow.generator_support.design_access_policy import access_policy_sha256
    from mozaiksai.core.workflow.generator_support.module_role_grants import (
        verified_pack_authorization,
    )
    from tests.factory_export_fixture import draft_inputs, summary_record
    from tests.test_commerce_workflow_design_recipe import PACK, verify_pack_integrity

    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(PACK.parent))
    verified = verify_pack_integrity(PACK, "commerce")
    pin = {key: verified[key] for key in ("pack_id", "version", "digest")}
    data, = verified_pack_authorization({}, selection=[pin]).data_contracts
    records, inputs = draft_inputs()
    design = copy.deepcopy(records["draft-design_docs"].commit_metadata.metadata["summary_payload"])
    design["surface_map"] = reviewed["design_surface_map"]
    inputs["experience_spec_document"] = _experience_spec_to_yaml(design["experience_spec"], design["surface_map"])
    if failure != "no-review":
        policy = {
            "roles": [{"role_id": name, "label": name, "description": name} for name in ("operator", "shopper")],
            "grants": [{"role_id": "operator", "collection": "orders", "actions": ["get_order", "list_orders"]}],
        }
        if failure != "missing-summary":
            policy["grants"][0]["actions"].append("get_order_summary")
        if failure != "read-only":
            role = "shopper" if failure == "split" else "operator"
            policy["grants"].append({"role_id": role, "collection": "orders", "actions": ["update_order_status"]})
        if failure == "stale-pack":
            pin["digest"] = "sha256:" + "0" * 64
        design.update(data_contract=data, access_policy=policy)
        design["access_policy_review"].update(
            review_id="synthetic-review", pack_identities=[pin],
            policy_sha256=access_policy_sha256(policy, design["experience_spec"], pack_identities=[pin]),
        )
    records["draft-design_docs"] = summary_record("design_docs", design, user="other" if failure == "owner" else "owner")
    if failure == "missing":
        del inputs["design_docs_artifact_version_id"]
    store = AsyncMock()
    store.get_build_record.side_effect = lambda *, app_id, build_record_id: records[build_record_id]
    monkeypatch.setattr("mozaiksai.core.artifacts.get_artifact_store", lambda: store)
    return inputs, store


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "missing", "owner", "no-review", "stale-pack", "missing-summary", "read-only", "split"])
async def test_export_uses_only_reviewed_writer_and_keeps_listing_intact(tmp_path, monkeypatch, failure):
    import zipfile

    from factory_app.workflows.AgentGenerator.tools.pack_metadata import record_pack_metadata
    from tests.test_agentgenerator_generate_and_download_collection import (
        _Context as ExportContext,
    )
    from tests.test_agentgenerator_generate_and_download_collection import (
        generate_and_download_module as export,
    )

    entries, producer, reviewed = _case()
    tool = _file(producer, "tools/operations.py")
    producer["files"].remove(tool)
    inputs, store = _export_inputs(reviewed, failure, monkeypatch)
    ctx = ExportContext({**inputs, **reviewed, "structured_output": commerce_workflow_fixture("careful")["pack_metadata"],
                         "workflow_bundle_results": {e["workflow_name"]: e for e in entries},
                         "app_id": "host", "user_id": "owner", "chat_id": "test"})
    result = record_pack_metadata(ctx)
    assert result == {"outcome": "ready"}, result
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    for name in ("record_workflow_export", "record_workflow_artifacts"):
        monkeypatch.setattr(export, name, AsyncMock())
    store.create_build_record.return_value.id = "synthetic-version"
    monkeypatch.setattr(export, "use_ui_tool", AsyncMock(return_value={"status": "completed", "data": {}}))
    result = await export.generate_and_download(DownloadRequest={"confirmation_only": False}, context_variables=ctx)
    if failure:
        assert result["outcome"] == "blocked", result
        reason = {
            "missing": "pinned owner-reviewed design",
            "owner": "outside this build",
            "stale-pack": "Renew the DesignDocs review",
            "missing-summary": "commerce.get_order_summary",
        }.get(failure, "one operator role")
        assert reason in result["message"]
        export.use_ui_tool.assert_not_awaited()
        store.create_build_record.assert_not_awaited()
        assert not list(tmp_path.rglob("*.zip"))
        return
    assert result["outcome"] == "ready", result
    saved = next(call.kwargs for call in store.create_build_record.await_args_list
                 if call.kwargs["build_family"] == "workflow_bundle")
    assert saved["canonical_inputs_version"]["design_docs"] == "draft-design_docs"
    with zipfile.ZipFile(result["ui_files"][0]["path"]) as archive:
        for name in ("ListingReview", "PaidOrderReview"):
            expected = _file(entries[0], "tools/operations.py") if name == "ListingReview" else tool
            text = archive.read(f"{name}/tools/operations.py").decode("utf-8").replace("\r\n", "\n")
            assert text == expected["content"]
