from __future__ import annotations

import asyncio
import hashlib
import json
import zipfile
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi import HTTPException

from factory_app.app.modules.app_registry.backend.repo import AppRegistryRepo
from factory_app.app.modules.app_registry.backend.service import AppRegistryService
from factory_app.workflows._shared.platform import build_target
from factory_app.workflows.AppGenerator.tools.assemble_app_tasks import assemble_app_tasks
from mozaiksai.core.artifacts.models import BuildRecord, ChangeRequestDoc
from mozaiksai.core.auth import UserPrincipal
from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
from mozaiksai.core.session import launcher
from mozaiksai.core.session.model import RevisionEntry, SessionState, TriggerInput
from mozaiksai.core.session.persistence import SessionStateStore
from mozaiksai.core.session.router import SessionRouter
from mozaiksai.core.workflow.context.adapter import create_context_container
from mozaiksai.core.workflow.context.authority import (
    CALLER_INPUT_WRITER,
    TRANSITION_ROUTER_WRITER,
    ContextAuthorityError,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.execution import lifecycle
from mozaiksai.core.workflow.execution.network_graph import (
    compile_transition_rules_to_graph,
    resolve_next_agent,
)
from mozaiksai.core.workflow.pack.config import load_global_pack_graph
from mozaiksai.core.workflow.workflow_manager import workflow_manager
from mozaiksai.hosts import studio
from tests.test_session_launcher import (
    _ChatSessionPersistenceAdapter,
    _FakePersistence,
    _MemoryCollection,
)

ROOT = Path(__file__).resolve().parents[1]
BINDING = {"build_registry_id": "registry", "target_app_id": "target", "build_id": "repair_build", "phase": "refinement"}
REQUEST = "Repair the existing saved form bindings without changing approved scope."
FIND_UNMET_DEPENDENCY = SessionRouter._find_first_unmet_dependency


@pytest.fixture(autouse=True)
def account_profile_identity(monkeypatch):
    monkeypatch.setattr("mozaiksai.core.profile.identity.read_account_profile_identity", AsyncMock(return_value=None))


@pytest.fixture
def retry(monkeypatch):
    pm = _FakePersistence()
    pm.create_chat_session = _ChatSessionPersistenceAdapter(pm).create_chat_session

    async def server_fields(*, chat_id, fields, **_):
        pm._default._docs[chat_id].update(deepcopy(fields))

    pm.persist_server_owned_session_fields = server_fields
    source = {
        "_id": "failed", "app_id": "host", "user_id": "owner", "workflow_name": "AppGenerator", "status": 2,
        "run_build_binding": deepcopy(BINDING), "build_mode": "revision", "change_request_id": "change",
        "revision_id": "revision", "refinement_request": REQUEST,
        "trigger_meta": {"trigger_source": "refinement", "change_class": "patch", "build_record_id": "baseline",
                         "build_family": "app_bundle", "workflow_sequence": "app_revision", "journey_id": "app_revision"},
        "generated_files": {"bad.py": "failed output"}, "app_validation_status": "passed",
        "app_bundle_acceptance_status": "passed", "integration_tests_passed": True,
        "app_plan_attempts": 3, "artifact_version_id": "failed_partial_output",
    }
    pm._default._docs["failed"] = source
    pm._default._docs["idle"] = {**deepcopy(source), "_id": "idle", "status": 0, "build_mode": "initial"}
    records = _MemoryCollection()
    record = {"_id": "registry", "build_registry_id": "registry", "app_id": "target", "chat_app_id": "host",
              "owner_user_id": "owner", "active_chat_id": "idle", "current_build_run": {"build_id": "repair_build"}}
    records._docs["registry"] = record
    repo = AppRegistryRepo(pm)
    monkeypatch.setattr(repo, "_collection", AsyncMock(return_value=records))
    monkeypatch.setattr(repo, "ensure_indexes", AsyncMock())
    service = AppRegistryService(repo)
    monkeypatch.setattr(service, "begin_refinement_run", AsyncMock(side_effect=AssertionError("Retry must not allocate a build")))
    monkeypatch.setattr(studio, "_get_app_registry_service", lambda: service)
    monkeypatch.setattr(build_target, "AppRegistryService", lambda: service)
    monkeypatch.setattr(launcher, "_PERSISTENCE_MANAGER", pm)
    hooks = PlatformHookRegistry()
    hooks.register_bundle({"chat_session_fields": build_target.bind_factory_session}, source="test")
    monkeypatch.setattr(launcher, "get_platform_hooks", lambda: hooks)
    monkeypatch.setattr(launcher, "apply_launch_context_provider", AsyncMock(side_effect=lambda **kwargs: kwargs["context_variables"]))
    router = SessionRouter(persistence=pm)
    monkeypatch.setattr(SessionRouter, "_find_first_unmet_dependency", AsyncMock(return_value=None))
    monkeypatch.setattr(studio, "get_session_router", lambda: router)
    monkeypatch.setattr(studio, "get_orchestration_control_harness", lambda: SimpleNamespace())

    def config(name):
        directory = ROOT / "factory_app/workflows" / name
        return {key: yaml.safe_load((directory / f"{key}.yaml").read_text(encoding="utf-8"))
                for key in ("context_variables", "transition_graph")}

    monkeypatch.setattr(workflow_manager, "get_config", config)
    baseline = BuildRecord(
        _id="baseline", app_id="target", build_family="app_bundle", build_key="app_bundle",
        version_number=1, lineage_root_id="baseline", lifecycle_status="stale",
        commit_metadata={"author_user_id": "owner", "metadata": {
            **BINDING, "build_id": "approved_build", "workspace_dir": "/saved/approved/app",
        }},
    )
    change = ChangeRequestDoc(
        _id="change", app_id="target", created_by_user_id="owner", build_family="app_bundle", build_key="app_bundle",
        build_record_id="baseline", raw_user_request=REQUEST, classification="patch",
        refinement_request={"build_family": "app_bundle", "build_key": "app_bundle", "build_record_id": "baseline",
                            "raw_user_request": REQUEST, "app_id": "host", "target_app_id": "target", "user_id": "owner",
                            "source_surface": "app_workbench", "extra": {"bundle_path": "/stale/client/path"}},
        change_intent={"change_class": "patch", "source": "llm", "rationale": "Repair only."},
        impact_set={"workflow_sequence": "app_revision", "affected_workflows": ["AppGenerator"]},
        router_decision={"workflow_id": "AppGenerator", "workflow_sequence": "app_revision", "execution_mode": "workflow"},
    )
    store = SimpleNamespace(get_build_record=AsyncMock(return_value=baseline), get_change_request=AsyncMock(return_value=change))
    monkeypatch.setattr(studio, "get_artifact_store", lambda: store)
    principal = UserPrincipal(user_id="owner", app_id="host", email=None, name=None, roles=[],
                              scopes=["access_as_user"], raw_claims={}, provider="jwt")
    return SimpleNamespace(pm=pm, source=source, record=record, store=store, change=change, baseline=baseline,
                           principal=principal, service=service, hooks=hooks, config=config)


async def launch(retry, **changes):
    body = studio.WorkflowTriggerRequest(**{
        "workflow_id": "AppGenerator", "app_id": "host", "user_id": retry.principal.user_id,
        "trigger_source": "manual", "source_chat_id": "failed", "retry_failed": True, **changes,
    })
    return await studio.trigger_workflow(body, retry.principal)


@pytest.fixture
async def downstream(retry, monkeypatch):
    """A failed stage following two completed, artifact-producing stages."""
    coll = retry.pm._default
    create_session = retry.pm.create_chat_session

    async def create_with_parent(*args, journey_parent_chat_id=None, **kwargs):
        if kwargs["chat_id"] in coll._docs:
            assert coll._docs[kwargs["chat_id"]]["journey_parent_chat_id"] == journey_parent_chat_id
            return
        await create_session(*args, **kwargs)
        if journey_parent_chat_id is not None:
            coll._docs[kwargs["chat_id"]]["journey_parent_chat_id"] = journey_parent_chat_id

    monkeypatch.setattr(retry.pm, "create_chat_session", create_with_parent)
    journey = "design_revision"
    state_store = SessionStateStore(retry.pm)
    state = SessionState(session_id=state_store.session_id_for_scope("host", "owner", "target"), app_id="host",
                         user_id="owner", target_app_id="target", journey_instance_id="journey", journey_key=journey,
                         journey_registry_digest=load_global_pack_graph().registry_digest(),
                         journey_total_steps=5, current_chat_id="design", current_workflow_id="DesignDocs",
                         active_change_request_id="change", active_revision_id="revision")
    await state_store.upsert(state)
    state_coll = await state_store._coll()
    update_state = state_coll.update_one

    async def conditional_state_update(query, update, upsert=False):
        if not upsert and not any(state_coll._matches(row, query) for row in state_coll._docs.values()):
            return
        await update_state(query, update, upsert=upsert)

    monkeypatch.setattr(state_coll, "update_one", conditional_state_update)
    binding = {**BINDING, "refinement_model": "openai"}
    retry.change.refinement_request.refinement_model = "openai"
    retry.change.router_decision.update(workflow_id="DesignDocs", workflow_sequence=journey)
    retry.change.impact_set.workflow_sequence = journey
    now = datetime.now(UTC)
    shared = {"run_build_binding": binding, "journey_instance_id": "journey", "journey_key": journey,
              "journey_total_steps": 5, "session_router_session_id": state.session_id, "artifact_version_id": "baseline"}
    root_meta = {**retry.source["trigger_meta"], "journey_id": journey, "workflow_sequence": journey,
                 "requested_workflow_id": "DesignDocs", "resolved_workflow_id": "DesignDocs", "rerouted_by_dependency": False}
    design = {**retry.source, **shared, "_id": "design", "workflow_name": "DesignDocs", "status": 1, "journey_position": 0,
              "trigger_meta": root_meta, "created_at": now, "completed_at": now + timedelta(seconds=1)}
    subscription = {**design, "_id": "subscription", "workflow_name": "SubscriptionContractDesigner",
                    "created_at": now + timedelta(seconds=2), "completed_at": now + timedelta(seconds=3),
                    "journey_position": 1, "trigger_meta": {"trigger_source": "run_complete"},
                    "subscription_contract": {"plans": []}}
    retry.source.update(**shared, workflow_name="AgentGenerator", journey_position=2,
                        trigger_meta={"trigger_source": "run_complete"}, created_at=now + timedelta(seconds=4),
                        workflow_plan_review={"status": "approved"}, workflow_result_grant={"foreign": True})
    coll._docs.update(design=design, subscription=subscription, earlier={**design, "_id": "earlier", "status": 2})
    def find(query):
        matches = [dict(x) for x in coll._docs.values() if coll._matches(x, query)]
        return SimpleNamespace(limit=lambda n: SimpleNamespace(to_list=AsyncMock(return_value=matches[:n])))

    monkeypatch.setattr(coll, "find", find, raising=False)
    outputs = {}
    for pred, family in ((design, "design_docs"), (subscription, "subscription_contract")):
        summary = deepcopy(pred.get(family, {}))
        raw = json.dumps(summary, sort_keys=True, separators=(",", ":")).encode("utf-8")
        outputs[pred["_id"]] = [BuildRecord(
            _id=f"{family}_v1", app_id="target", build_family=family, build_key=family, version_number=1,
            lineage_root_id=family, source_chat_id=pred["_id"], source_workflow=pred["workflow_name"],
            canonical_inputs_version={"design_docs": "design_docs_v1"} if family == "subscription_contract" else {},
            validation_status="skipped", created_at=pred["completed_at"],
            files_manifest=[{"path": f"{family}.json", "content_type": "application/json",
                             "size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}],
            commit_metadata={"author_user_id": "owner", "source_chat_id": pred["_id"], "source_workflow": pred["workflow_name"],
                             "metadata": {"summary_payload": summary, "summary_format": "json"}},
        )]
    retry.store.list_build_records = AsyncMock(side_effect=lambda **args: outputs.get(args["source_chat_id"], []))
    design_check = AsyncMock()
    monkeypatch.setattr("factory_app.workflows.DesignDocs.tools.save_design_doc.verify_design_projections", design_check, raising=False)
    current = retry.record["current_build_run"]
    current.update(active_chat_id="failed", active_workflow_id="AgentGenerator", workflow_sequence=journey,
                   phase="refinement", status="needs_revision")
    retry.record.update(active_chat_id="failed", active_workflow_id="AgentGenerator", lifecycle_state="needs_revision")

    async def cas(**args):
        assert args["expected_build_id"] == current["build_id"]
        if (args["expected_active_chat_id"] != retry.record["active_chat_id"]
                or args["expected_lifecycle_state"] != retry.record["lifecycle_state"]):
            return {"success": False}
        retry.record.update(active_chat_id=args["active_chat_id"], lifecycle_state=args["status"])
        current.update(active_chat_id=args["active_chat_id"], status=args["status"])
        return {"success": True}

    monkeypatch.setattr(retry.service, "update_build_status", AsyncMock(side_effect=cas))
    retry.outputs = outputs
    retry.design_check = design_check
    retry.state = state_coll._docs[state.session_id]
    return retry


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_edges", [False, True])
async def test_downstream_retry_reviews_fresh_plan_from_verified_build(downstream, parent_edges):
    r = downstream
    if parent_edges:
        r.source["journey_parent_chat_id"] = "subscription"
        r.pm._default._docs["subscription"]["journey_parent_chat_id"] = "design"
    result = await launch(r, workflow_id="AgentGenerator")
    fresh = r.pm._default._docs[result["chat_id"]]
    assert r.record["active_chat_id"] == result["chat_id"]
    assert fresh["run_build_binding"] == r.source["run_build_binding"]
    assert fresh["artifact_version_id"] == "baseline" and fresh["change_request_id"] == "change"
    assert fresh["journey_position"] == 2 and fresh["journey_instance_id"] == "journey"
    assert fresh["trigger_meta"]["retry_of_chat_id"] == "failed"
    assert fresh["journey_parent_chat_id"] == "subscription"
    assert fresh["subscription_contract"] == {"plans": []}
    r.design_check.assert_awaited_once_with(r.outputs["design"][0], user_id="owner", build_id="repair_build")
    assert not {"workflow_plan_review", "workflow_result_grant", "generated_files"} & fresh.keys()
    again = await launch(r, workflow_id="AgentGenerator")
    assert again == result


@pytest.mark.parametrize("interruption", ["claimed", "inserted", "cursor_bound", "published"])
async def test_same_request_finishes_an_interrupted_downstream_publication(downstream, monkeypatch, interruption):
    r = downstream

    class ProcessStopped(BaseException):
        pass

    async def stop(*args, **kwargs):
        raise ProcessStopped()

    with monkeypatch.context() as stopped:
        if interruption == "claimed":
            stopped.setattr(studio, "prepare_routed_workflow_launch", stop)
        elif interruption == "inserted":
            stopped.setattr(r.pm, "persist_server_owned_session_fields", stop)
        elif interruption == "cursor_bound":
            stopped.setattr(SessionRouter, "_persist_chat_journey_metadata", stop)
        else:
            publish = studio.launch_prepared_workflow

            async def stop_after_publish(*args, **kwargs):
                await publish(*args, **kwargs)
                raise ProcessStopped()

            stopped.setattr(studio, "launch_prepared_workflow", stop_after_publish)
        with pytest.raises(ProcessStopped):
            await launch(r, workflow_id="AgentGenerator")
    chat = r.record["active_chat_id"]
    docs = r.pm._default._docs
    assert r.record["lifecycle_state"] == "building" and chat != "failed"
    if interruption == "claimed":
        assert chat not in docs
    else:
        assert docs[chat]["journey_parent_chat_id"] == "subscription"
    if interruption == "published":
        monkeypatch.setattr(studio, "prepare_routed_workflow_launch", AsyncMock(side_effect=AssertionError("published chat rerouted")))
    first, second = await asyncio.gather(*(launch(r, workflow_id="AgentGenerator") for _ in range(2)))
    assert first == second and first["chat_id"] == chat
    assert [d["_id"] for d in docs.values() if d.get("trigger_meta", {}).get("retry_of_chat_id") == "failed"] == [chat]
    assert docs[chat]["run_build_binding"] == r.source["run_build_binding"]
    assert docs[chat]["journey_parent_chat_id"] == "subscription" and docs[chat]["journey_position"] == 2


def configure_failed_app_stage(r, tmp_path, empty):
    from factory_app.workflows.AgentGenerator.tools.pattern_selection import selection_fingerprint

    selection = {"workflows": [] if empty else [{"name": "RecordAssistant"}], "pack_name": "RecordAssistant"}
    review = {"status": "approved", "review_id": "owner-review", "selection_hash": selection_fingerprint(selection)}
    parent = {**deepcopy(r.source), "_id": "generator", "status": 1, "journey_parent_chat_id": "subscription",
              "completed_at": r.source["created_at"] + timedelta(seconds=1), "artifact_version_id": "workflow-v2",
              "workflow_plan_review": review, "PatternSelection": selection, "workflow_review_outcome": "approved",
              "workflow_bundle_export_outcome": "ready", "workflow_bundle_validation_status": "passed"}
    r.pm._default._docs[parent["_id"]] = parent
    r.source.update(workflow_name="AppGenerator", journey_position=3, journey_parent_chat_id="generator",
                    created_at=parent["completed_at"] + timedelta(seconds=1), artifact_version_id="workflow-v2",
                    revision_source_artifact_version_id="baseline", workflow_bundle_artifact_version_id="workflow-v2",
                    refinement_request_meta={"build_record_id": "baseline", "build_family": "app_bundle"})
    r.record["current_build_run"]["active_workflow_id"] = r.record["active_workflow_id"] = "AppGenerator"
    archive = tmp_path / "RecordAssistant.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("RecordAssistant/orchestrator.yaml", "workflow_name: RecordAssistant\n")
    raw = archive.read_bytes()
    record = BuildRecord(
        _id="workflow-v2", app_id="target", build_family="workflow_bundle", build_key="RecordAssistant", version_number=2,
        lineage_root_id="workflow-v1", source_chat_id="generator", source_workflow="AgentGenerator", created_at=parent["completed_at"],
        canonical_inputs_version={"design_docs": "design_docs_v1", "subscription_contract": "subscription_contract_v1"},
        files_manifest=[{"path": "RecordAssistant/RecordAssistant.zip", "content_type": "application/zip",
                         "size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}],
        commit_metadata={"author_user_id": "owner", "source_chat_id": "generator", "source_workflow": "AgentGenerator",
                         "metadata": {**parent["run_build_binding"], "artifact_path": str(archive), "workflow_plan_review": deepcopy(review),
                                      "workflow_integration_metadata": {"workflows": [{"workflow_name": "RecordAssistant",
                                                                                     "capability_id": "record-assistant"}]}}},
    )
    r.outputs["generator"] = [record]
    return parent, record, archive


@pytest.mark.parametrize(("empty", "fault"), [
    *((False, fault) for fault in (None, "app_source", "workflow_pin", "input_version", "review",
                                    "catalog_differs", "archive", "wrong_build")),
    *((True, fault) for fault in (None, "input_version", "review", "wrong_build", "unapproved",
                                   "review_outcome", "executed", "file", "path", "registry", "catalog", "name", "wrong_catalog_source")),
])
async def test_app_stage_retry_requires_its_reviewed_export_and_distinct_app_source(downstream, tmp_path, empty, fault):
    r = downstream
    parent, record, archive = configure_failed_app_stage(r, tmp_path, empty)
    meta = record.commit_metadata.metadata
    if empty:
        parent.update(workflow_review_outcome="no_workflows", workflow_bundle_export_outcome="blocked", workflow_bundle_validation_status=None)
        if fault != "file":
            record.files_manifest = []
        meta.update(artifact_path=None, workflow_registry=None, workflow_registry_sha256=None,
                    workflow_integration_metadata={"bundle_name": "RecordAssistant", "workflows": [], "primary_workflow": None})
        archive.unlink()
    if fault == "app_source":
        r.source["refinement_request_meta"]["build_record_id"] = "other-app-version"
    elif fault == "workflow_pin":
        r.source["artifact_version_id"] = "other-workflow"
    elif fault == "input_version":
        record.canonical_inputs_version["design_docs"] = "unrelated-current-design"
    elif fault == "review":
        parent["PatternSelection"] = {"workflows": [{"name": "Other"}]}
    elif fault == "catalog_differs":
        record.commit_metadata.metadata["workflow_integration_metadata"]["workflows"][0]["workflow_name"] = "Other"
    elif fault == "archive":
        archive.write_bytes(b"changed")
    elif fault == "wrong_build":
        record.commit_metadata.metadata["build_id"] = "other-build"
    elif fault == "unapproved":
        parent["workflow_plan_review"]["status"] = meta["workflow_plan_review"]["status"] = "not_required"
    elif fault == "review_outcome":
        parent["workflow_review_outcome"] = "approved"
    elif fault == "executed":
        parent["workflow_bundle_validation_status"] = "failed"
    elif fault == "path":
        meta["artifact_path"] = str(archive)
    elif fault == "registry":
        meta["workflow_registry"] = {"workflows": []}
    elif fault == "catalog":
        meta["workflow_integration_metadata"] = {"workflows": [{"workflow_name": "Unreviewed"}]}
    elif fault == "name":
        meta["workflow_integration_metadata"]["bundle_name"] = "AnotherPack"
    elif fault == "wrong_catalog_source":
        meta["workflow_integration_metadata"]["source_artifact_version_id"] = "another-record"
    if fault:
        with pytest.raises(HTTPException) as exc:
            await launch(r, workflow_id="AppGenerator")
        assert exc.value.status_code == 400
        r.service.update_build_status.assert_not_called()
        return
    result = await launch(r, workflow_id="AppGenerator")
    fresh = r.pm._default._docs[result["chat_id"]]
    assert fresh["journey_parent_chat_id"] == parent["_id"]
    assert fresh["artifact_version_id"] == record.id
    assert fresh["refinement_request_meta"]["build_record_id"] == fresh["trigger_meta"]["build_record_id"] == "baseline"
    assert fresh["subscription_contract_artifact_version_id"] == "subscription_contract_v1"
    assert fresh["design_docs_artifact_version_id"] == "design_docs_v1"
    assert "workflow_result_grant" not in fresh and "generated_files" not in fresh
    assert await launch(r, workflow_id="AppGenerator") == result
    # An old, published destination was not issued plan reuse. An upgrade must
    # return the same chat even if its source would now offer an admitted plan.
    marker = studio.RetryPlanSource(chat_id="older", plan_sha256="a" * 64, dispatch_sha256="b" * 64)
    with patch.object(studio, "_select_retry_plan", AsyncMock(return_value=marker)):
        assert await launch(r, workflow_id="AppGenerator") == result
    assert "retry_plan_source" not in fresh


@pytest.mark.parametrize("fault", [None, "upstream_workflow", "source_app", "other_prior", "prior_pins", "prior_parent", "late_prior"])
async def test_retry_before_hydration_verifies_the_minted_edge_and_original_pins(downstream, tmp_path, fault):
    r = downstream
    configure_failed_app_stage(r, tmp_path, empty=False)
    first = await launch(r, workflow_id="AppGenerator")
    child = r.pm._default._docs[first["chat_id"]]
    r.source["failed_at"] = r.source["created_at"] + timedelta(seconds=1)
    child.update(status=2, created_at=r.source["failed_at"] + timedelta(seconds=1))
    child["failed_at"] = child["created_at"] + timedelta(seconds=1)
    assert "revision_source_artifact_version_id" not in child and "workflow_bundle_artifact_version_id" not in child
    r.record["lifecycle_state"] = r.record["current_build_run"]["status"] = "needs_revision"
    if fault == "upstream_workflow":
        child["workflow_bundle_artifact_version_id"] = "another-workflow"
    elif fault == "source_app":
        child["revision_source_artifact_version_id"] = None
    elif fault == "other_prior":
        child["trigger_meta"]["retry_of_chat_id"] = "unrelated-failure"
    elif fault == "prior_pins":
        del r.source["revision_source_artifact_version_id"]
    elif fault == "prior_parent":
        r.source["journey_parent_chat_id"] = "another-parent"
    elif fault == "late_prior":
        r.source["failed_at"] = child["created_at"] + timedelta(seconds=1)
    r.service.update_build_status.reset_mock()
    if fault:
        with pytest.raises(HTTPException) as exc:
            await launch(r, workflow_id="AppGenerator", source_chat_id=first["chat_id"])
        assert exc.value.status_code == 400
        r.service.update_build_status.assert_not_called()
        return
    result = await launch(r, workflow_id="AppGenerator", source_chat_id=first["chat_id"])
    next_attempt = r.pm._default._docs[result["chat_id"]]
    assert next_attempt["trigger_meta"]["retry_of_chat_id"] == first["chat_id"]
    assert next_attempt["refinement_request_meta"]["build_record_id"] == "baseline"
    assert next_attempt["artifact_version_id"] == "workflow-v2"
    assert next_attempt["journey_parent_chat_id"] == "generator"


@pytest.mark.parametrize("fault", [None, "wrong_parent", "conflicting_pin", "late_failure", "other_owner"])
async def test_consecutive_pre_hydration_retries_require_the_same_pinned_ancestor(downstream, tmp_path, fault):
    r = downstream
    configure_failed_app_stage(r, tmp_path, empty=False)
    previous = r.source
    early = []
    for _ in range(2):
        retry = await launch(r, workflow_id="AppGenerator", source_chat_id=previous["_id"])
        child = r.pm._default._docs[retry["chat_id"]]
        previous["failed_at"] = previous["created_at"] + timedelta(seconds=1)
        child.update(status=2, created_at=previous["failed_at"] + timedelta(seconds=1))
        child["failed_at"] = child["created_at"] + timedelta(seconds=1)
        assert "revision_source_artifact_version_id" not in child and "workflow_bundle_artifact_version_id" not in child
        r.record["lifecycle_state"] = r.record["current_build_run"]["status"] = "needs_revision"
        early.append(child)
        previous = child
    if fault == "wrong_parent":
        early[0]["trigger_meta"]["retry_of_chat_id"] = "unrelated"
    elif fault == "conflicting_pin":
        early[0]["workflow_bundle_artifact_version_id"] = "unrelated"
    elif fault == "late_failure":
        early[0]["failed_at"] = early[1]["created_at"] + timedelta(seconds=1)
    elif fault == "other_owner":
        r.source["user_id"] = "someone-else"
    if fault:
        r.service.update_build_status.reset_mock()
        with pytest.raises(HTTPException) as exc:
            await launch(r, workflow_id="AppGenerator", source_chat_id=previous["_id"])
        assert exc.value.status_code == 400
        r.service.update_build_status.assert_not_called()
        return
    next_retry = await launch(r, workflow_id="AppGenerator", source_chat_id=previous["_id"])
    next_chat = r.pm._default._docs[next_retry["chat_id"]]
    assert next_chat["artifact_version_id"] == "workflow-v2"
    assert next_chat["refinement_request_meta"]["build_record_id"] == "baseline"
    assert next_chat["journey_parent_chat_id"] == "generator"


async def test_inserted_retry_remains_recoverable_after_a_transient_binding_error(downstream, monkeypatch):
    r = downstream
    with monkeypatch.context() as unavailable:
        unavailable.setattr(r.pm, "persist_server_owned_session_fields", AsyncMock(side_effect=OSError("write interrupted")))
        with pytest.raises(OSError, match="write interrupted"):
            await launch(r, workflow_id="AgentGenerator")
    chat = r.record["active_chat_id"]
    assert r.record["lifecycle_state"] == "building" and chat in r.pm._default._docs
    result = await launch(r, workflow_id="AgentGenerator")
    assert result["chat_id"] == chat and r.pm._default._docs[chat]["run_build_binding"] == r.source["run_build_binding"]


@pytest.mark.parametrize("field,value", [
    ("user_id", "another"), ("app_id", "other"), ("journey_parent_chat_id", "other"),
    ("run_build_binding", {**BINDING, "refinement_model": "gemini"}), ("workflow_run_model", "gemini"),
    ("workflow_model", "gemini"), ("workflow_result_grant", {"unexpected": True}),
    ("status", 1), ("status", 2), ("change_request_id", "other"), ("journey_instance_id", "other"),
])
async def test_recovery_refuses_to_adopt_a_different_or_terminal_session(downstream, field, value):
    r = downstream
    result = await launch(r, workflow_id="AgentGenerator")
    child = r.pm._default._docs[result["chat_id"]]
    child[field] = value
    before = deepcopy(child)
    r.service.update_build_status.reset_mock()
    with pytest.raises(HTTPException, match="does not match this stage") as error:
        await launch(r, workflow_id="AgentGenerator")
    assert error.value.status_code == 409
    assert child == before
    r.service.update_build_status.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["parent_edge", "missing", "duplicate", "later", "other_provider", "root_scope",
                                    "stage_position", "stage_journey", "output_owner", "output_missing", "output_payload",
                                    "subscription_old_design", "subscription_missing_design",
                                    "request_model", "input_stage", "registration", "revision", "unrelated_manual"])
async def test_downstream_retry_rejects_unproven_stage_before_publication(downstream, fault):
    r = downstream
    docs = r.pm._default._docs
    parent = docs["subscription"]
    if fault == "parent_edge":
        r.source["journey_parent_chat_id"] = "other_parent"
    elif fault == "missing":
        parent["status"] = 2
    elif fault == "duplicate":
        docs["duplicate"] = {**parent, "_id": "duplicate"}
    elif fault == "later":
        parent["completed_at"] = r.source["created_at"] + timedelta(seconds=1)
    elif fault == "other_provider":
        parent["run_build_binding"] = {**BINDING, "refinement_model": "gemini"}
    elif fault == "root_scope":
        docs["design"]["trigger_meta"]["build_record_id"] = "other"
    elif fault == "stage_position":
        r.source["journey_position"] = 1
    elif fault == "stage_journey":
        r.source["journey_instance_id"] = "another"
    elif fault == "output_owner":
        r.outputs["subscription"][0].commit_metadata.author_user_id = "another"
    elif fault == "output_missing":
        r.outputs["design"] = []
    elif fault == "output_payload":
        parent["subscription_contract"] = {"plans": ["unapproved"]}
    elif fault == "subscription_old_design":
        r.outputs["subscription"][0].canonical_inputs_version["design_docs"] = "original-design"
    elif fault == "subscription_missing_design":
        r.outputs["subscription"][0].canonical_inputs_version.clear()
    elif fault == "request_model":
        r.change.refinement_request.refinement_model = "gemini"
    elif fault == "input_stage":
        r.change.router_decision["workflow_id"] = "AppGenerator"
    elif fault == "registration":
        r.record["current_build_run"]["active_chat_id"] = "other"
    elif fault == "revision":
        parent["revision_id"] = "another"
    elif fault == "unrelated_manual":
        r.source["trigger_meta"] = {"trigger_source": "manual", "retry_of_chat_id": "another"}
    before = deepcopy(docs)
    with pytest.raises(HTTPException) as error:
        await launch(r, workflow_id="AgentGenerator")
    assert error.value.status_code == 400
    assert docs == before
    r.service.update_build_status.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "other_revision", "other_change", "other_stage", "ambiguous_terminal",
                                    "cancelled", "stale_plan", "missing_parent", "new_decision", "superseded_baseline"])
async def test_retry_after_real_failure_cleanup_requires_the_last_reviewed_export(downstream, fault):
    from factory_app.workflows.AgentGenerator.tools.pattern_selection import selection_fingerprint

    r = downstream
    router = studio.get_session_router().for_target("target")
    store = SessionStateStore(r.pm)
    state = await store.load(app_id="host", user_id="owner", target_app_id="target")
    state.current_chat_id = "failed"
    state.current_workflow_id = "AgentGenerator"
    state.journey_position = 2
    state.artifact_version_refs = {"app_bundle": "baseline"}
    state.revision_history = [RevisionEntry(revision_id="revision", change_request_id="change", scope="patch",
                                            origin_workflow="DesignDocs", target_workflow="DesignDocs")]
    await store.upsert(state)
    await router.fail_active_revision(app_id="host", user_id="owner", workflow_id="AgentGenerator")
    selection = {"workflows": [{"name": "TitleAssistant"}]}
    r.source.update(
        journey_parent_chat_id="subscription", workflow_review_outcome="approved", PatternSelection=selection,
        workflow_plan_review={"status": "approved", "selection_hash": selection_fingerprint(selection)},
        workflow_bundle_validation_status="failed", workflow_bundle_validation_errors=["invalid generated bundle"],
        workflow_bundle_export_outcome="blocked", workflow_bundle_repair_result={
            "status": "blocked", "reason": "workflow_bundle_repair_attempts_exhausted", "repairable": False,
            "attempt": 2, "max_attempts": 2},
    )
    row = (await store._coll())._docs[state.session_id]
    assert row["sequence_status"] == "stale" and row["active_revision_id"] is None
    if fault == "other_revision":
        row["revision_history"][-1]["revision_id"] = "another"
    elif fault == "other_change":
        row["revision_history"][-1]["change_request_id"] = "another"
    elif fault == "other_stage":
        row["current_chat_id"] = "another"
    elif fault == "ambiguous_terminal":
        r.source["workflow_bundle_repair_result"] = {}
    elif fault == "cancelled":
        r.source["workflow_review_outcome"] = "cancelled"
    elif fault == "stale_plan":
        r.source["PatternSelection"] = {"workflows": ["changed"]}
    elif fault == "missing_parent":
        del r.source["journey_parent_chat_id"]
    elif fault == "new_decision":
        row["pending_transition_id"] = "new-transition"
    elif fault == "superseded_baseline":
        row["artifact_version_refs"]["app_bundle"] = "new-baseline"
    if fault is not None:
        with pytest.raises(HTTPException, match="does not belong to the active refinement"):
            await launch(r, workflow_id="AgentGenerator")
        r.service.update_build_status.assert_not_called()
        return
    result = await launch(r, workflow_id="AgentGenerator")
    fresh = r.pm._default._docs[result["chat_id"]]
    assert fresh["journey_parent_chat_id"] == "subscription" and fresh["revision_id"] == "revision"
    assert not {"workflow_plan_review", "PatternSelection", "workflow_bundle_repair_result"} & fresh.keys()
    snapshot = await router.get_session_snapshot(app_id="host", user_id="owner")
    assert snapshot["active_revision_id"] == "revision" and snapshot["active_change_request_id"] == "change"


@pytest.mark.asyncio
async def test_downstream_retry_lost_claim_publishes_no_chat(downstream, monkeypatch):
    r = downstream
    monkeypatch.setattr(r.service, "update_build_status", AsyncMock(return_value={"success": False}))
    prepare = AsyncMock(side_effect=AssertionError("A losing retry cannot touch the router cursor"))
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", prepare)
    before = set(r.pm._default._docs)
    with pytest.raises(HTTPException) as error:
        await launch(r, workflow_id="AgentGenerator")
    assert error.value.status_code == 409
    assert set(r.pm._default._docs) == before
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_downstream_retry_failed_launch_releases_only_its_own_claim(downstream, monkeypatch):
    r = downstream
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", AsyncMock(side_effect=ValueError("route changed")))
    with pytest.raises(HTTPException, match="route changed"):
        await launch(r, workflow_id="AgentGenerator")
    acquire, restore = (c.kwargs for c in r.service.update_build_status.await_args_list)
    assert acquire["active_chat_id"] == restore["expected_active_chat_id"]
    assert restore["active_chat_id"] == r.record["active_chat_id"] == "failed"
    assert r.record["lifecycle_state"] == "needs_revision"
    assert r.state["current_chat_id"] == "design"
    assert acquire["active_chat_id"] not in r.pm._default._docs


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [False, True])
async def test_downstream_retry_restores_only_partially_published_cursor(downstream, monkeypatch, moved):
    r = downstream
    async def fail_after_bind(prepared, **_):
        coll = await SessionStateStore(r.pm)._coll()
        state = coll._docs[r.state["_id"]]
        state.update(current_chat_id="newer" if moved else prepared.chat_id, current_workflow_id="AgentGenerator")
        raise ValueError("session publication failed")

    monkeypatch.setattr(studio, "launch_prepared_workflow", fail_after_bind)
    monkeypatch.setattr(r.pm, "mark_chat_failed", AsyncMock(), raising=False)
    with pytest.raises(HTTPException, match="session publication failed"):
        await launch(r, workflow_id="AgentGenerator")
    restored = await studio.get_session_router().for_target("target").get_session_snapshot(app_id="host", user_id="owner")
    assert restored["current_chat_id"] == ("newer" if moved else "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(("intent", "workflow"), [
    ("visual_redesign", "ThemeCapture"), ("new_logo", "BrandAssetGeneratorWorkflow"),
])
async def test_brand_workflow_retry_reopens_pinned_current_build_without_invalidating(retry, monkeypatch, intent, workflow):
    from mozaiksai.core.artifacts import ArtifactLifecycleStatus, ChangeClassification

    policy = yaml.safe_load((ROOT / "factory_app/refinement_harness/config/harness.yaml").read_text(encoding="utf-8"))
    app_routes = next(artifact for artifact in policy["routing"]["artifacts"] if artifact["build_family"] == "app_bundle")
    journey = app_routes["branding_routes"][intent]["workflow_sequence"]
    retry.source["workflow_name"] = workflow
    retry.source["trigger_meta"].update(workflow_sequence=journey, journey_id=journey, change_class="design")
    retry.change.classification = retry.change.change_intent.change_class = ChangeClassification.DESIGN
    retry.change.change_intent.branding_intent = intent
    retry.change.impact_set.workflow_sequence = journey
    retry.change.impact_set.affected_workflows = [workflow]
    retry.change.router_decision.update(workflow_id=workflow, workflow_sequence=journey)
    retry.baseline.lifecycle_status = ArtifactLifecycleStatus.CURRENT
    before = retry.baseline.model_dump(mode="json")
    theme = {"colors": {"primary": {"main": "#336699"}}}
    monkeypatch.setattr(studio, "_saved_parent_theme", AsyncMock(return_value=theme))
    invalidate = AsyncMock()
    monkeypatch.setattr(studio, "_persist_trigger_invalidation", invalidate)

    result = await launch(retry, workflow_id=workflow)
    fresh = retry.pm._default._docs[result["chat_id"]]
    assert result["journey_id"] == journey
    assert fresh["artifact_version_id"] == retry.baseline.id
    assert fresh["parent_theme_config"] == theme
    assert retry.baseline.model_dump(mode="json") == before
    invalidate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_evidence_workflow_retry_rechecks_saved_approval(retry, monkeypatch, revoked):
    from fastapi import HTTPException

    from mozaiksai.core.artifacts.refinement_evidence import RefinementEvidence

    fields = dict(schema_version="mozaiks.refinement_evidence.v1", source="discovery",
                  source_id="task:1", baseline_build_id="baseline", observation="The result was unclear.",
                  acceptance_check="Show the confirmed result.")
    packet = {**fields, "sha256": RefinementEvidence.digest(fields)}
    request = retry.change.refinement_request
    retry.change.refinement_request = type(request).model_validate({
        **request.model_dump(), "evidence_approval_id": "study:1", "build_evidence": [packet],
    })
    approved = {"raw_user_request": REQUEST, "build_key": "app_bundle", "build_evidence": [packet]}
    resolve = AsyncMock(return_value=None if revoked else approved)
    monkeypatch.setattr(studio.app.state, "resolve_refinement_evidence_approval", resolve, raising=False)
    before = deepcopy(retry.pm._default._docs)
    if revoked:
        with pytest.raises(HTTPException) as exc:
            await launch(retry)
        assert exc.value.status_code == 409
        assert retry.pm._default._docs == before
    else:
        result = await launch(retry)
        saved = retry.pm._default._docs[result["chat_id"]]["refinement_request_meta"]
        assert saved["evidence_approval_id"] == "study:1"
        assert list(saved["build_evidence"]) == [packet]
    resolve.assert_awaited_once_with(principal=retry.principal, host_app_id="host", owner_user_id="owner",
                                     target_app_id="target", build_registry_id=BINDING["build_registry_id"],
                                     baseline_build_id="baseline", approval_id="study:1")


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "changed_pins", "missing_concept"])
async def test_app_contract_retry_rebuilds_selected_design_inputs_from_verified_records(retry, fault):
    from factory_app.workflows._shared.document_revision import (
        document_revision_baseline,
        inject_document_revision_context,
    )
    from mozaiksai.control_plane.contracts import build_acceptance_evidence
    from mozaiksai.core.artifacts import ChangeClassification
    from mozaiksai.core.artifacts.models import BuildRecordValidationStatus
    from tests.test_document_revision_baseline import _record

    journey, workflow = "app_surface_revision", "DesignDocs"
    retry.source.update(workflow_name=workflow, document_revision_baseline=None, app_contract_concept=None)
    retry.source["trigger_meta"].update(workflow_sequence=journey, journey_id=journey, change_class="feature")
    retry.change.classification = retry.change.change_intent.change_class = ChangeClassification.FEATURE
    retry.change.change_intent.requires_app_contract_revision = True
    retry.change.impact_set.workflow_sequence = journey
    retry.change.router_decision.update(workflow_id=workflow, workflow_sequence=journey)

    concept = _record("concept", "selected-concept", {"concept_overview": "Selected notes concept"})
    policy = {"roles": [{"role_id": "editor", "label": "Editor", "description": "Edit own notes."}],
              "grants": [{"role_id": "editor", "collection": "notes", "actions": ["update_note"]}]}
    design = _record("design_docs", "selected-design", {"access_policy": policy}, inputs={"concept": concept.id})
    for row in (design, concept):
        row.app_id = retry.baseline.app_id
        row.commit_metadata.author_user_id = retry.principal.user_id
    retry.baseline.validation_status = BuildRecordValidationStatus.PASSED
    retry.baseline.commit_metadata.metadata["acceptance"] = build_acceptance_evidence(
        retry.baseline, accepted_by=retry.principal.user_id, accepted_at=datetime.now(UTC).isoformat(), transition="studio_accept",
    )
    retry.baseline.canonical_inputs_version = {"design_docs": design.id}
    retry.change.refinement_request.extra["canonical_inputs_version"] = {
        "design_docs": "different-design" if fault == "changed_pins" else design.id,
    }
    records = {r.id: r for r in (retry.baseline, design, concept)}
    if fault == "missing_concept":
        del records[concept.id]
    retry.store.get_build_record.side_effect = lambda *, app_id, build_record_id: records.get(build_record_id)

    if fault:
        before = set(retry.pm._default._docs)
        with pytest.raises(HTTPException) as err:
            await launch(retry, workflow_id=workflow)
        assert err.value.status_code == 400
        assert set(retry.pm._default._docs) == before
        return
    result = await launch(retry, workflow_id=workflow)
    fresh = retry.pm._default._docs[result["chat_id"]]
    snapshot = document_revision_baseline(fresh)
    assert snapshot.document.id == design.id
    assert snapshot.inputs["concept"].id == concept.id
    assert snapshot.context["concept_overview"] == "Selected notes concept"
    assert fresh["app_contract_concept"]["record_id"] == concept.id
    assert fresh["refinement_request_meta"]["extra"]["canonical_inputs_version"] == retry.baseline.canonical_inputs_version
    agent = SimpleNamespace(context_variables=fresh, _system_message="")
    inject_document_revision_context(agent, [])
    prompt_input = json.loads(agent._system_message.splitlines()[-1])
    assert prompt_input["access_policy"] == policy
    assert prompt_input["concept_overview"] == "Selected notes concept"


