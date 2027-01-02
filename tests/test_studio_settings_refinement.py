"""Settings bind exact saved inputs and keep the existing bounded refinement path."""
import hashlib
import json
import zipfile
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from mozaiksai.control_plane import RefinementRequest
from mozaiksai.core.artifacts import BuildRecord
from mozaiksai.core.auth import UserPrincipal
from tests import test_studio_owner_billing

dashboard_portal = test_studio_owner_billing.dashboard_portal
saved_billing_build = test_studio_owner_billing.saved_billing_build


@pytest.fixture
def settings_build(saved_billing_build, monkeypatch):
    from factory_app.workflows._shared import subscription_revision

    # This suite isolates selector/launch authority. Exact content/digest capture has its own offline tests.
    monkeypatch.setattr(subscription_revision, "capture_subscription_revision_baseline", AsyncMock(return_value={
        "design_record": {"_id": "design-selected"}, "selected_catalog": {"label": "Notes plans"},
    }))
    portal, save = saved_billing_build
    bundle, store = save({"schema_version": "mozaiks.subscriptions.v1", "label": "Notes plans", "default_plan_id": "free", "plans": [
        {"plan_id": "free", "label": "Free"},
    ]})
    bundle.commit_metadata.author_user_id = "alice"
    bundle.lifecycle_status = "draft"  # A validated saved draft is an intentional settings baseline.
    bundle.canonical_inputs_version = {"subscription_contract": "contract-selected"}
    contract = BuildRecord(
        id="contract-selected", app_id="notes", build_family="subscription_contract", build_key="subscription_contract",
        version_number=2, lineage_root_id="contract-one", lifecycle_status="current", validation_status="passed",
        commit_metadata={"author_user_id": "alice", "metadata": {"summary_format": "json", "summary_payload": {"contract_required": True}}},
    )
    versions = {bundle.id: bundle, contract.id: contract, "contract-newer": contract.model_copy(update={"id": "contract-newer", "version_number": 3})}
    store.get_build_record = AsyncMock(side_effect=lambda *, app_id, build_record_id: versions.get(build_record_id) if app_id == "notes" else None)
    store.create_change_request = AsyncMock(return_value=SimpleNamespace(id="change-settings"))
    store.update_change_request_router_decision = AsyncMock(return_value=True)
    principal = UserPrincipal(user_id="alice", app_id="studio", roles=["user"], email=None, name=None, scopes=[], raw_claims={}, auth_provenance="token_validated")
    response = portal.client.get("/api/studio/apps/hosted-notes/billing")
    assert response.status_code == 200, response.text
    projection = response.json()["settings_refinement"]
    return SimpleNamespace(portal=portal, bundle=bundle, contract=contract, versions=versions, store=store, principal=principal, descriptor=projection)


def request_body(build):
    descriptor = build.descriptor
    return {"trigger_source": "refinement", "app_id": "studio", "build_registry_id": "reg-notes",
            "settings_selection": descriptor["selection"], "trigger_payload": {"refinement_request": {
                "artifact_kind": descriptor["artifact_kind"], "artifact_key": descriptor["artifact_key"],
                "artifact_version_id": descriptor["selection"]["artifact_version_id"],
                "raw_user_request": "Change the Notes customer plan price.", "source_surface": "subscription_settings",
            }}}


@pytest.fixture
def settings_trigger(settings_build, monkeypatch):
    from mozaiksai.core.runtime.composition import platform_hooks
    from mozaiksai.hosts import studio

    harness = SimpleNamespace(route_refinement_request=AsyncMock(), coding_enabled=lambda: False)
    def normalize(**kwargs):
        return RefinementRequest(**deepcopy(kwargs["payload"]["refinement_request"]),
            app_id=kwargs["app_id"], target_app_id=kwargs["target_app_id"], user_id=kwargs["user_id"])
    harness.request_from_payload = normalize
    monkeypatch.setattr(studio, "get_orchestration_control_harness", lambda: harness)
    monkeypatch.setattr(platform_hooks, "get_platform_hooks", lambda: SimpleNamespace(call_chat_prereqs=AsyncMock(return_value=(True, None))))
    monkeypatch.setattr(studio, "select_studio_model", AsyncMock(return_value=None))
    monkeypatch.setattr(studio, "get_session_router", lambda: SimpleNamespace(for_target=lambda _: SimpleNamespace()))
    return settings_build, harness


def test_catalog_projects_pinned_contract_not_newer_global_input(settings_build):
    build = settings_build
    assert build.descriptor == {"selection": {
        "kind": "subscription", "dashboard_app_id": "hosted-notes", "build_registry_id": "reg-notes",
        "build_id": "build-one", "app_bundle_id": "version-one", "artifact_version_id": "contract-selected",
    }, "app_id": "studio", "artifact_kind": "subscription_contract", "artifact_key": "subscription_contract"}
    assert all(call.kwargs["build_record_id"] != "contract-newer" for call in build.store.get_build_record.await_args_list)


@pytest.mark.parametrize("field,value", [("app_id", "foreign"), ("build_family", "app_bundle"), ("lifecycle_status", "superseded")])
def test_catalog_keeps_saved_prices_but_has_no_fake_edit_for_unusable_contract(settings_build, field, value):
    setattr(settings_build.contract, field, value)
    response = settings_build.portal.client.get("/api/studio/apps/hosted-notes/billing")
    assert response.status_code == 200
    assert response.json()["status"] == "configured"
    assert "settings_refinement" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("build_id", "newer-run"), ("artifact_version_id", "newer-bundle")])
async def test_changed_build_is_refused_before_classifier_or_write(settings_trigger, field, value):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    build, harness = settings_trigger
    build.portal.record["current_build_run"][field] = value
    with pytest.raises(HTTPException) as failure:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(request_body(build)), build.principal)
    assert failure.value.status_code == 409
    harness.route_refinement_request.assert_not_awaited()
    build.store.create_change_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("build_registry_id", "foreign-registry"), ("dashboard_app_id", "foreign-dashboard"), ("artifact_version_id", "contract-newer")])
async def test_cross_app_or_replaced_input_is_refused_before_classifier(settings_trigger, field, value):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    build, harness = settings_trigger
    body = deepcopy(request_body(build))
    body["settings_selection"][field] = value
    with pytest.raises(HTTPException) as failure:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(body), build.principal)
    assert failure.value.status_code in {404, 409}
    harness.route_refinement_request.assert_not_awaited()
    build.store.create_change_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_settings_cannot_launch_genesis_or_a_broader_route(settings_trigger):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    build, harness = settings_trigger
    harness.route_refinement_request.return_value = SimpleNamespace(is_full_restart=True, workflow_sequence="full_rebuild", workflow_id="ValueEngine")
    with pytest.raises(HTTPException) as failure:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(request_body(build)), build.principal)
    assert failure.value.status_code == 409
    assert "broader app change" in failure.value.detail
    build.store.create_change_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence", ["subscription_patch", "subscription_revision"])
