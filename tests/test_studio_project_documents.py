"""Exact saved documents retain owner scope, input lineage and workflow continuity."""
import hashlib
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mozaiksai.control_plane import RefinementRequest
from mozaiksai.core.artifacts import BuildRecord
from mozaiksai.core.artifacts.models import BuildRecordStatus
from mozaiksai.core.artifacts.summary_artifacts import _summary_bytes
from mozaiksai.core.auth import UserPrincipal
from mozaiksai.hosts.studio_documents import ProjectDocumentRoute, project_document_routes
from tests import test_studio_app_ownership

dashboard_portal = test_studio_app_ownership.dashboard_portal


def test_http_caller_cannot_impersonate_internal_journey_completion(dashboard_portal, monkeypatch):
    from mozaiksai.hosts import studio

    prepare = AsyncMock()
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", prepare)
    response = dashboard_portal.client.post("/api/workflows/trigger", json={
        "workflow_id": "DesignDocs", "trigger_source": "run_complete", "app_id": "studio",
    })
    assert response.status_code == 422
    assert "reserved for server-owned journey advancement" in response.text
    prepare.assert_not_awaited()


def saved_summary(record_id, family, workflow, payload, *, inputs=None):
    raw = _summary_bytes(payload)
    return BuildRecord(
        id=record_id, app_id="notes", build_family=family, build_key=family,
        version_number=1, lineage_root_id=record_id, lifecycle_status="superseded", validation_status="skipped",
        source_workflow=workflow, source_chat_id="chat-" + family, canonical_inputs_version=inputs or {},
        files_manifest=[{"path": family + ".json", "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw), "content_type": "application/json"}],
        commit_metadata={"author_user_id": "alice", "source_workflow": workflow, "source_chat_id": "chat-" + family,
                         "metadata": {"summary_payload": payload, "summary_format": "json"}},
    )


@pytest.fixture
def documents(dashboard_portal, monkeypatch):
    from mozaiksai.hosts import studio

    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    portal = dashboard_portal
    portal.record["current_build_run"] = {"build_id": "build-current", "artifact_version_id": "app-current", "phase": "genesis"}
    concept = saved_summary("concept-selected", "concept", "ValueEngine", {"concept_overview": "The selected concept"})
    design = saved_summary("design-selected", "design_docs", "DesignDocs", {"frontend_markdown": "The selected saved design"}, inputs={"concept": concept.id})
    versions = {concept.id: concept, design.id: design}
    sessions = {
        design.source_chat_id: {"_id": design.source_chat_id, "workflow_name": "DesignDocs", "status": 1,
                               "run_build_binding": {"build_registry_id": "reg-notes", "target_app_id": "notes", "build_id": "old-build", "phase": "genesis"}},
    }
    async def owned_session(*, app_id, owner_user_id, chat_id):
        return sessions.get(chat_id) if (app_id, owner_user_id) == ("studio", "alice") else None
    async def attach_origin(**kwargs):
        session = sessions.get(kwargs["chat_id"])
        if session is None or session["status"] != 0:
            return False
        session["trigger_meta"] = {"document_origin": kwargs["origin"]}
        return True
    repo = SimpleNamespace(get_owned_document_session=owned_session, attach_owned_document_origin=AsyncMock(side_effect=attach_origin))
    monkeypatch.setattr(studio._get_app_registry_service(), "repo", repo, raising=False)
    store = SimpleNamespace(
        get_build_record=AsyncMock(side_effect=lambda *, app_id, build_record_id: versions.get(build_record_id) if app_id == "notes" else None),
        create_change_request=AsyncMock(return_value=SimpleNamespace(id="document-change")),
        update_change_request_router_decision=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(studio, "get_artifact_store", lambda: store)
    monkeypatch.setattr(studio, "project_document_routes", lambda family: [ProjectDocumentRoute(
        change_class="patch", workflow_sequence="design_patch", workflows=["DesignDocs"], affected_declarative_families=["design_docs"],
    )] if family == "design_docs" else [])
    return SimpleNamespace(portal=portal, versions=versions, sessions=sessions, store=store, design=design, concept=concept, repo=repo)


def test_exact_historical_document_projects_its_own_inputs_and_new_revision(documents):
    response = documents.portal.client.get("/api/studio/apps/hosted-notes/documents/design-selected")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["artifact_version"]["id"] == "design-selected"
    assert body["artifact_version"]["lifecycle_status"] == "superseded"
    assert body["refinement"]["artifact_version_id"] == "design-selected"
    assert body["resume"] is None
    assert body["dependencies"] == [{"build_family": "concept", "artifact_version_id": "concept-selected", "available": True, "version_number": 1, "lifecycle_status": "superseded"}]
    assert body["routes"][0]["affected_declarative_families"] == ["design_docs"]
    assert {call.kwargs["build_record_id"] for call in documents.store.get_build_record.await_args_list} == {"design-selected", "concept-selected"}


@pytest.mark.parametrize("mutation", ["foreign", "missing", "wrong-id", "wrong-app"])
def test_document_identity_and_owner_are_verified_before_content(documents, mutation):
    if mutation == "foreign":
        documents.portal.state["user"] = "bob"
    elif mutation == "missing":
        documents.versions.pop("design-selected")
    elif mutation == "wrong-id":
        documents.design.id = "another-version"
    else:
        documents.design.app_id = "foreign-app"
    response = documents.portal.client.get("/api/studio/apps/hosted-notes/documents/design-selected")
    assert response.status_code == 404
    assert "The selected saved design" not in response.text


def test_unfinished_owned_source_resumes_and_completed_source_revises(documents):
    source = documents.sessions[documents.design.source_chat_id]
    source["status"] = 0
    url = "/api/studio/apps/hosted-notes/documents/design-selected"
    body = documents.portal.client.get(url).json()
    assert body["resume"] == {"chat_id": "chat-design_docs", "workflow_id": "DesignDocs", "app_id": "studio"}
    assert body["refinement"] is None
    source["run_build_binding"]["target_app_id"] = "foreign"
    body = documents.portal.client.get(url).json()
    assert body["resume"] is None and body["refinement"] is None
    source["run_build_binding"]["target_app_id"] = "notes"
    source["workflow_name"] = "AppGenerator"
    body = documents.portal.client.get(url).json()
    assert body["resume"] is None and body["refinement"] is None


@pytest.mark.parametrize("status", ["stale", "archived", "deleted"])
def test_inadmissible_artifact_remains_readable_without_allocating(documents, status):
    documents.design.lifecycle_status = BuildRecordStatus(status)
    body = documents.portal.client.get("/api/studio/apps/hosted-notes/documents/design-selected").json()
    assert body["refinement"] is None and body["resume"] is None
    assert body["unavailable_reason"]
    documents.store.create_change_request.assert_not_awaited()


def test_missing_pinned_input_never_substitutes_newer_input(documents):
    documents.versions.pop("concept-selected")
    documents.versions["concept-newer"] = documents.concept.model_copy(update={"id": "concept-newer"})
    body = documents.portal.client.get("/api/studio/apps/hosted-notes/documents/design-selected").json()
    assert body["dependencies"][0]["available"] is False
    assert body["refinement"] is None
    assert all(call.kwargs["build_record_id"] != "concept-newer" for call in documents.store.get_build_record.await_args_list)


def test_registered_active_revision_resumes_its_exact_document(documents):
    documents.design.lifecycle_status = BuildRecordStatus.STALE  # Native launch invalidates this admitted baseline.
    documents.portal.record["current_build_run"] = {"build_id": "revision-one", "artifact_version_id": "app-current", "phase": "refinement", "active_chat_id": "revision-chat", "active_workflow_id": "DesignDocs"}
    documents.sessions["revision-chat"] = {"workflow_name": "DesignDocs", "status": 0,
        "run_build_binding": {"build_registry_id": "reg-notes", "target_app_id": "notes", "build_id": "revision-one", "phase": "refinement"},
        "trigger_meta": {"document_origin": {"build_registry_id": "reg-notes", "target_app_id": "notes", "artifact_version_id": "design-selected", "build_family": "design_docs"}}}
    body = documents.portal.client.get("/api/studio/apps/hosted-notes/documents/design-selected").json()
    assert body["resume"]["chat_id"] == "revision-chat"
    assert body["refinement"] is None
    documents.portal.record["current_build_run"].pop("active_workflow_id")
    assert documents.portal.client.get("/api/studio/apps/hosted-notes/documents/design-selected").json()["resume"]["chat_id"] == "revision-chat"


def test_resume_rechecks_unfinished_owner_and_saves_exact_document_return(documents):
    url = "/api/studio/apps/hosted-notes/documents/design-selected/resume"
    assert documents.portal.client.post(url).status_code == 409
    documents.repo.attach_owned_document_origin.assert_not_awaited()
    documents.sessions[documents.design.source_chat_id]["status"] = 0
    result = documents.portal.client.post(url)
    assert result.status_code == 200, result.text
    assert result.json() == {"chat_id": "chat-design_docs", "workflow_id": "DesignDocs", "app_id": "studio"}
    origin = documents.sessions[documents.design.source_chat_id]["trigger_meta"]["document_origin"]
    assert origin == {"build_registry_id": "reg-notes", "target_app_id": "notes", "artifact_version_id": "design-selected", "build_family": "design_docs"}
    documents.portal.state["user"] = "bob"
    assert documents.portal.client.post(url).status_code == 404
    assert documents.repo.attach_owned_document_origin.await_count == 1


def test_resume_refuses_a_chat_that_finished_during_authorization(documents):
    documents.sessions[documents.design.source_chat_id]["status"] = 0
    documents.repo.attach_owned_document_origin = AsyncMock(return_value=False)
    result = documents.portal.client.post("/api/studio/apps/hosted-notes/documents/design-selected/resume")
    assert result.status_code == 409
    assert "finished or changed" in result.text


@pytest.mark.asyncio
async def test_document_origin_write_is_scoped_to_unfinished_owned_run():
    from factory_app.app.modules.app_registry.backend.repo import AppRegistryRepo

    collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)))
    repo = AppRegistryRepo(pm=SimpleNamespace(_coll=AsyncMock(return_value=collection)))
    binding = {"build_registry_id": "registry", "target_app_id": "notes", "build_id": "old-run", "phase": "genesis"}
    origin = {"build_registry_id": "registry", "target_app_id": "notes", "artifact_version_id": "exact-version", "build_family": "design_docs"}
    assert await repo.attach_owned_document_origin(app_id="studio", owner_user_id="alice", chat_id="owned-chat", workflow_id="DesignDocs", binding=binding, origin=origin)
    query, update = collection.update_one.await_args.args
    assert query["_id"] == "owned-chat" and query["user_id"] == "alice" and query["status"] == 0
    assert query["workflow_name"] == "DesignDocs"
    assert query["run_build_binding.build_id"] == "old-run"
    assert query["run_build_binding.target_app_id"] == "notes"
    assert query["run_build_binding.refinement_model"] == {"$exists": False}
    assert update == {"$set": {"trigger_meta.document_origin": origin}}