@pytest.mark.asyncio
async def test_refinement_retry_uses_saved_request_and_baseline_with_fresh_execution_state(retry):
    retry.source["builder_options"] = {"monetization": {"enabled": True}}
    before = deepcopy(retry.pm._default._docs)
    result = await launch(retry)
    fresh = retry.pm._default._docs[result["chat_id"]]
    assert result["chat_id"] not in before
    assert result["journey_id"] == "app_revision"
    assert fresh["run_build_binding"] == BINDING
    assert "builder_options" not in fresh
    assert fresh["build_mode"] == "revision"
    assert fresh["refinement_request"] == REQUEST
    assert fresh["revision_scope"] == "patch"
    assert fresh["artifact_version_id"] == "baseline"
    assert fresh["change_request_id"] == "change"
    assert fresh["revision_id"] == "revision"
    assert fresh["refinement_request_meta"]["extra"]["bundle_path"] == "/saved/approved/app"
    assert fresh["lifecycle_state"] == "review"
    assert fresh["status"] == 0 and fresh["messages"] == [] and fresh["last_sequence"] == 0
    for key in ("generated_files", "app_validation_status", "app_bundle_acceptance_status", "integration_tests_passed", "app_plan_attempts"):
        assert key not in fresh
    for chat_id, original in before.items():
        assert retry.pm._default._docs[chat_id] == original
    retry.service.begin_refinement_run.assert_not_awaited()
    retry.store.get_build_record.assert_awaited_once_with(app_id="target", build_record_id="baseline")
    # A retry still lands on InterviewAgent, and its revision prompt - not a new
    # runtime override - supplies the patch interview readiness behavior.
    #
    # The entry agent is now resolved from the transition graph rather than named
    # in orchestrator.yaml, because that is the only point where a user who asked
    # to be brought a finished app can be routed past the interview. A refinement
    # retry does not carry that answer, participation defaults to guided, and the
    # resolver therefore still picks InterviewAgent - which is what this test
    # actually cares about, so it is asserted directly.
    directory = ROOT / "factory_app/workflows/AppGenerator"
    assert yaml.safe_load((directory / "orchestrator.yaml").read_text())["initial_agent"] == "user"

    rules = yaml.safe_load((directory / "transition_graph.yaml").read_text(encoding="utf-8"))[
        "transition_rules"
    ]
    agent_names = sorted(
        {
            str(rule.get(key) or "").strip()
            for rule in rules
            for key in ("source_agent", "target_agent")
            if str(rule.get(key) or "").strip() not in {"", "user", "terminate"}
        }
    )
    agent_ids = {name: name for name in agent_names}
    agent_ids["user"] = "user"
    graph = compile_transition_rules_to_graph(
        rules, initial_agent_name="user", agent_id_by_name=agent_ids
    )
    assert (
        resolve_next_agent(
            graph,
            current_agent_name="user",
            context_variables={"build_mode": "revision", "interview_outcome": "blocked"},
            agent_name_by_id={v: k for k, v in agent_ids.items()},
            participant_order=["user", *agent_names],
        )
        == "InterviewAgent"
    )
    agent = yaml.safe_load((directory / "agents.yaml").read_text(encoding="utf-8"))["agents"][0]
    prompt = "\n".join(section["content"] for section in agent["prompt_sections"])
    assert "ContextVariables.build_mode` equals `revision`" in prompt
    assert "`patch`: acknowledge the targeted change briefly and return `outcome: ready`." in prompt
    assert "initial_agent_name_override" not in fresh