async def test_both_subscription_routes_keep_exact_baseline_at_allocation(settings_trigger, monkeypatch, sequence):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    build, harness = settings_trigger
    intent = SimpleNamespace(branding_intent=None, requires_workflow_revision=False, requires_app_contract_revision=False, change_class=SimpleNamespace(value="patch"), model_dump=lambda **_: {})
    harness.route_refinement_request.return_value = SimpleNamespace(
        is_full_restart=False, workflow_sequence=sequence, workflow_id="SubscriptionContractDesigner", change_intent=intent,
        context_seed={}, impact_set=SimpleNamespace(model_dump=lambda **_: {}), explanation="Bounded subscription edit",
    )
    decision = SimpleNamespace(requires_confirmation=False, decision_type="workflow_reentry", model_dump=lambda **_: {})
    harness.build_harness_decision = lambda _: decision
    seen = {}
    async def allocation(**kwargs):
        seen.update(kwargs)
        raise ValueError("Registered build changed before refinement could start")
    launch = AsyncMock()
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", allocation)
    monkeypatch.setattr(studio, "launch_prepared_workflow", launch)
    with pytest.raises(HTTPException) as failure:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(request_body(build)), build.principal)
    assert failure.value.status_code == 409
    assert seen["expected_baseline"].model_dump() == {"build_id": "build-one", "artifact_version_id": "version-one"}
    assert seen["journey_id"] == sequence
    assert seen["routing_contribution"].workflow_id == "SubscriptionContractDesigner"
    assert seen["routing_contribution"].require_exact_route is True
    assert seen["routing_contribution"].context_seed["design_docs_artifact_version_id"] == "design-selected"
    assert seen["routing_contribution"].context_seed["subscription_revision_baseline"]["selected_catalog"]["label"] == "Notes plans"
    assert seen["extra_trigger_meta"]["settings_selection"] == build.descriptor["selection"]
    launch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("intent", "words", "workflow", "sequence"), [
    ("visual_redesign", "Use sage green with warm white backgrounds", "ThemeCapture", "app_theme_revision"),
    ("new_logo", "Design a logo for my app. A leaf inside a green circle", "BrandAssetGeneratorWorkflow", "logo_revision"),
])
async def test_branding_settings_keep_saved_theme_and_exact_baseline_at_allocation(
    settings_trigger, monkeypatch, intent, words, workflow, sequence,
):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio
    from tests.test_refinement_router import (
        _factory_resolver,
        _FakeChangeClassifier,
        _no_saved_build_record,
    )

    build, harness = settings_trigger
    theme = {"theme": {"primary": "#2463eb"}}
    archive = Path(build.bundle.commit_metadata.metadata["artifact_path"])
    with zipfile.ZipFile(archive, "a") as output:
        output.writestr("bundle/brand/theme_config.json", json.dumps(theme))
    build.bundle.files_manifest[0].sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
    response = build.portal.client.get("/api/studio/apps/hosted-notes/branding")
    assert response.status_code == 200, response.text
    descriptor = response.json()["settings_refinement"]
    selection = descriptor["selection"]
    body = {
        "trigger_source": "refinement", "app_id": descriptor["app_id"],
        "build_registry_id": selection["build_registry_id"], "settings_selection": selection,
        "trigger_payload": {"coding_request": {}, "refinement_request": {
            "artifact_kind": descriptor["artifact_kind"], "artifact_key": descriptor["artifact_key"],
            "artifact_version_id": selection["artifact_version_id"],
            "raw_user_request": words, "source_surface": "branding_settings",
        }},
    }
    _no_saved_build_record(monkeypatch)
    harness.route_refinement_request.side_effect = _factory_resolver(_FakeChangeClassifier(
        change_class="design", branding_intent=intent, rationale=words,
    )).route
    harness.build_harness_decision = lambda _: SimpleNamespace(
        requires_confirmation=False, decision_type="workflow_reentry", model_dump=lambda **_: {},
    )
    prepare = AsyncMock(side_effect=ValueError("Registered build changed before refinement could start"))
    launch = AsyncMock()
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", prepare)
    monkeypatch.setattr(studio, "launch_prepared_workflow", launch)
    with pytest.raises(HTTPException) as failure:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(body), build.principal)
    assert failure.value.status_code == 409
    prepare.assert_awaited_once()
    seen = prepare.await_args.kwargs
    assert seen["expected_baseline"].model_dump() == {"build_id": "build-one", "artifact_version_id": "version-one"}
    assert seen["journey_id"] == sequence
    assert seen["extra_trigger_meta"]["settings_selection"] == selection
    contribution = seen["routing_contribution"]
    assert contribution.require_exact_route and contribution.workflow_id == workflow
    assert contribution.context_seed["parent_theme_config"] == theme
    assert contribution.context_seed["refinement_request"] == words
    launch.assert_not_awaited()


@pytest.mark.asyncio
async def test_forged_unvalidated_baseline_has_no_settings_action(settings_trigger):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    build, harness = settings_trigger
    build.bundle.app_validation_status = "failed"
    with pytest.raises(HTTPException) as failure:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(request_body(build)), build.principal)
    assert failure.value.status_code == 409
    harness.route_refinement_request.assert_not_awaited()


@pytest.mark.parametrize("kind", ["branding", "subscription"])
def test_settings_pause_requires_current_owned_settings_chat(settings_build, monkeypatch, kind):
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.hosts import studio

    build = settings_build
    run = {"build_id": "edit-build", "phase": "refinement", "active_chat_id": "edit-chat", "active_workflow_id": "ThemeCapture"}
    build.portal.record.update(current_build_run=run, active_chat_id="edit-chat", active_workflow_id="ThemeCapture")
    saved = {"_id": "edit-chat", "run_build_binding": {"build_registry_id": "reg-notes", "target_app_id": "notes", "build_id": "edit-build", "phase": "refinement"},
             "status": 0, "workflow_name": "ThemeCapture", "user_id": "alice", "app_id": "studio",
             "trigger_meta": {"settings_selection": {**build.descriptor["selection"], "kind": kind}}}
    registry = studio._get_app_registry_service()
    registry.repo = SimpleNamespace(get_owned_settings_session=AsyncMock(return_value=saved))
    pause = AsyncMock(return_value=True)
    monkeypatch.setattr(SimpleTransport, "get_instance", AsyncMock(return_value=SimpleNamespace(pause_background_workflow=pause)))
    url = "/api/studio/apps/hosted-notes/refinement/pause"
    assert build.portal.client.post(url, json={"kind": kind, "chat_id": "foreign-chat"}).status_code == 409
    pause.assert_not_awaited()
    response = build.portal.client.post(url, json={"kind": kind, "chat_id": "edit-chat"})
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "paused", "chat_id": "edit-chat"}
    pause.assert_awaited_once_with(chat_id="edit-chat", reason="owner_settings_pause", wait_for_completion=True)
    build.portal.state["user"] = "bob"
    assert build.portal.client.post(url, json={"kind": kind, "chat_id": "edit-chat"}).status_code == 404
    assert pause.await_count == 1