@pytest.fixture
def document_trigger(documents, monkeypatch):
    from mozaiksai.core.runtime.composition import platform_hooks
    from mozaiksai.hosts import studio

    harness = SimpleNamespace(route_refinement_request=AsyncMock(), coding_enabled=lambda: False, contract_surface_enabled=lambda: False)
    harness.request_from_payload = lambda **kw: RefinementRequest(**deepcopy(kw["payload"]["refinement_request"]), app_id=kw["app_id"], target_app_id=kw["target_app_id"], user_id=kw["user_id"])
    monkeypatch.setattr(studio, "get_orchestration_control_harness", lambda: harness)
    monkeypatch.setattr(platform_hooks, "get_platform_hooks", lambda: SimpleNamespace(call_chat_prereqs=AsyncMock(return_value=(True, None))))
    monkeypatch.setattr(studio, "select_studio_model", AsyncMock(return_value=None))
    monkeypatch.setattr(studio, "get_session_router", lambda: SimpleNamespace(for_target=lambda _: SimpleNamespace()))
    principal = UserPrincipal(user_id="alice", app_id="studio", roles=["user"], email=None, name=None, scopes=[], raw_claims={}, auth_provenance="token_validated")
    body = {"trigger_source": "refinement", "app_id": "studio", "build_registry_id": "reg-notes", "trigger_payload": {"refinement_request": {
        "artifact_kind": "design_docs", "artifact_key": "design_docs", "artifact_version_id": "design-selected", "raw_user_request": "Revise the saved layout", "source_surface": "project_document"}}}
    return documents, harness, principal, body


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["stale", "deleted", "family", "input", "producer", "unfinished"])
async def test_bad_selection_fails_before_classifier_and_allocation(document_trigger, monkeypatch, mutation):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    docs, harness, principal, body = document_trigger
    if mutation in {"stale", "deleted"}:
        docs.design.lifecycle_status = BuildRecordStatus(mutation)
    elif mutation == "family":
        docs.design.build_family = "workflow_bundle"
    elif mutation == "input":
        docs.versions.pop(docs.concept.id)
    elif mutation == "producer":
        docs.sessions[docs.design.source_chat_id]["run_build_binding"]["target_app_id"] = "foreign"
    else:
        docs.sessions[docs.design.source_chat_id]["status"] = 0
    allocation = AsyncMock()
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", allocation)
    with pytest.raises(HTTPException) as error:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(body), principal)
    assert error.value.status_code in {404, 409}
    harness.route_refinement_request.assert_not_awaited()
    docs.store.create_change_request.assert_not_awaited()
    allocation.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_document_snapshot_and_registry_cas_reach_allocation(document_trigger, monkeypatch):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    docs, harness, principal, body = document_trigger
    intent = SimpleNamespace(branding_intent=None, requires_workflow_revision=False, requires_app_contract_revision=False, change_class=SimpleNamespace(value="patch"), model_dump=lambda **_: {})
    harness.route_refinement_request.return_value = SimpleNamespace(is_full_restart=False, workflow_sequence="design_patch", workflow_id="DesignDocs", change_intent=intent,
        context_seed={}, impact_set=SimpleNamespace(model_dump=lambda **_: {}), explanation="Revise exact saved design")
    harness.build_harness_decision = lambda _: SimpleNamespace(requires_confirmation=False, decision_type="workflow_reentry", model_dump=lambda **_: {})
    seen = {}
    async def allocation(**kwargs):
        seen.update(kwargs)
        raise ValueError("Registered build changed before refinement could start")
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", allocation)
    launch = AsyncMock()
    monkeypatch.setattr(studio, "launch_prepared_workflow", launch)
    with pytest.raises(HTTPException) as error:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(body), principal)
    assert error.value.status_code == 409
    assert seen, error.value.detail
    assert seen["expected_baseline"].model_dump() == {"build_id": "build-current", "artifact_version_id": "app-current"}
    seed = seen["routing_contribution"].context_seed
    assert seen["routing_contribution"].require_exact_route is True
    assert seed["document_revision_baseline"]["document"]["_id"] == "design-selected"
    assert seed["document_revision_baseline"]["inputs"]["concept"]["_id"] == "concept-selected"
    assert seen["extra_trigger_meta"]["document_origin"]["artifact_version_id"] == "design-selected"
    launch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("related_inputs,workflow_change,sequence", [
    ({}, False, "app_surface_revision"),
    ({}, True, "design_revision"),
    ({"subscription_contract": "saved-subscription"}, False, "design_revision"),
    ({"workflow_bundle": "saved-workflow"}, False, "design_revision"),
])
async def test_app_chat_new_action_carries_accepted_app_and_original_design_to_designdocs(document_trigger, monkeypatch, related_inputs, workflow_change, sequence):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio
    from tests.test_refinement_router import (
        _factory_resolver,
        _FakeChangeClassifier,
        _no_saved_build_record,
    )

    docs, harness, principal, body = document_trigger
    app_source = BuildRecord(
        id="app-current", app_id="notes", build_family="app_bundle", build_key="app_bundle",
        version_number=2, lineage_root_id="notes-root", lifecycle_status="current", validation_status="passed",
        canonical_inputs_version={"design_docs": docs.design.id, **related_inputs},
        commit_metadata={"author_user_id": "alice", "metadata": {"build_registry_id": "reg-notes", "target_app_id": "notes"}},
    )
    docs.versions[app_source.id] = app_source
    if "subscription_contract" in related_inputs:
        row = saved_summary(related_inputs["subscription_contract"], "subscription_contract", "SubscriptionContractDesigner",
                            {"contract_required": False}, inputs={"design_docs": docs.design.id, "concept": docs.concept.id})
        docs.versions[row.id] = row
    if "workflow_bundle" in related_inputs:
        row = saved_summary(related_inputs["workflow_bundle"], "workflow_bundle", "AgentGenerator", {}, inputs={"design_docs": docs.design.id})
        docs.versions[row.id] = row
    body["trigger_payload"]["refinement_request"] = {
        "build_family": "app_bundle", "build_record_id": app_source.id,
        "raw_user_request": "Let me share one note with a teammate who can read it. Only I can edit.",
        "source_surface": "app_workbench",
    }
    _no_saved_build_record(monkeypatch)
    harness.route_refinement_request.side_effect = _factory_resolver(_FakeChangeClassifier(
        change_class="feature", requires_app_contract_revision=True, requires_workflow_revision=workflow_change,
        rationale="A new record access rule.",
    )).route
    harness.build_harness_decision = lambda _: SimpleNamespace(requires_confirmation=False, decision_type="workflow_reentry", model_dump=lambda **_: {})
    harness.contract_surface_enabled = lambda: True
    allocate = AsyncMock(side_effect=ValueError("Stop after observing the routed workflow inputs"))
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", allocate)
    with pytest.raises(HTTPException, match="Stop after observing"):
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(body), principal)
    launch = allocate.await_args.kwargs["routing_contribution"]
    assert launch.require_exact_route and launch.workflow_id == "DesignDocs" and launch.journey_id == sequence
    seed = launch.context_seed
    assert seed["revision_scope"] == "feature" and seed["refinement_request_meta"]["build_record_id"] == app_source.id
    assert seed["document_revision_baseline"]["document"]["_id"] == docs.design.id
    assert seed["document_revision_baseline"]["inputs"]["concept"]["_id"] == docs.concept.id
    assert seed["app_contract_concept"]["record_id"] == docs.concept.id
    assert seed["app_contract_concept"]["overview"] == "The selected concept"