def _project_retry_source(retry, monkeypatch):
    # Match Mongo's inclusion projection so an omitted saved-intent field
    # cannot pass merely because the in-memory collection returns whole rows.
    find_one = retry.pm._default.find_one

    async def projected_find_one(query, projection=None, **kwargs):
        document = await find_one(query, **kwargs)
        if document is not None and projection and any(projection.values()):
            return {key: value for key, value in document.items()
                    if projection.get(key) or (key == "_id" and projection.get("_id", 1))}
        return document

    monkeypatch.setattr(retry.pm._default, "find_one", projected_find_one)


@pytest.fixture
def subscription_retry(retry, monkeypatch):
    now = datetime.now(UTC) - timedelta(minutes=1)
    retry.source["run_build_binding"]["phase"] = "genesis"
    retry.source.pop("change_request_id")
    retry.source.update(
        workflow_name="SubscriptionContractDesigner", build_mode="initial", coding_participation="guided",
        trigger_meta={"trigger_source": "manual", "journey_id": "build"}, created_at=now + timedelta(seconds=3),
        subscription_contract_review_attempts=3, subscription_contract_edit_base={"failed": True},
    )
    return _install_reviewed_design(retry, monkeypatch, now)


def _install_reviewed_design(retry, monkeypatch, now):
    from factory_app.workflows.DesignDocs.tools.save_design_doc import _experience_spec_to_yaml
    from mozaiksai.core.workflow.generator_support.design_access_policy import (
        access_policy_sha256,
        explicit_module_writes,
    )
    from tests.factory_export_fixture import summary_record

    design = {"surfaces": [{
        "surface_id": "owner_list", "surface_kind": "module", "owner": "app", "primary_entities": ["ListItem"],
        "owned_mutations": ["create_list_item"], "custom_reads": ["export_list_items"],
    }]}
    data = {"version": "1", "surfaces": [{
        "surface_id": "owner_list", "surface_kind": "module", "collections": [{
            "name": "list_items", "entity": "ListItem", "tenancy": "per_user", "owner_field": "owner_id",
            "scope": "app", "ownership": {"surface_id": "owner_list", "surface_kind": "module"},
            "fields": [{"name": "owner_id", "type": "string", "required": True}, {"name": "title", "type": "string"}],
            "lifecycle": {"write_mode": "module_action", "migration_policy": "additive_only",
                          "module_writes": [{"operation": "create", "fields": ["title"]}]},
        }],
    }]}
    experience = {"pages": []}
    policy = {"roles": [], "grants": []}
    receipt = {
        "status": "approved", "target_app_id": "target", "build_id": "repair_build",
        "review_id": "review-1", "reviewed_by": "owner",
        "policy_sha256": access_policy_sha256(policy, experience, module_writes=explicit_module_writes(data)),
    }
    record = summary_record("design_docs", {
        "surface_map": design, "data_contract": data, "experience_spec": experience,
        "access_policy": policy, "access_policy_review": receipt,
        "backend_markdown": "Backend", "frontend_markdown": "Frontend", "database_markdown": "Database",
    }, app="target")
    record.lifecycle_status = studio.ArtifactLifecycleStatus.CURRENT
    record.validation_status = studio.ArtifactValidationStatus.SKIPPED
    record.created_at = now + timedelta(seconds=1)
    retry.store.get_build_record.return_value = record
    monkeypatch.setattr("mozaiksai.core.artifacts.store.get_build_record_store", lambda: retry.store)
    parent = {
        "_id": record.source_chat_id, "app_id": "host", "user_id": "owner", "workflow_name": "DesignDocs",
        "status": 1, "run_build_binding": deepcopy(retry.source["run_build_binding"]),
        "created_at": now, "completed_at": now + timedelta(seconds=2), "design_docs_artifact_version_id": record.id,
    }
    coll = retry.pm._default
    coll._docs[parent["_id"]] = parent
    _project_retry_source(retry, monkeypatch)

    def find(query, projection):
        rows = [{k: v for k, v in row.items() if projection.get(k)}
                for row in coll._docs.values() if coll._matches(row, query)]
        return SimpleNamespace(limit=lambda n: SimpleNamespace(to_list=AsyncMock(return_value=rows[:n])))

    monkeypatch.setattr(coll, "find", find, raising=False)
    docs = [
        {"kind": "frontend", "content": "Frontend"},
        {"kind": "database", "content": "Database"},
        {"kind": "backend", "content": "Backend", "surface_map": design,
         "access_policy": policy, "access_policy_review": receipt},
        {"kind": "ui_schema", "content": _experience_spec_to_yaml(experience, design),
         "experience_spec": experience, "surface_map": design},
    ]
    for doc in docs:
        doc.update(status="succeeded", user_id="owner", source={"workflow": "DesignDocs", "chat_id": record.source_chat_id})
    monkeypatch.setattr("factory_app.workflows.DesignDocs.tools.save_design_doc.BuilderArtifactStore",
                        lambda: SimpleNamespace(list_design_docs=AsyncMock(return_value=docs)))
    retry.design, retry.parent, retry.docs = record, parent, docs
    retry.inputs = {"design_surface_map": design, "data_contract": data, "experience_spec": experience}
    return retry


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True])
async def test_subscription_retry_restores_only_the_reviewed_design_across_retries(subscription_retry, linked):
    retry = subscription_retry
    if linked:
        retry.source.update(journey_parent_chat_id=retry.parent["_id"], design_docs_artifact_version_id=retry.design.id)
    source_id = "failed"
    for _ in range(2):
        result = await launch(retry, workflow_id="SubscriptionContractDesigner", source_chat_id=source_id)
        source_id = result["chat_id"]
        fresh = retry.pm._default._docs[source_id]
        assert fresh["design_docs_artifact_version_id"] == retry.design.id
        assert fresh["coding_participation"] == "guided"
        assert not {"subscription_contract_edit_base", "subscription_contract_review_attempts",
                    "generated_files", "design_docs_build_artifact"}.intersection(fresh)
        fresh.update(status=2, subscription_contract_review_attempts=3)
        retry.record["active_chat_id"] = source_id
    retry.store.get_change_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "unfinished", "ambiguous", "build", "owner", "host", "pin", "parent", "later", "producer",
    "manifest", "drift", "stale", "failed", "override",
])
async def test_subscription_retry_cannot_substitute_a_design(subscription_retry, case):
    retry = subscription_retry
    sessions = retry.pm._default._docs
    changes = {}
    if case == "unfinished":
        retry.parent["status"] = 2
    elif case == "ambiguous":
        sessions["other"] = {**retry.parent, "_id": "other"}
    elif case == "build":
        retry.parent["run_build_binding"]["build_id"] = "other"
    elif case == "owner":
        retry.parent["user_id"] = "other"
    elif case == "host":
        retry.parent["app_id"] = "other"
    elif case == "pin":
        retry.source["design_docs_artifact_version_id"] = "other"
    elif case == "parent":
        retry.source["journey_parent_chat_id"] = "other"
    elif case == "later":
        retry.parent["completed_at"] = retry.source["created_at"] + timedelta(seconds=1)
    elif case == "producer":
        retry.parent["_id"] = "other"
    elif case == "manifest":
        retry.design.files_manifest[0].sha256 = "0" * 64
    elif case == "drift":
        retry.docs[0]["content"] = "Changed"
    elif case == "stale":
        retry.design.lifecycle_status = studio.ArtifactLifecycleStatus.STALE
    elif case == "failed":
        retry.design.validation_status = studio.ArtifactValidationStatus.FAILED
    elif case == "override":
        changes["context_variables"] = {"design_docs_artifact_version_id": retry.design.id}
    before = set(sessions)
    with pytest.raises(HTTPException) as exc:
        await launch(retry, workflow_id="SubscriptionContractDesigner", **changes)
    assert exc.value.status_code == 400
    assert set(sessions) == before