def test_settings_pause_does_not_ack_an_inactive_or_failed_pause(settings_build, monkeypatch):
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.hosts import studio

    build = settings_build
    build.portal.record["current_build_run"] = {"build_id": "edit-build", "phase": "refinement", "active_chat_id": "edit-chat", "active_workflow_id": "SubscriptionContractDesigner"}
    build.portal.record.update(active_chat_id="edit-chat", active_workflow_id="SubscriptionContractDesigner")
    saved = {"_id": "edit-chat", "run_build_binding": {"build_registry_id": "reg-notes", "target_app_id": "notes", "build_id": "edit-build", "phase": "refinement"},
             "status": 0, "workflow_name": "SubscriptionContractDesigner", "user_id": "alice", "app_id": "studio",
             "trigger_meta": {"settings_selection": build.descriptor["selection"]}}
    studio._get_app_registry_service().repo = SimpleNamespace(get_owned_settings_session=AsyncMock(return_value=saved))
    pause = AsyncMock(return_value=False)
    monkeypatch.setattr(SimpleTransport, "get_instance", AsyncMock(return_value=SimpleNamespace(pause_background_workflow=pause)))
    from mozaiksai.core.runtime.persistence import distributed_lock
    from mozaiksai.hosts import runtime as runtime_host

    @asynccontextmanager
    async def lease(**_):
        yield

    monkeypatch.setattr(distributed_lock, "chat_execution_lease", lease)
    monkeypatch.setattr(runtime_host, "persistence_manager", SimpleNamespace(chat_has_resumable_run=AsyncMock(return_value=False)))
    url = "/api/studio/apps/hosted-notes/refinement/pause"
    body = {"kind": "subscription", "chat_id": "edit-chat"}
    assert build.portal.client.post(url, json=body).status_code == 409
    pause.side_effect = RuntimeError("pause failed")
    assert build.portal.client.post(url, json=body).status_code == 503


@pytest.mark.asyncio
async def test_branding_color_proposer_cannot_expand_beyond_saved_theme(settings_trigger, monkeypatch):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    build, harness = settings_trigger
    body = request_body(build)
    body["settings_selection"] = {**body["settings_selection"], "kind": "branding", "artifact_version_id": "version-one"}
    body["trigger_payload"] = {"refinement_request": {
        "artifact_kind": "app_bundle", "artifact_key": "app_bundle", "artifact_version_id": "version-one",
        "raw_user_request": "Change the primary color.", "source_surface": "branding_settings",
    }, "coding_request": {}}
    harness.coding_enabled = lambda: True
    intent = SimpleNamespace(branding_intent="theme_color_patch", requires_workflow_revision=False, requires_app_contract_revision=False, change_class=SimpleNamespace(value="patch"))
    harness.route_refinement_request.return_value = SimpleNamespace(
        is_full_restart=False, workflow_sequence="app_revision", workflow_id="AppGenerator", change_intent=intent, context_seed={},
    )
    decision = SimpleNamespace(requires_confirmation=False, decision_type="auto_patch", selected_paths=["ui/pages/PrivateAdmin.jsx"])
    harness.build_harness_decision = lambda _: decision
    harness.build_coding_request = lambda **_: SimpleNamespace(files={})
    harness.prepare_coding_request = AsyncMock(return_value=(SimpleNamespace(files={"ui/pages/PrivateAdmin.jsx": "forbidden"}), decision))
    harness.execute_coding_request = AsyncMock()
    registry = studio._get_app_registry_service()
    registry.begin_refinement_run = AsyncMock()
    with pytest.raises(HTTPException) as failure:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(body), build.principal)
    assert failure.value.status_code == 409
    assert "theme settings" in failure.value.detail
    registry.begin_refinement_run.assert_not_awaited()
    harness.execute_coding_request.assert_not_awaited()
    build.store.create_change_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["omit", "swap"])
async def test_settings_confirmation_cannot_drop_or_swap_server_selection(settings_trigger, monkeypatch, tamper):
    from fastapi import HTTPException

    from mozaiksai.hosts import studio

    build, harness = settings_trigger
    body = deepcopy(request_body(build))
    normalized = RefinementRequest(**deepcopy(body["trigger_payload"]["refinement_request"]), app_id="studio", target_app_id="notes", user_id="alice")
    pending = {"decision_id": "change-one", "change_request_id": "change-one", "revision_id": "revision-one",
               "metadata": {"source_chat_id": None, "settings_selection": deepcopy(build.descriptor["selection"])},
               "trigger_payload": {"refinement_request": normalized.model_dump()},
               "actions": [{"action_id": "confirm_recommended_workflow"}]}
    if tamper == "omit":
        body.pop("settings_selection")
    else:
        pending["metadata"]["settings_selection"]["kind"] = "branding"
    body["trigger_payload"].update(change_request_id="change-one", revision_id="revision-one", harness_action={"action_id": "confirm_recommended_workflow"})
    snapshot = {"active_revision_id": "revision-one", "pending_harness_decision": pending}
    router = SimpleNamespace(get_session_snapshot=AsyncMock(return_value=snapshot))
    monkeypatch.setattr(studio, "get_session_router", lambda: SimpleNamespace(for_target=lambda _: router))
    build.store.get_change_request = AsyncMock(return_value=SimpleNamespace(id="change-one", created_by_user_id="alice"))
    with pytest.raises(HTTPException) as failure:
        await studio.trigger_workflow(studio.WorkflowTriggerRequest.model_validate(body), build.principal)
    assert failure.value.status_code == 409
    assert "different app settings" in failure.value.detail
    harness.route_refinement_request.assert_not_awaited()
    build.store.create_change_request.assert_not_awaited()