def test_route_projection_uses_canonical_sequence_contract():
    routes = project_document_routes("design_docs")
    patch = next(route for route in routes if route.change_class == "patch")
    design = next(route for route in routes if route.change_class == "design")
    assert patch.workflows == ["DesignDocs"]
    assert patch.affected_declarative_families == ["design_docs"]
    assert "AppGenerator" in design.workflows
    assert "app_bundle" in design.affected_declarative_families


@pytest.mark.asyncio
async def test_explicit_historical_document_keeps_unchanged_source_check(documents, monkeypatch):
    from datetime import timedelta

    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    change = SimpleNamespace(router_decision={"baseline_state": studio._baseline_state(documents.design)})
    newer = AsyncMock(return_value=SimpleNamespace(kind="newer", reason="current version is newer"))
    monkeypatch.setattr(studio, "newer_accepted_work", newer)
    await studio._require_unchanged_confirmation_baseline(documents.design, change, app_id="notes", artifact_store=documents.store, allow_historical_document=True)
    newer.assert_not_awaited()
    with pytest.raises(HTTPException) as refused:
        await studio._require_unchanged_confirmation_baseline(documents.design, change, app_id="notes", artifact_store=documents.store)
    assert refused.value.status_code == 409
    documents.design.updated_at += timedelta(seconds=1)
    with pytest.raises(HTTPException) as changed:
        await studio._require_unchanged_confirmation_baseline(documents.design, change, app_id="notes", artifact_store=documents.store, allow_historical_document=True)
    assert "changed since the proposal" in changed.value.detail