@pytest.mark.asyncio
async def test_recovered_subscription_review_renames_only_the_plan_label(subscription_retry, monkeypatch):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay

    retry = subscription_retry
    review = AsyncMock(side_effect=[
        {"action": "request_changes", "approved": False, "requested_changes": "Rename Pro to Studio."},
        {"action": "confirm", "approved": True},
    ])
    persist = AsyncMock(return_value=SimpleNamespace(id="confirmed-terms"))
    monkeypatch.setattr(module, "use_ui_tool", review)
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    create = "module.owner_list.create_list_item"
    export = "module.owner_list.export_list_items"
    price = {"amount_cents": 1700, "currency": "usd", "interval": "month", "display": "$17/month"}
    draft = {
        "contract_required": True, "app_name": "List", "metering_declarations": [],
        "subscription_config_file": {
            "schema_version": "mozaiks.subscriptions.v1", "label": "List plans", "default_plan_id": "free",
            "plans": [
                {"plan_id": "free", "label": "Free", "included_features": [create]},
                {"plan_id": "pro", "label": "Pro", "included_features": [create, export], "price": price},
            ],
        },
    }
    # With the same data references but no trusted record the write guard must still reject this proposal.
    unpinned = ContextVariablesBridge({
        "run_build_binding": retry.source["run_build_binding"], "app_id": "host", "user_id": "owner",
        "chat_id": "failed", "coding_participation": "guided", **retry.inputs,
    })
    save = module.save_subscription_contract
    refused = await save(StructuredOutputOverlay(unpinned, draft))
    assert "Explicit module writes require a reviewed DesignDocs artifact" in refused["error"]
    review.assert_not_awaited()
    persist.assert_not_awaited()

    result = await launch(retry, workflow_id="SubscriptionContractDesigner")
    fresh = retry.pm._default._docs[result["chat_id"]]
    base = ContextVariablesBridge({**fresh, **retry.inputs})
    assert (await save(StructuredOutputOverlay(base, draft)))["review_status"] == "review_changes"
    persist.assert_not_awaited()
    edit = {"contract_required": True, "plan_label_change": {"plan_id": "pro", "label": "Studio"}}
    assert (await save(StructuredOutputOverlay(base, edit)))["review_status"] == "confirmed"
    before, after = [yaml.safe_load(call.args[1]["yaml_preview"]) for call in review.await_args_list]
    free, paid = before["plans"]
    assert paid["plan_id"] == "pro" and paid["label"] == "Pro" and paid["price"] == price
    assert "feature." + export in paid["capabilities"] and "feature." + export not in free["capabilities"]
    paid["label"] = "Studio"
    assert after == before
    persist.assert_awaited_once()
    assert persist.await_args.kwargs["canonical_inputs_version"] == {"design_docs": retry.design.id}