@pytest.fixture
def terminal_settings(settings_build, monkeypatch, request):
    from mozaiksai.core.runtime.persistence import distributed_lock
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.hosts import studio

    build = settings_build
    kind = getattr(request, "param", "subscription")
    workflow = "ThemeCapture" if kind == "branding" else "SubscriptionContractDesigner"
    selection = {**build.descriptor["selection"], "kind": kind}
    if kind == "branding":
        selection["artifact_version_id"] = build.bundle.id
    archive = Path(build.bundle.commit_metadata.metadata["artifact_path"])
    with zipfile.ZipFile(archive, "a") as output:
        output.writestr("bundle/brand/theme_config.json", json.dumps({"theme": {"primary": "#2463eb"}}))
    build.bundle.files_manifest[0].sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
    original = {
        **build.portal.record["current_build_run"], "status": "review", "workflow_sequence": "build",
        "bundle_path": str(archive), "active_chat_id": "original-review", "active_workflow_id": "AppReview",
    }
    run = {"build_id": "edit-build", "phase": "refinement", "status": "needs_revision",
           "workflow_sequence": "app_theme_revision" if kind == "branding" else "subscription_patch",
           "active_chat_id": "edit-chat", "active_workflow_id": workflow}
    build.portal.record.update(
        lifecycle_state="needs_revision", current_build_run=run, build_runs=[deepcopy(original), deepcopy(run)],
        active_chat_id="edit-chat", active_workflow_id=workflow, updated_at="2026-11-29T05:00:00Z",
    )
    saved = {
        "_id": "edit-chat", "app_id": "studio", "user_id": "alice", "workflow_name": workflow, "status": 2,
        "run_build_binding": {"build_registry_id": "reg-notes", "target_app_id": "notes", "build_id": "edit-build", "phase": "refinement"},
        "trigger_meta": {"settings_selection": selection}, "change_request_id": "change-settings", "revision_id": "revision-settings",
    }
    family = "app_bundle" if kind == "branding" else "subscription_contract"
    refinement = RefinementRequest(
        app_id="studio", target_app_id="notes", user_id="alice", build_family=family, build_key=family,
        build_record_id=selection["artifact_version_id"], raw_user_request="Change these app settings.", source_surface=kind + "_settings",
    )
    change = SimpleNamespace(
        id="change-settings", app_id="notes", created_by_user_id="alice", build_family=family, build_key=family,
        build_record_id=selection["artifact_version_id"], refinement_request=refinement,
    )
    registry = studio._get_app_registry_service()
    registry.repo = SimpleNamespace(get_owned_settings_session=AsyncMock(return_value=saved))

    async def restore(**kwargs):
        build.portal.record.update(
            lifecycle_state=kwargs["status"], current_build_run=deepcopy(kwargs["current_build_run"]),
            active_chat_id=kwargs["current_build_run"].get("active_chat_id"),
            active_workflow_id=kwargs["current_build_run"].get("active_workflow_id"),
        )
        return {"success": True, "app": build.portal.record}

    registry.update_build_status = AsyncMock(side_effect=restore)
    registry.promote_build = AsyncMock()
    registry.begin_refinement_run = AsyncMock()
    build.store.get_change_request = AsyncMock(return_value=change)
    build.store.accept_build_record = AsyncMock()
    build.store.create_build_record = AsyncMock()
    launch = AsyncMock()
    monkeypatch.setattr(studio, "launch_prepared_workflow", launch)
    pause = AsyncMock()
    monkeypatch.setattr(SimpleTransport, "get_instance", AsyncMock(return_value=SimpleNamespace(pause_background_workflow=pause)))
    lease_calls = []

    @asynccontextmanager
    async def lease(**kwargs):
        lease_calls.append(kwargs)
        yield

    assert_mutable = Mock()
    monkeypatch.setattr(distributed_lock, "chat_execution_lease", lease)
    monkeypatch.setattr(distributed_lock, "assert_chat_mutable", assert_mutable)
    return SimpleNamespace(
        lease_calls=lease_calls, assert_mutable=assert_mutable,
        build=build, kind=kind, workflow=workflow, saved=saved, selection=selection, original=original,
        registry=registry, change=change, launch=launch, pause=pause,
        path="/api/studio/apps/hosted-notes/" + ("branding" if kind == "branding" else "billing"),
        return_path="/api/studio/apps/hosted-notes/refinement/return-to-saved",
        body={"chat_id": "edit-chat", "kind": kind},
    )


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("chat_status,expected_status", [(0, "in_progress"), (1, "completed"), (2, "failed")])
def test_settings_projects_actual_terminal_status_without_restoring_on_read(terminal_settings, chat_status, expected_status):
    edit = terminal_settings
    edit.saved["status"] = chat_status
    if chat_status == 0:
        edit.build.portal.record["lifecycle_state"] = "building"
        edit.build.portal.record["current_build_run"]["status"] = "building"
    response = edit.build.portal.client.get(edit.path)
    assert response.status_code == 200, response.text
    resume = response.json()["resume"]
    assert resume["status"] == expected_status
    assert resume["chat_id"] == "edit-chat"
    assert resume["workflow_id"] == edit.workflow
    assert resume["can_pause"] is (chat_status == 0)
    assert resume["can_return"] is (chat_status == 2)
    edit.registry.update_build_status.assert_not_awaited()
    edit.pause.assert_not_awaited()


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
def test_failed_settings_return_restores_exact_app_bundle_and_preserves_records(terminal_settings):
    edit = terminal_settings
    before = deepcopy(edit.build.portal.record)
    archive = edit.build.bundle.commit_metadata.metadata["artifact_path"]
    original_bytes = Path(archive).read_bytes()
    saved = deepcopy(edit.saved)
    response = edit.build.portal.client.post(edit.return_path, json=edit.body)
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "returned", "chat_id": "edit-chat", "dashboard_app_id": "hosted-notes"}
    call = edit.registry.update_build_status.await_args.kwargs
    assert call["expected_state"] == before
    assert call["current_build_run"] == edit.original
    assert call["current_build_run"]["artifact_version_id"] == edit.selection["app_bundle_id"]
    assert call["status"] == edit.original["status"]
    assert edit.build.portal.record["build_runs"] == before["build_runs"]
    assert edit.saved == saved and edit.saved["status"] == 2
    assert Path(archive).read_bytes() == original_bytes
    assert edit.build.bundle.lifecycle_status == "draft"
    assert edit.build.portal.client.get(edit.path).json()["artifact_version_id"] == edit.selection["app_bundle_id"]
    edit.launch.assert_not_awaited()
    edit.pause.assert_not_awaited()
    edit.build.store.create_change_request.assert_not_awaited()
    edit.build.store.accept_build_record.assert_not_awaited()
    edit.build.store.create_build_record.assert_not_awaited()
    edit.registry.promote_build.assert_not_awaited()
    edit.registry.begin_refinement_run.assert_not_awaited()
    edit.assert_mutable.assert_called_once_with(app_id="studio", chat_id="edit-chat")


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("tamper", ["chat", "kind", "cross_app", "stale_build", "history", "duplicate_history", "validation", "archive_digest", "baseline_owner", "change_owner", "selected_contract", "staged_result"])
def test_settings_return_refuses_untrusted_or_superseded_baseline_without_write(terminal_settings, tamper):
    edit = terminal_settings
    if tamper == "chat":
        edit.body["chat_id"] = "other-chat"
    elif tamper == "kind":
        edit.body["kind"] = "subscription" if edit.kind == "branding" else "branding"
    elif tamper == "cross_app":
        edit.saved["run_build_binding"]["target_app_id"] = "foreign-app"
    elif tamper == "stale_build":
        edit.build.portal.record["current_build_run"]["build_id"] = "new-refinement"
    elif tamper == "history":
        edit.build.portal.record["build_runs"] = [edit.build.portal.record["current_build_run"]]
    elif tamper == "duplicate_history":
        edit.build.portal.record["build_runs"].append(deepcopy(edit.original))
    elif tamper == "validation":
        edit.build.bundle.app_validation_status = "failed"
    elif tamper == "archive_digest":
        archive = Path(edit.build.bundle.commit_metadata.metadata["artifact_path"])
        archive.write_bytes(archive.read_bytes() + b"changed")
    elif tamper == "baseline_owner":
        edit.build.bundle.commit_metadata.author_user_id = "bob"
    elif tamper == "change_owner":
        edit.change.created_by_user_id = "bob"
    elif tamper == "selected_contract":
        edit.saved["trigger_meta"]["settings_selection"]["artifact_version_id"] = "contract-newer"
    else:
        edit.build.portal.record["current_build_run"]["artifact_version_id"] = "new-staged-bundle"
    response = edit.build.portal.client.post(edit.return_path, json=edit.body)
    assert response.status_code == 409, response.text
    edit.registry.update_build_status.assert_not_awaited()
    edit.launch.assert_not_awaited()
    edit.pause.assert_not_awaited()


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
def test_settings_return_requires_owner_and_current_failed_session(terminal_settings):
    edit = terminal_settings
    edit.build.portal.state["user"] = "bob"
    assert edit.build.portal.client.post(edit.return_path, json=edit.body).status_code == 404
    edit.registry.update_build_status.assert_not_awaited()
    assert edit.lease_calls == []
    edit.build.portal.state["user"] = "alice"
    for status in (0, 1):
        edit.saved["status"] = status
        assert edit.build.portal.client.post(edit.return_path, json=edit.body).status_code == 409
    edit.registry.update_build_status.assert_not_awaited()


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
def test_settings_return_losing_registry_cas_does_not_report_success(terminal_settings):
    edit = terminal_settings
    before = deepcopy(edit.build.portal.record)
    edit.registry.update_build_status.side_effect = None
    edit.registry.update_build_status.return_value = {"success": False, "app": None}
    response = edit.build.portal.client.post(edit.return_path, json=edit.body)
    assert response.status_code == 409, response.text
    assert edit.registry.update_build_status.await_args.kwargs["expected_state"] == before
    assert edit.build.portal.record == before
    edit.launch.assert_not_awaited()
    edit.pause.assert_not_awaited()


@pytest.mark.parametrize("failure,expected", [("busy", 409), ("authority", 503), ("lost", 503)])
def test_settings_return_requires_an_available_owned_chat_lease(terminal_settings, monkeypatch, failure, expected):
    from mozaiksai.core.runtime.persistence import distributed_lock

    edit = terminal_settings
    before = deepcopy(edit.build.portal.record)
    if failure == "lost":
        edit.assert_mutable.side_effect = distributed_lock.ChatLeaseLostError("studio:edit-chat")
    else:
        error = (distributed_lock.LockAcquisitionError if failure == "busy"
                 else distributed_lock.ChatLockAuthorityUnavailableError)("studio:edit-chat")

        @asynccontextmanager
        async def refused_lease(**kwargs):
            assert kwargs == {"app_id": "studio", "chat_id": "edit-chat"}
            raise error
            yield

        monkeypatch.setattr(distributed_lock, "chat_execution_lease", refused_lease)
    response = edit.build.portal.client.post(edit.return_path, json=edit.body)
    assert response.status_code == expected, response.text
    assert edit.build.portal.record == before
    edit.registry.update_build_status.assert_not_awaited()
    edit.launch.assert_not_awaited()
    edit.pause.assert_not_awaited()
    if failure == "lost":
        edit.assert_mutable.assert_called_once_with(app_id="studio", chat_id="edit-chat")
    else:
        edit.assert_mutable.assert_not_called()


def test_settings_return_never_leases_a_different_chat(terminal_settings):
    edit = terminal_settings
    response = edit.build.portal.client.post(edit.return_path, json={**edit.body, "chat_id": "foreign-chat"})
    assert response.status_code == 409
    assert edit.lease_calls == []
    edit.registry.update_build_status.assert_not_awaited()
    edit.assert_mutable.assert_not_called()