async def _pin_reviewed_concept(retry, monkeypatch):
    from mozaiksai.core import artifacts
    from mozaiksai.core.artifacts import summary_artifacts
    from mozaiksai.core.session.build_binding import RunBuildBinding
    from tests.test_dependency_graph_harness_cycle import MemoryBuildRecords

    records = MemoryBuildRecords()
    binding = RunBuildBinding.model_validate(retry.source["run_build_binding"])
    summary = {"status": "approved", "review_id": "concept-review", "app_id": binding.target_app_id,
               "app_name": "Borrow Desk", "concept_overview": "Lend tools", "build_id": binding.build_id,
               "build_registry_id": binding.build_registry_id}
    record = await summary_artifacts.persist_summary_artifact(
        app_id=binding.target_app_id, artifact_kind="concept", summary_payload=summary,
        build_binding=binding, source_workflow="ValueEngine", source_chat_id="approved-value",
        author_user_id="owner", artifact_store=records,
    )
    retry.source["concept_artifact_version_id"] = record.id
    retry.pm._default._docs["approved-value"] = {
        "_id": "approved-value", "user_id": "owner", "app_id": "host", "workflow_name": "ValueEngine",
        "status": 1, "concept_review_outcome": "approved", "value_manifest": deepcopy(summary),
        "run_build_binding": binding.model_dump(), "concept_artifact_version_id": record.id,
    }
    monkeypatch.setattr(studio, "get_artifact_store", lambda: records)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: records)
    monkeypatch.setattr(summary_artifacts, "get_artifact_store", lambda: records)
    return records


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "stale", "owner", "binding", "source", "unapproved"])
async def test_genesis_retry_refuses_changed_concept_before_launch(retry, monkeypatch, fault):
    retry.source.update(workflow_name="ThemeCapture", build_mode="initial", trigger_meta={"journey_id": "build"})
    retry.source["run_build_binding"]["phase"] = "genesis"
    records = await _pin_reviewed_concept(retry, monkeypatch)
    _project_retry_source(retry, monkeypatch)
    concept = records.writes[0]
    source = retry.pm._default._docs["approved-value"]
    if fault == "missing":
        del retry.source["concept_artifact_version_id"]
    elif fault == "stale":
        concept.lifecycle_status = "stale"
    elif fault == "owner":
        concept.commit_metadata.author_user_id = "other"
    elif fault == "binding":
        concept.commit_metadata.metadata["build_id"] = "replaced"
    elif fault == "source":
        source["concept_artifact_version_id"] = "different"
    else:
        source["concept_review_outcome"] = "cancelled"
    before = deepcopy(retry.pm._default._docs)
    with pytest.raises(HTTPException) as exc:
        await launch(retry, workflow_id="ThemeCapture")
    assert exc.value.status_code == 400
    assert retry.pm._default._docs == before
    assert len(records.writes) == 1