def _staged_settings_bundle(edit, *, validation="passed", catalog=True):
    staged = edit.build.bundle.model_copy(deep=True, update={"id": "version-staged"})
    staged.validation_status = validation
    staged.app_validation_status = "passed" if validation == "passed" else "failed"
    staged.commit_metadata.metadata.update(build_id="edit-build", phase="refinement")
    if not catalog:
        archive = Path(staged.commit_metadata.metadata["artifact_path"]).with_name("no-catalog.zip")
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("bundle/app.json", '{"appId":"notes"}')
        staged.commit_metadata.metadata["artifact_path"] = str(archive)
        staged.files_manifest[0].sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
        staged.canonical_inputs_version = {}
    edit.build.versions[staged.id] = staged
    edit.build.portal.record["current_build_run"]["artifact_version_id"] = staged.id
    edit.build.portal.record["current_build_run"]["status"] = "review"
    edit.build.portal.record["lifecycle_state"] = "review"
    return staged


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("chat_status,expected_status", [(1, "completed"), (2, "failed")])
def test_invalid_staged_settings_keeps_terminal_review_metadata(terminal_settings, chat_status, expected_status):
    edit = terminal_settings
    edit.saved["status"] = chat_status
    _staged_settings_bundle(edit, validation="failed")
    response = edit.build.portal.client.get(edit.path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "validation_required"
    assert body["resume"]["status"] == expected_status
    assert body["resume"]["chat_id"] == "edit-chat"
    assert body["resume"]["can_return"] is False
    assert "settings_refinement" not in body
    edit.registry.update_build_status.assert_not_awaited()
    edit.pause.assert_not_awaited()
    assert edit.lease_calls == []


@pytest.mark.parametrize("chat_status,expected_status", [(1, "completed"), (2, "failed")])
def test_missing_staged_catalog_keeps_terminal_review_metadata(terminal_settings, chat_status, expected_status):
    edit = terminal_settings
    edit.saved["status"] = chat_status
    _staged_settings_bundle(edit, catalog=False)
    response = edit.build.portal.client.get(edit.path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "no_catalog"
    assert body["resume"]["status"] == expected_status
    assert body["resume"]["chat_id"] == "edit-chat"
    assert body["resume"]["can_return"] is False
    assert "settings_refinement" not in body
    edit.registry.update_build_status.assert_not_awaited()
    edit.pause.assert_not_awaited()
    assert edit.lease_calls == []


@pytest.fixture
def idle_settings_pause(terminal_settings, monkeypatch):
    """Native idle inspection uses owned reads, a lease and a content-read-only store."""
    from mozaiksai.core.adapters import ag2_knowledge_store, ag2_network_runner
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.hosts import runtime as runtime_host

    edit = terminal_settings
    edit.saved["status"] = 0
    edit.build.portal.record["lifecycle_state"] = "building"
    edit.build.portal.record["current_build_run"]["status"] = "building"
    edit.pause.return_value = False
    live = SimpleNamespace(can_rebind_model=AsyncMock(return_value=True))
    get_live = Mock(return_value=live)
    transport = SimpleNamespace(pause_background_workflow=edit.pause, get_live_ag2_workflow_run=get_live)
    monkeypatch.setattr(SimpleTransport, "get_instance", AsyncMock(return_value=transport))
    content = SimpleNamespace(**{name: AsyncMock(side_effect=AssertionError("idle inspection wrote content"))
        for name in ("write", "append", "delete", "purge_namespace")})
    store_factory = Mock(return_value=content)
    monkeypatch.setattr(ag2_knowledge_store, "MongoAG2KnowledgeStore", store_factory)
    checkpoint = AsyncMock(return_value="idle")
    monkeypatch.setattr(ag2_network_runner, "model_change_checkpoint", checkpoint)
    pm_writes = {name: AsyncMock(side_effect=AssertionError("idle inspection wrote persistence"))
        for name in ("create_chat_session", "persist_context_variables", "append_run_user_message",
                     "mark_chat_completed", "mark_chat_failed")}
    pm = SimpleNamespace(chat_has_resumable_run=AsyncMock(return_value=True), **pm_writes)
    monkeypatch.setattr(runtime_host, "persistence_manager", pm)
    return SimpleNamespace(edit=edit, pm=pm, pm_writes=pm_writes, live=live, get_live=get_live,
        transport=transport, content=content, store_factory=store_factory, checkpoint=checkpoint,
        url="/api/studio/apps/hosted-notes/refinement/pause")


def _assert_idle_pause_has_no_writes(inspect):
    edit = inspect.edit
    edit.registry.update_build_status.assert_not_awaited()
    edit.registry.begin_refinement_run.assert_not_awaited()
    edit.registry.promote_build.assert_not_awaited()
    edit.build.store.accept_build_record.assert_not_awaited()
    edit.build.store.create_build_record.assert_not_awaited()
    edit.launch.assert_not_awaited()
    for operation in inspect.pm_writes.values():
        operation.assert_not_awaited()
    for name in ("write", "append", "delete", "purge_namespace"):
        getattr(inspect.content, name).assert_not_awaited()


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("live_present", [False, True])
def test_settings_pause_confirms_native_idle_idempotently_without_writes(idle_settings_pause, live_present):
    inspect = idle_settings_pause
    edit = inspect.edit
    inspect.get_live.return_value = inspect.live if live_present else None
    before_record, before_session = deepcopy(edit.build.portal.record), deepcopy(edit.saved)
    for _ in range(2):
        response = edit.build.portal.client.post(inspect.url, json=edit.body)
        assert response.status_code == 200, response.text
        assert response.json() == {"status": "paused", "chat_id": "edit-chat"}
    assert edit.build.portal.record == before_record and edit.saved == before_session
    assert edit.lease_calls == [{"app_id": "studio", "chat_id": "edit-chat"}] * 2
    assert inspect.pm.chat_has_resumable_run.await_count == 2
    inspect.pm.chat_has_resumable_run.assert_awaited_with("edit-chat", "studio", edit.workflow)
    assert inspect.store_factory.call_count == 2
    inspect.store_factory.assert_called_with(app_id="studio", chat_id="edit-chat", read_only=True)
    assert inspect.checkpoint.await_count == 2
    inspect.checkpoint.assert_awaited_with(inspect.content, edit.workflow)
    assert inspect.live.can_rebind_model.await_count == (2 if live_present else 0)
    assert edit.assert_mutable.call_count == 2
    _assert_idle_pause_has_no_writes(inspect)


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("state", ["unstarted", "new", "busy", "live_busy"])
def test_settings_pause_refuses_unconfirmed_native_idle(idle_settings_pause, state):
    inspect = idle_settings_pause
    edit = inspect.edit
    before_record, before_session = deepcopy(edit.build.portal.record), deepcopy(edit.saved)
    if state == "unstarted":
        inspect.pm.chat_has_resumable_run.return_value = False
    elif state == "live_busy":
        inspect.live.can_rebind_model.return_value = False
    else:
        inspect.checkpoint.return_value = state
    response = edit.build.portal.client.post(inspect.url, json=edit.body)
    assert response.status_code == 409, response.text
    assert edit.build.portal.record == before_record and edit.saved == before_session
    edit.assert_mutable.assert_not_called()
    if state == "unstarted":
        inspect.store_factory.assert_not_called()
        inspect.checkpoint.assert_not_awaited()
    else:
        inspect.store_factory.assert_called_once_with(app_id="studio", chat_id="edit-chat", read_only=True)
    if state in {"new", "busy"}:
        inspect.live.can_rebind_model.assert_not_awaited()
    _assert_idle_pause_has_no_writes(inspect)


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("failure", ["no_transport", "no_persistence", "legacy_migration"])
def test_settings_pause_idle_unavailable_is_not_acknowledged(idle_settings_pause, monkeypatch, failure):
    from mozaiksai.core.transport.simple_transport import SimpleTransport
    from mozaiksai.hosts import runtime as runtime_host

    inspect = idle_settings_pause
    edit = inspect.edit
    before_record, before_session = deepcopy(edit.build.portal.record), deepcopy(edit.saved)
    if failure == "no_transport":
        monkeypatch.setattr(SimpleTransport, "get_instance", AsyncMock(return_value=None))
    elif failure == "no_persistence":
        monkeypatch.setattr(runtime_host, "persistence_manager", None)
    else:
        inspect.checkpoint.side_effect = PermissionError("checkpoint write refused by read-only store")
    response = edit.build.portal.client.post(inspect.url, json=edit.body)
    assert response.status_code == 503, response.text
    assert edit.build.portal.record == before_record and edit.saved == before_session
    edit.assert_mutable.assert_not_called()
    if failure == "no_transport":
        edit.pause.assert_not_awaited()
        assert edit.lease_calls == []
    if failure in {"no_transport", "no_persistence"}:
        inspect.checkpoint.assert_not_awaited()
        inspect.store_factory.assert_not_called()
    _assert_idle_pause_has_no_writes(inspect)


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("tamper,expected", [
    ("owner", 404), ("host", 404), ("kind", 409), ("chat", 409), ("build", 409),
    ("completed", 409), ("failed", 409), ("selection_kind", 409), ("selection_registry", 409),
])
def test_settings_pause_idle_requires_owned_exact_current_settings_before_inspection(idle_settings_pause, tamper, expected):
    inspect = idle_settings_pause
    edit = inspect.edit
    body = deepcopy(edit.body)
    if tamper == "owner":
        edit.build.portal.state["user"] = "bob"
    elif tamper == "host":
        edit.build.portal.record["chat_app_id"] = "foreign-host"
    elif tamper == "kind":
        body["kind"] = "subscription" if edit.kind == "branding" else "branding"
    elif tamper == "chat":
        body["chat_id"] = "other-chat"
    elif tamper == "build":
        edit.saved["run_build_binding"]["build_id"] = "newer-build"
    elif tamper in {"completed", "failed"}:
        edit.saved["status"] = 1 if tamper == "completed" else 2
    elif tamper == "selection_kind":
        edit.saved["trigger_meta"]["settings_selection"]["kind"] = "subscription" if edit.kind == "branding" else "branding"
    else:
        edit.saved["trigger_meta"]["settings_selection"]["build_registry_id"] = "foreign-registry"
    before_record, before_session = deepcopy(edit.build.portal.record), deepcopy(edit.saved)
    response = edit.build.portal.client.post(inspect.url, json=body)
    assert response.status_code == expected, response.text
    assert edit.build.portal.record == before_record and edit.saved == before_session
    edit.pause.assert_not_awaited()
    assert edit.lease_calls == []
    inspect.pm.chat_has_resumable_run.assert_not_awaited()
    inspect.checkpoint.assert_not_awaited()
    inspect.store_factory.assert_not_called()
    _assert_idle_pause_has_no_writes(inspect)


@pytest.mark.parametrize("boundary,tamper,expected", [
    ("lease", "owner", 404), ("lease", "host", 404), ("lease", "target", 404),
    ("lease", "registry", 404), ("lease", "top_chat", 409), ("lease", "selection", 409),
    ("checkpoint", "build", 409), ("checkpoint", "workflow", 409),
    ("checkpoint", "completed", 409), ("checkpoint", "failed", 409),
    ("checkpoint", "selection", 409), ("checkpoint", "artifact", 409),
])
def test_settings_pause_idle_rechecks_scope_status_and_selection_around_checkpoint(idle_settings_pause, monkeypatch, boundary, tamper, expected):
    from mozaiksai.core.runtime.persistence import distributed_lock

    inspect = idle_settings_pause
    edit = inspect.edit
    def change_owned_snapshot():
        record = edit.build.portal.record
        if tamper == "owner":
            record["owner_user_id"] = "bob"
        elif tamper == "host":
            record["chat_app_id"] = "foreign-host"
        elif tamper == "target":
            record["app_id"] = "foreign-target"
        elif tamper == "registry":
            record["build_registry_id"] = "foreign-registry"
        elif tamper == "top_chat":
            record["active_chat_id"] = "other-chat"
        elif tamper == "build":
            record["current_build_run"]["build_id"] = "newer-build"
        elif tamper == "workflow":
            record["current_build_run"]["active_workflow_id"] = "OtherWorkflow"
        elif tamper in {"completed", "failed"}:
            edit.saved["status"] = 1 if tamper == "completed" else 2
        elif tamper == "artifact":
            record["current_build_run"]["artifact_version_id"] = "staged-elsewhere"
        else:
            edit.saved["trigger_meta"]["settings_selection"]["artifact_version_id"] = "changed-selected-input"
    if boundary == "lease":
        @asynccontextmanager
        async def lease(**kwargs):
            assert kwargs == {"app_id": "studio", "chat_id": "edit-chat"}
            edit.lease_calls.append(kwargs)
            change_owned_snapshot()
            yield
        monkeypatch.setattr(distributed_lock, "chat_execution_lease", lease)
    else:
        async def checkpoint(store, workflow):
            assert store is inspect.content and workflow == edit.workflow
            change_owned_snapshot()
            return "idle"
        inspect.checkpoint.side_effect = checkpoint
    response = edit.build.portal.client.post(inspect.url, json=edit.body)
    assert response.status_code == expected, response.text
    edit.pause.assert_awaited_once()
    edit.assert_mutable.assert_not_called()
    if boundary == "lease":
        inspect.pm.chat_has_resumable_run.assert_not_awaited()
        inspect.checkpoint.assert_not_awaited()
        inspect.store_factory.assert_not_called()
    else:
        inspect.checkpoint.assert_awaited_once_with(inspect.content, edit.workflow)
    _assert_idle_pause_has_no_writes(inspect)


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("failure,expected", [("busy", 409), ("authority", 503), ("lost", 503)])
def test_settings_pause_idle_requires_available_owned_lease(idle_settings_pause, monkeypatch, failure, expected):
    from mozaiksai.core.runtime.persistence import distributed_lock

    inspect = idle_settings_pause
    edit = inspect.edit
    before_record, before_session = deepcopy(edit.build.portal.record), deepcopy(edit.saved)
    if failure == "lost":
        edit.assert_mutable.side_effect = distributed_lock.ChatLeaseLostError("studio:edit-chat")
    else:
        error = (distributed_lock.LockAcquisitionError if failure == "busy"
                 else distributed_lock.ChatLockAuthorityUnavailableError)("studio:edit-chat")
        @asynccontextmanager
        async def refused(**kwargs):
            assert kwargs == {"app_id": "studio", "chat_id": "edit-chat"}
            raise error
            yield
        monkeypatch.setattr(distributed_lock, "chat_execution_lease", refused)
    response = edit.build.portal.client.post(inspect.url, json=edit.body)
    assert response.status_code == expected, response.text
    assert edit.build.portal.record == before_record and edit.saved == before_session
    _assert_idle_pause_has_no_writes(inspect)
    if failure == "lost":
        edit.assert_mutable.assert_called_once_with(app_id="studio", chat_id="edit-chat")
    else:
        edit.assert_mutable.assert_not_called()
        inspect.pm.chat_has_resumable_run.assert_not_awaited()
        inspect.checkpoint.assert_not_awaited()


# The launcher saves the owned chat/refinement run before native build-start metadata.
def _settings_before_build_start(edit, monkeypatch, *, omit_cursors=False):
    from mozaiksai.core.transport.simple_transport import SimpleTransport

    record = edit.build.portal.record
    record["lifecycle_state"] = "building"
    record["current_build_run"].update(
        status="building", workflow_sequence="build", artifact_version_id=None,
        active_chat_id="edit-chat", active_workflow_id=None,
    )
    record.update(active_chat_id="edit-chat", active_workflow_id=None)
    if omit_cursors:
        record["current_build_run"].pop("active_workflow_id")
        record.pop("active_workflow_id")
    record["build_runs"][-1] = deepcopy(record["current_build_run"])
    edit.saved["status"] = 0
    transport = AsyncMock()
    monkeypatch.setattr(SimpleTransport, "get_instance", transport)
    return transport


def _assert_settings_before_build_start_has_no_effects(edit, transport):
    transport.assert_not_awaited()
    edit.pause.assert_not_awaited()
    edit.launch.assert_not_awaited()
    edit.registry.update_build_status.assert_not_awaited()
    edit.registry.promote_build.assert_not_awaited()
    edit.registry.begin_refinement_run.assert_not_awaited()
    edit.build.store.create_change_request.assert_not_awaited()
    edit.build.store.create_build_record.assert_not_awaited()
    edit.build.store.accept_build_record.assert_not_awaited()
    edit.assert_mutable.assert_not_called()
    assert edit.lease_calls == []


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("omit_cursors", [False, True], ids=["null-cursors", "absent-cursors"])
def test_settings_saved_before_build_start_resumes_exact_chat_without_pause_or_transport(
    terminal_settings, monkeypatch, omit_cursors,
):
    edit = terminal_settings
    transport = _settings_before_build_start(edit, monkeypatch, omit_cursors=omit_cursors)
    before = deepcopy(edit.build.portal.record)
    saved = deepcopy(edit.saved)

    response = edit.build.portal.client.get(edit.path)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "edit_in_progress"
    assert response.json()["resume"] == {
        "chat_id": "edit-chat", "workflow_id": edit.workflow, "app_id": "studio",
        "kind": edit.kind, "status": "in_progress", "can_return": False, "can_pause": False,
    }
    edit.registry.repo.get_owned_settings_session.assert_awaited_once_with(
        app_id="studio", owner_user_id="alice", chat_id="edit-chat",
    )
    pause = edit.build.portal.client.post(
        "/api/studio/apps/hosted-notes/refinement/pause", json=edit.body,
    )
    assert pause.status_code == 409, pause.text
    assert edit.build.portal.record == before
    assert edit.saved == saved
    _assert_settings_before_build_start_has_no_effects(edit, transport)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("location,field,value", [
    ("saved", "status", 1),
    ("saved", "status", 2),
    ("saved", "status", False),
    ("saved", "status", True),
    ("saved", "status", "0"),
    ("saved", "status", None),
    ("saved", "workflow_name", ""),
    ("saved", "workflow_name", " ThemeCapture "),
    ("saved", "workflow_name", 0),
    ("saved", "_id", "other-chat"),
    ("run", "active_workflow_id", "@matching-workflow"),
    ("record", "active_workflow_id", "@matching-workflow"),
    ("run", "active_workflow_id", "UnrelatedWorkflow"),
    ("record", "active_workflow_id", "UnrelatedWorkflow"),
    ("run", "active_workflow_id", False),
    ("record", "active_chat_id", "other-chat"),
    ("run", "active_chat_id", None),
    ("run", "artifact_version_id", "already-staged-artifact"),
    ("run", "status", "review"),
    ("record", "lifecycle_state", "needs_revision"),
    ("binding", "target_app_id", "other-app"),
    ("binding", "build_registry_id", "other-registry"),
    ("binding", "build_id", "other-build"),
    ("binding", "phase", "genesis"),
    ("selection", "kind", "@other-kind"),
    ("selection", "build_registry_id", "other-registry"),
    ("trigger_meta", "settings_selection", None),
])
async def test_settings_pre_build_start_resume_rejects_unproven_or_conflicting_state(
    terminal_settings, monkeypatch, location, field, value,
):
    from mozaiksai.hosts import studio

    edit = terminal_settings
    transport = _settings_before_build_start(edit, monkeypatch)
    targets = {
        "saved": edit.saved, "run": edit.build.portal.record["current_build_run"],
        "record": edit.build.portal.record, "binding": edit.saved["run_build_binding"],
        "selection": edit.saved["trigger_meta"]["settings_selection"],
        "trigger_meta": edit.saved["trigger_meta"],
    }
    if value == "@matching-workflow":
        value = edit.workflow
    elif value == "@other-kind":
        value = "subscription" if edit.kind == "branding" else "branding"
    targets[location][field] = value
    before = deepcopy(edit.build.portal.record)
    saved = deepcopy(edit.saved)

    assert await studio._settings_resume(edit.build.portal.record, kind=edit.kind) is None
    assert edit.build.portal.record == before
    assert edit.saved == saved
    _assert_settings_before_build_start_has_no_effects(edit, transport)


@pytest.mark.parametrize("terminal_settings", ["branding", "subscription"], indirect=True)
@pytest.mark.parametrize("actor,expected_status", [("user", 404), ("host", 403)])
def test_settings_pre_build_start_resume_still_requires_dashboard_owner_and_host(
    terminal_settings, monkeypatch, actor, expected_status,
):
    edit = terminal_settings
    transport = _settings_before_build_start(edit, monkeypatch)
    edit.build.portal.state[actor] = "foreign"
    before = deepcopy(edit.build.portal.record)
    assert edit.build.portal.client.get(edit.path).status_code == expected_status
    assert edit.build.portal.client.post(
        "/api/studio/apps/hosted-notes/refinement/pause", json=edit.body,
    ).status_code == expected_status
    edit.registry.repo.get_owned_settings_session.assert_not_awaited()
    assert edit.build.portal.record == before
    _assert_settings_before_build_start_has_no_effects(edit, transport)