async def _generator_retry_inputs(retry, monkeypatch):
    from tests.factory_export_fixture import summary_record

    records = await _pin_reviewed_concept(retry, monkeypatch)
    concept = retry.source.pop("concept_artifact_version_id")
    _install_reviewed_design(retry, monkeypatch, datetime.now(UTC) - timedelta(minutes=1))
    design = retry.design
    design.canonical_inputs_version = {"concept": concept}
    contract = summary_record("subscription_contract", {"contract_required": False}, app="target")
    contract.canonical_inputs_version = {"concept": concept, "design_docs": design.id}
    binding = retry.source["run_build_binding"]
    for record in (design, contract):
        record.lifecycle_status = studio.ArtifactLifecycleStatus.CURRENT
        record.commit_metadata.metadata.update(binding)
        records.records[record.id] = record
        retry.source[record.build_family + "_artifact_version_id"] = record.id
    retry.parent.update(concept_artifact_version_id=concept)
    retry.pm._default._docs[contract.source_chat_id] = {
        "_id": contract.source_chat_id, "app_id": "host", "user_id": "owner", "status": 1,
        "workflow_name": "SubscriptionContractDesigner", "run_build_binding": deepcopy(binding),
        "subscription_contract": deepcopy(contract.commit_metadata.metadata["summary_payload"]),
        "design_docs_artifact_version_id": design.id, "subscription_contract_artifact_version_id": contract.id,
    }
    retry.source["subscription_contract"] = {"contract_required": True, "untrusted": True}
    return records


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "stale", "owner", "binding", "source", "edge", "payload", "projection"])
async def test_genesis_retry_refuses_unverified_generator_inputs(retry, monkeypatch, fault):
    retry.source["run_build_binding"]["phase"] = "genesis"
    retry.source.update(build_mode="initial", trigger_meta={"journey_id": "build"})
    records = await _generator_retry_inputs(retry, monkeypatch)
    contract = records.records[retry.source["subscription_contract_artifact_version_id"]]
    if fault == "missing":
        del retry.source["subscription_contract_artifact_version_id"]
    elif fault == "stale":
        contract.lifecycle_status = "stale"
    elif fault == "owner":
        contract.commit_metadata.author_user_id = "other"
    elif fault == "binding":
        retry.design.commit_metadata.metadata["build_registry_id"] = "other"
    elif fault == "source":
        retry.pm._default._docs[contract.source_chat_id]["status"] = 2
    elif fault == "edge":
        contract.canonical_inputs_version["design_docs"] = "different"
    elif fault == "payload":
        retry.pm._default._docs[contract.source_chat_id]["subscription_contract"]["contract_required"] = True
    else:
        retry.docs[0]["content"] = "changed"
    before = deepcopy(retry.pm._default._docs)
    with pytest.raises(HTTPException) as error:
        await launch(retry)
    assert error.value.status_code == 400
    assert retry.pm._default._docs == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("workflow", "participation", "options"), [
    ("AgentGenerator", "autonomous", None),
    ("AppGenerator", "autonomous", None),
    ("AppGenerator", "guided", {}),
    ("AppGenerator", None, None),
    ("ThemeCapture", None, None),
    ("DesignDocs", "guided", {
        "monetization": {"enabled": True, "mode": "auto", "revenue_model": "auto"},
        "provider_backed_capabilities": [{"intent_id": "monetization", "surfaces": ["pricing", "checkout"]}],
    }),
])
async def test_genesis_retry_does_not_inherit_refinement_or_failed_output(
    retry, monkeypatch, workflow, participation, options,
):
    retry.source["run_build_binding"]["phase"] = "genesis"
    retry.source["workflow_name"] = workflow
    retry.source["build_mode"] = "initial"
    retry.source["monetization_enabled"] = True
    if options is not None:
        retry.source["builder_options"] = deepcopy(options)
    retry.source.pop("change_request_id")
    retry.source["trigger_meta"] = {"trigger_source": "transition", "journey_id": "build"}
    if participation is not None:
        retry.source["coding_participation"] = participation
    if workflow in {"ThemeCapture", "DesignDocs"}:
        records = await _pin_reviewed_concept(retry, monkeypatch)
        _project_retry_source(retry, monkeypatch)
    else:
        records = await _generator_retry_inputs(retry, monkeypatch)
    before = deepcopy(retry.source)
    result = await launch(retry, workflow_id=workflow)
    fresh = retry.pm._default._docs[result["chat_id"]]
    assert fresh["run_build_binding"]["phase"] == "genesis"
    assert result["journey_id"] == fresh["trigger_meta"]["journey_id"] == "build"
    assert "build_mode" not in fresh and "refinement_request" not in fresh and "generated_files" not in fresh
    assert fresh.get("coding_participation") == participation
    assert fresh.get("builder_options") == options
    assert "monetization_enabled" not in fresh
    assert retry.source == before
    # A later failed retry carries the same user decision, never failed output.
    fresh.update(status=2, generated_files={"bad.py": "failed again"}, app_plan_attempts=3)
    retry.record["active_chat_id"] = result["chat_id"]
    second = await launch(retry, workflow_id=workflow, source_chat_id=result["chat_id"])
    next_session = retry.pm._default._docs[second["chat_id"]]
    assert next_session.get("coding_participation") == participation
    assert next_session.get("builder_options") == options
    if workflow in {"ThemeCapture", "DesignDocs"}:
        pin = before["concept_artifact_version_id"]
        assert fresh["concept_artifact_version_id"] == next_session["concept_artifact_version_id"] == pin
    if workflow in {"AgentGenerator", "AppGenerator"}:
        from factory_app.workflows._shared.export_inputs import export_input_versions

        expected = {family: before[family + "_artifact_version_id"] for family in ("design_docs", "subscription_contract")}
        assert next_session.get("subscription_contract") == {"contract_required": False}
        assert "workflow_bundle_artifact_version_id" not in next_session
        ctx = {**next_session, "build_mode": "initial", "backend_design_document": retry.docs[2]["content"],
               "experience_spec_document": retry.docs[3]["content"], "design_surface_map": retry.docs[2]["surface_map"]}
        assert await export_input_versions(
            ctx, workflow=workflow, app_id="target", user_id="owner", artifact_store=records,
        ) == expected
    if workflow == "ThemeCapture":
        from importlib import import_module

        from factory_app.workflows.ThemeCapture.tools import (
            preload_theme_capture_context as preload,
        )

        capture = import_module("factory_app.workflows.ThemeCapture.tools.save_captured_theme")
        monkeypatch.setattr(preload, "AG2PersistenceManager", lambda: retry.pm)
        monkeypatch.setattr(preload, "get_artifact_store", lambda: records)
        store = SimpleNamespace(save_theme_capture=AsyncMock(), pin_theme_capture_asset=AsyncMock())
        monkeypatch.setattr(capture, "BuilderArtifactStore", lambda: store)
        monkeypatch.setattr(capture, "emit_ui_surface", AsyncMock())
        ctx = dict(next_session, build_mode="initial", chat_id=second["chat_id"])
        await preload.collect_prechat_theme_context(ctx)
        assert ctx["value_manifest"]["review_id"] == "concept-review"
        await capture._save_theme(ctx, {"identity": {"app_name": "Borrow Desk"}}, "Ready")
        assert records.writes[-1].source_chat_id == second["chat_id"]
        assert records.writes[-1].canonical_inputs_version == {"concept": pin}
        store.save_theme_capture.assert_awaited_once()
    assert "monetization_enabled" not in next_session
    assert "generated_files" not in next_session and "app_plan_attempts" not in next_session
    retry.store.get_change_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), [
    ("coding_participation", "anything"),
    ("coding_participation", True),
    ("coding_participation", {"mode": "autonomous"}),
    ("builder_options", True),
    ("builder_options", "enabled"),
    ("builder_options", []),
    ("builder_options", {"malformed": [b"binary"]}),
    ("builder_options", {"malformed": float("inf")}),
])
async def test_genesis_retry_rejects_corrupt_saved_choices(retry, field, value):
    retry.source["run_build_binding"]["phase"] = "genesis"
    retry.source[field] = value
    before = deepcopy(retry.pm._default._docs)
    with pytest.raises(HTTPException) as error:
        await launch(retry)
    assert error.value.status_code == 400
    assert retry.pm._default._docs == before


@pytest.mark.asyncio
async def test_genesis_retry_cannot_replace_saved_builder_options(retry):
    retry.source["run_build_binding"]["phase"] = "genesis"
    retry.source["builder_options"] = {}
    before = deepcopy(retry.pm._default._docs)
    with pytest.raises(HTTPException) as error:
        await launch(retry, context_variables={"builder_options": {"monetization": {"enabled": True}}})
    assert error.value.status_code == 400
    assert retry.pm._default._docs == before


@pytest.mark.asyncio
async def test_normal_source_chat_launch_is_unchanged_without_retry_intent(retry):
    result = await launch(retry, retry_failed=False)
    fresh = retry.pm._default._docs[result["chat_id"]]
    assert "build_mode" not in fresh and "refinement_request" not in fresh
    retry.store.get_change_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_of_failed_retry_retains_intent_and_provenance_not_execution_state(retry):
    first = await launch(retry)
    failed_retry = retry.pm._default._docs[first["chat_id"]]
    failed_retry.update(status=2, generated_files={"bad.py": "second failed output"}, app_plan_attempts=3,
                        app_validation_status="failed", artifact_version_id="new_failed_partial_output")
    retry.record["active_chat_id"] = first["chat_id"]
    before = deepcopy(retry.pm._default._docs)
    second = await launch(retry, source_chat_id=first["chat_id"])
    fresh = retry.pm._default._docs[second["chat_id"]]
    assert second["chat_id"] not in before
    assert fresh["run_build_binding"] == BINDING
    assert fresh["build_mode"] == "revision" and fresh["refinement_request"] == REQUEST
    assert fresh["change_request_id"] == "change" and fresh["revision_id"] == "revision"
    assert fresh["artifact_version_id"] == "baseline"
    for key, value in {"build_record_id": "baseline", "build_family": "app_bundle", "change_class": "patch",
                       "journey_id": "app_revision", "workflow_sequence": "app_revision"}.items():
        assert fresh["trigger_meta"][key] == failed_retry["trigger_meta"][key] == value
    assert fresh["status"] == 0 and fresh["messages"] == [] and fresh["last_sequence"] == 0
    assert not {"generated_files", "app_validation_status", "app_plan_attempts"} & fresh.keys()
    for chat_id, original in before.items():
        assert retry.pm._default._docs[chat_id] == original
    retry.service.begin_refinement_run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "missing_archive", "changed_archive", "binary", "retired_after_launch"])
async def test_retry_seed_runs_canonical_before_chat_baseline_loader(retry, monkeypatch, tmp_path, fault):
    archive = tmp_path / "bundle.zip"
    files = {"app.json": json.dumps({"appId": "target"}), "ui/pages/home.yaml": "page_type: settings\n"}
    with zipfile.ZipFile(archive, "w") as bundle:
        for path, text in files.items():
            bundle.writestr(f"bundle/{path}", text)
        if fault == "binary":
            bundle.writestr("bundle/image.png", b"\x89PNG")
    retry.baseline = BuildRecord.model_validate({
        **retry.baseline.model_dump(mode="python"),
        "files_manifest": [{"path": "bundle/bundle.zip", "content_type": "application/zip",
                            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}],
        "commit_metadata": {"author_user_id": "owner", "metadata": {
            **retry.baseline.commit_metadata.metadata, "bundle_name": "bundle", "artifact_path": str(archive),
        }},
    })
    retry.store.get_build_record.return_value = retry.baseline
    result = await launch(retry)
    fresh = deepcopy(retry.pm._default._docs[result["chat_id"]])
    policy = build_context_authority_policy(
        workflow_name="AppGenerator", definitions=retry.config("AppGenerator")["context_variables"]["definitions"],
        transition_rules=retry.config("AppGenerator")["transition_graph"],
    )
    # Seed the closed baseline selector with the same trusted writer as prepare;
    # lifecycle loading then uses the runtime container, as orchestration does.
    artifact_id = fresh.pop("artifact_version_id")
    seed = create_context_container(fresh, authority_policy=policy, writer_id=TRANSITION_ROUTER_WRITER)
    seed.set("artifact_version_id", artifact_id)
    context = create_context_container(seed.snapshot(), authority_policy=policy)
    # Both the reloaded lifecycle hook and assembly use the runtime's build-record store.
    monkeypatch.setattr("mozaiksai.core.artifacts.store.get_build_record_store", lambda: retry.store)
    monkeypatch.setattr(lifecycle, "resolve_workflow_path", lambda _: ROOT / "factory_app/workflows/AppGenerator")
    manager = lifecycle.get_lifecycle_manager("AppGenerator")
    baseline_hooks = [
        hook for hook in manager.tools[lifecycle.LifecycleTrigger.BEFORE_CHAT]
        if hook.function == "hydrate_app_build_inputs" and hook.file == "hydrate_workflow_integration_context.py"
    ]
    assert len(baseline_hooks) == 1
    baseline_hook = baseline_hooks[0]
    # Other lifecycle hooks have unrelated stores; execute the real baseline hook only.
    manager.tools[lifecycle.LifecycleTrigger.BEFORE_CHAT] = [baseline_hook]
    monkeypatch.setattr(manager, "_emit_lifecycle_event", AsyncMock())
    expected_error = None
    if fault == "missing_archive":
        retry.baseline.commit_metadata.metadata["artifact_path"] = str(tmp_path / "nonexistent.zip")
        expected_error = "Local content not found"
    elif fault == "changed_archive":
        with zipfile.ZipFile(archive, "a") as bundle:
            bundle.writestr("bundle/changed.txt", "changed since commit")
        expected_error = "artifact_bundle_digest_mismatch"
    elif fault == "retired_after_launch":
        retry.baseline.lifecycle_status = "deleted"
        expected_error = "revision_baseline_artifact_retired"
    await manager.trigger_before_chat(context_variables=context)
    event = manager._emit_lifecycle_event.await_args.args
    assert context.get("build_mode") == "revision"
    if expected_error:
        assert event[0] == "lifecycle.tool_error" and expected_error in event[1]["error"]
        assert context.get("generated_files") is None
        # Lifecycle errors are logged, not fatal. Assembly must still reject the
        # same missing/changed baseline, never assemble from an empty genesis.
        assembly_result = await assemble_app_tasks(context_variables=context)
        assert assembly_result["success"] is False
        assert expected_error in assembly_result["error"]
        assert context.get("generated_files") is None
    else:
        assert event[0] == "lifecycle.tool_result" and event[1]["status"] == "success"
        assert context.get("generated_files") == files
        assert "bad.py" not in context.get("generated_files")
    assert "generated_files" not in retry.pm._default._docs[result["chat_id"]]


def test_retry_lifecycle_seed_remains_closed_to_callers(retry):
    assert launcher.validate_context_for_workflow("AppGenerator", {"lifecycle_state": "review"}) == {"lifecycle_state": "review"}
    with pytest.raises(ContextAuthorityError):
        launcher.validate_context_for_workflow("AppGenerator", {"lifecycle_state": "review"}, writer_id=CALLER_INPUT_WRITER)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["genesis", "refinement"])
async def test_retry_unmet_dependency_does_not_persist_a_redirect_or_create_chat(retry, monkeypatch, phase):
    retry.source["run_build_binding"]["phase"] = phase
    if phase == "genesis":
        retry.source["trigger_meta"] = {"trigger_source": "transition", "journey_id": "build"}
        await _generator_retry_inputs(retry, monkeypatch)
    await launch(retry)
    before_chats = deepcopy(retry.pm._default._docs)
    before_state = deepcopy({name: coll._docs for name, coll in retry.pm._named.items()})
    monkeypatch.setattr(SessionRouter, "_find_first_unmet_dependency", FIND_UNMET_DEPENDENCY)
    with pytest.raises(HTTPException) as error:
        await launch(retry)
    assert error.value.status_code == 400
    assert "exact route" in error.value.detail
    assert retry.pm._default._docs == before_chats
    assert {name: coll._docs for name, coll in retry.pm._named.items()} == before_state


@pytest.mark.asyncio
async def test_retry_journey_drift_is_rejected_before_router_state_mutation(retry):
    await launch(retry)
    before_chats = deepcopy(retry.pm._default._docs)
    before_state = deepcopy({name: coll._docs for name, coll in retry.pm._named.items()})
    contribution = await studio._failed_workflow_retry_contribution(
        studio.WorkflowTriggerRequest(workflow_id="AppGenerator", trigger_source="manual", source_chat_id="failed"),
        app_id="host", user_id="owner", principal=retry.principal,
    )
    with pytest.raises(ValueError, match="exact route"):
        await studio.get_session_router().for_target("target").route_trigger(
            TriggerInput(app_id="host", user_id="owner", trigger_source="manual", workflow_id="AppGenerator",
                         journey_id="build"), contribution=contribution,
        )
    assert retry.pm._default._docs == before_chats
    assert {name: coll._docs for name, coll in retry.pm._named.items()} == before_state


@pytest.mark.asyncio
async def test_retry_refuses_unaccepted_imported_genesis_before_routing(retry):
    retry.baseline.commit_metadata.metadata["bundle_mode"] = "brownfield_genesis_import"
    retry.record["genesis_import"] = {"status": "reserved", "build_record_id": "baseline"}
    with pytest.raises(HTTPException, match="accepted owner review") as error:
        await launch(retry)
    assert error.value.status_code == 400
    retry.service.begin_refinement_run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["foreign_owner", "foreign_host", "wrong_workflow", "active_source", "completed_source", "retired_step",
                                   "superseded_build", "wrong_registry", "missing_change", "foreign_change", "missing_baseline",
                                   "foreign_baseline", "retired_baseline", "wrong_baseline_registry", "wrong_baseline_selector",
                                   "caller_context", "caller_trigger_payload", "caller_journey", "caller_action", "caller_artifact",
                                   "missing_baseline_selector", "wrong_change_class", "missing_source", "wrong_trigger",
                                   "full_rebuild", "conceptual_replan", "full_restart", "wrong_request_kind"])
async def test_retry_rejects_invalid_sources_and_caller_overrides_before_launch(retry, fault):
    changes = {}
    if fault == "foreign_owner":
        retry.source["user_id"] = "another_owner"
    elif fault == "foreign_host":
        retry.source["app_id"] = "another_host"
    elif fault == "wrong_workflow":
        retry.source["workflow_name"] = "DesignDocs"
    elif fault == "active_source":
        retry.source["status"] = 0
    elif fault == "completed_source":
        retry.source["status"] = 1
    elif fault == "retired_step":
        retry.source["saved_genesis_review"] = {"source_chat_id": "generation", "artifact_version_id": "saved"}
    elif fault == "superseded_build":
        retry.record["current_build_run"]["build_id"] = "newer_build"
    elif fault == "wrong_registry":
        changes["build_registry_id"] = "another_registry"
    elif fault == "missing_change":
        retry.store.get_change_request.return_value = None
    elif fault == "foreign_change":
        retry.change.created_by_user_id = "another_owner"
    elif fault == "missing_baseline":
        retry.store.get_build_record.return_value = None
    elif fault == "foreign_baseline":
        retry.baseline.commit_metadata.author_user_id = "another_owner"
    elif fault == "retired_baseline":
        retry.baseline.lifecycle_status = "archived"
    elif fault == "wrong_baseline_registry":
        retry.baseline.commit_metadata.metadata["build_registry_id"] = "other"
    elif fault == "wrong_baseline_selector":
        retry.source["trigger_meta"]["build_record_id"] = "other"
    elif fault == "caller_context":
        changes["context_variables"] = {"build_mode": "revision", "app_validation_status": "passed"}
    elif fault == "caller_trigger_payload":
        changes["trigger_payload"] = {"refinement_request": {"raw_user_request": "different intent"}}
    elif fault == "caller_journey":
        changes["journey_id"] = "app_revision"
    elif fault == "caller_action":
        changes["action_id"] = "other"
    elif fault == "caller_artifact":
        changes["artifact_key"] = "other"
    elif fault == "missing_baseline_selector":
        retry.change.refinement_request.build_record_id = None
        retry.change.build_record_id = None
        retry.source["trigger_meta"].pop("build_record_id")
    elif fault == "wrong_change_class":
        retry.source["trigger_meta"]["change_class"] = "core"
    elif fault == "missing_source":
        changes["source_chat_id"] = None
    elif fault == "wrong_trigger":
        changes["trigger_source"] = "refinement"
    elif fault in {"full_rebuild", "conceptual_replan"}:
        retry.source["trigger_meta"].update(workflow_sequence=fault, journey_id=fault)
        retry.change.impact_set.workflow_sequence = fault
    elif fault == "full_restart":
        retry.change.router_decision["is_full_restart"] = True
    elif fault == "wrong_request_kind":
        retry.change.refinement_request.request_kind = "restart"
    before = deepcopy(retry.pm._default._docs)
    with pytest.raises(HTTPException) as error:
        await launch(retry, **changes)
    assert error.value.status_code in {400, 403, 404}
    assert retry.pm._default._docs == before


@pytest.mark.asyncio
@pytest.mark.parametrize("digest", [None, "changed-registry"])
@pytest.mark.parametrize("published", [False, True])
async def test_downstream_retry_rejects_unpinned_or_changed_registry_before_publication(downstream, digest, published):
    r = downstream
    if published:
        await launch(r, workflow_id="AgentGenerator")
    state_collection = await SessionStateStore(r.pm)._coll()
    state = state_collection._docs[r.state["_id"]]
    state["journey_registry_digest"] = digest
    before_chats = deepcopy(r.pm._default._docs)
    before_state = deepcopy(state)
    r.service.update_build_status.reset_mock()

    with pytest.raises(HTTPException, match="Start a new journey") as error:
        await launch(r, workflow_id="AgentGenerator")

    assert error.value.status_code == 400
    assert r.pm._default._docs == before_chats
    assert state == before_state
    r.service.update_build_status.assert_not_awaited()
