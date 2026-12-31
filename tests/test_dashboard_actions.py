"""Only persisted, authorized Overview actions are candidates for a later launch."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from mozaiksai.control_plane.contracts import HarnessDecision
from mozaiksai.core.artifacts.models import ChangeRequestDoc
from mozaiksai.core.auth.dependencies import UserPrincipal
from mozaiksai.core.dashboard import DashboardAction, load_dashboard_manifest
from mozaiksai.core.dashboard.actions import (
    OverviewActions,
    OverviewIntent,
    OverviewScope,
    OverviewSelection,
    OverviewSource,
    OverviewUnavailable,
)
from mozaiksai.core.data.models import WorkflowStatus
from mozaiksai.core.runtime.app.entitlements import ConfiguredEntitlementAdapter
from mozaiksai.core.runtime.composition.module_authority import ModuleDispatchAuthority
from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor, ModuleRequest
from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
from mozaiksai.core.runtime.persistence import PersistencePrincipal
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.session.model import (
    PendingDecisionAction,
    PendingHarnessDecision,
    RoutingDecision,
    TriggerInput,
)
from mozaiksai.core.session.router import SessionRouter
from tests.test_entitlement_verified_identity_http import (
    APP_ID,
    GATE,
    _Assignments,
    _config,
    _Reports,
)
from tests.test_session_router import _FakePersistence, _make_pack

RUN = "confirm_recommended_workflow"
EXPORT = "export_report"


@pytest.fixture
def owner():
    return UserPrincipal(
        user_id="alice", email=None, name=None, roles=[], scopes=[], raw_claims={},
        app_id="host", workspace_id="studio", tenant_id="tenant", auth_provenance="token_validated",
    )


@pytest.fixture
def source():
    manifest = load_dashboard_manifest(Path(__file__).resolve().parents[1] / "factory_app" / "app")
    overview = next(p for p in manifest.app.enabled_portals() if p.id == "overview")
    # Synthetic v1 overlay. Do not turn on a live launch in Factory's manifest.
    overview.actions = [
        DashboardAction(id=RUN, label="Review design", type="workflow", target="DesignDocs"),
        DashboardAction(id=EXPORT, label="Export report", type="module_action", target="reports.export_report"),
    ]
    scope = OverviewScope(
        host_app_id="host", dashboard_app_id="dashboard", owner_user_id="alice",
        workspace_id="studio", tenant_id="tenant", source_chat_id="original-chat",
        binding=RunBuildBinding(
            build_registry_id="registry", target_app_id=APP_ID, build_id="build", phase="refinement",
        ),
        artifact_version_id="artifact", revision_id="revision",
    )
    return OverviewSource(
        scope=scope, manifest=manifest, available_action_ids=frozenset([RUN, EXPORT]),
        free_routes=frozenset([("DesignDocs", "build")]),
    )


@pytest.fixture
async def review(monkeypatch, source):
    persistence = _FakePersistence()
    router = SessionRouter(persistence=persistence)
    pack = _make_pack()
    monkeypatch.setattr("mozaiksai.core.dashboard.actions.load_global_pack_graph", lambda: pack)
    monkeypatch.setattr("mozaiksai.core.session.router.load_global_pack_graph", lambda: pack)
    chats = await persistence._coll()
    chats._docs["value"] = {
        "app_id": "host", "user_id": "alice", "run_build_binding": {"target_app_id": APP_ID},
        "workflow_name": "ValueEngine", "status": int(WorkflowStatus.COMPLETED),
    }
    pending = PendingHarnessDecision(
        decision_id="change", decision_type="core_restart", message="Review", rationale="Reason",
        recommended_workflow_id="DesignDocs", journey_id="build", requires_confirmation=True,
        actions=[PendingDecisionAction(RUN, "Confirm", "confirm_workflow", "DesignDocs")],
        revision_id="revision", change_request_id="change",
        metadata={"build_registry_id": "registry", "source_chat_id": "original-chat"},
        trigger_payload={
            "revision_id": "revision", "change_request_id": "change",
            "refinement_request": {
                "app_id": "host", "target_app_id": APP_ID, "user_id": "alice",
                "build_family": "app_bundle", "build_record_id": "artifact",
                "raw_user_request": "Private detail",
            },
        },
    )
    await router.for_target(APP_ID).persist_revision_intent(
        trigger=TriggerInput(app_id="host", user_id="alice", trigger_source="refinement"),
        decision=RoutingDecision(
            workflow_id="DesignDocs", requested_workflow_id="DesignDocs", journey_id="build",
            context_seed={"build_mode": "revision", "change_request_id": "change", "revision_id": "revision"},
        ),
        pending_harness_decision=pending,
    )
    sessions = await persistence._coll("SessionRouterState")
    saved, = sessions._docs.values()
    baseline = {"build_record_id": "artifact", "lifecycle_status": "current", "updated_at": "2026-12-20T01:01:00.000+00:00"}
    change = ChangeRequestDoc(
        id="change", app_id=APP_ID, created_by_user_id="alice", build_family="app_bundle", build_key="app_bundle",
        build_record_id="artifact", raw_user_request="Private detail", classification="core",
        refinement_request=pending.trigger_payload["refinement_request"],
        change_intent={"change_class": "core", "rationale": "Start again."},
        impact_set={"workflow_sequence": "build"},
        router_decision={
            "workflow_id": "DesignDocs", "workflow_sequence": "build", "requested_workflow_id": None,
            "execution_mode": "harness_decision", "rerouted_by_dependency": False,
            "baseline_state": baseline.copy(), "harness_decision": HarnessDecision(
                decision_type="core_restart", message="Review", rationale="Reason",
                recommended_workflow_id="DesignDocs", requires_confirmation=True,
                actions=[asdict(pending.actions[0])],
            ).model_dump(),
        },
    )
    monkeypatch.setattr("mozaiksai.core.dashboard.actions.get_platform_hooks", PlatformHookRegistry)
    load = AsyncMock(return_value=replace(source, change=change, baseline_state=baseline))
    return OverviewActions(host_app_id="host", router=router, persistence=persistence, load=load), load, saved, chats._docs


def _selection(projection):
    return OverviewSelection(action_id=projection.action_id, version=projection.version)


@pytest.mark.parametrize("field", ["target", "workflow_id", "params", "context", "user_id", "version", "accepted"])
def test_model_cannot_supply_dispatch_or_approval(field):
    with pytest.raises(ValidationError):
        OverviewIntent.model_validate({"action_id": RUN, field: "override"})


async def test_information_has_no_lookup_or_dispatch(owner, review):
    actions, load, saved, chats = review
    before = deepcopy((saved, chats))
    assert await actions.propose(owner, "dashboard", OverviewIntent(action_id=None)) is None
    load.assert_not_called()
    assert before == (saved, chats)


@pytest.mark.parametrize("kind,target", [("workflow", "DesignDocs"), ("workflow_sequence", "build")])
async def test_real_router_and_persisted_decision_are_read_only(owner, source, review, kind, target):
    actions, load, saved, chats = review
    before = deepcopy((saved, chats))
    action = next(p for p in source.manifest.app.portals if p.id == "overview").actions[0]
    action.type, action.target = kind, target
    proposal = await actions.propose(owner, "dashboard", OverviewIntent(action_id=RUN))
    assert proposal.model_dump() == {
        "action_id": RUN, "type": kind, "label": "Review design",
        "requires_confirmation": True, "version": proposal.version,
    }
    assert await actions.revalidate(owner, "dashboard", _selection(proposal)) == proposal
    assert load.await_count == 2
    assert before == (saved, chats)


async def test_run_choice_is_server_bound_and_still_requires_confirmation(owner, review):
    actions, load, saved, _ = review
    source = load.return_value
    action_id = "run_recommended_workflow"
    portal = next(p for p in source.manifest.app.portals if p.id == "overview")
    portal.actions[0].id = action_id
    recorded = source.change.router_decision["harness_decision"]
    for decision in (recorded, saved["pending_harness_decision"]):
        decision.update(decision_type="fallback_workflow", requires_confirmation=False)
        decision["actions"][0].update(action_id=action_id, action_type="run_workflow")
    load.return_value = replace(source, available_action_ids=frozenset([action_id]))
    proposal = await actions.propose(owner, "dashboard", OverviewIntent(action_id=action_id))
    assert proposal.requires_confirmation
    snapshot = await actions.revalidate_for_claim(owner, "dashboard", _selection(proposal))
    assert (snapshot.decision_type, snapshot.action_type) == ("fallback_workflow", "run_workflow")
    assert snapshot.projection == proposal
    assert await actions.revalidate(owner, "dashboard", _selection(proposal)) == proposal


@pytest.mark.parametrize("field", ["user_id", "app_id", "workspace_id", "tenant_id", "chat_id", "auth_provenance"])
async def test_foreign_actor_cannot_propose_or_confirm(owner, review, field):
    actions = review[0]
    intent = OverviewIntent(action_id=RUN)
    proposal = await actions.propose(owner, "dashboard", intent)
    foreign = replace(owner, **{field: "other"})
    with pytest.raises(OverviewUnavailable):
        await actions.propose(foreign, "dashboard", intent)
    with pytest.raises(OverviewUnavailable):
        await actions.revalidate(foreign, "dashboard", _selection(proposal))
    with pytest.raises(OverviewUnavailable):
        await actions.revalidate_for_claim(foreign, "dashboard", _selection(proposal))


@pytest.mark.parametrize("mutation", [
    "dashboard", "registry", "build", "artifact", "target_app", "source_chat", "action_removed",
    "paid_workflow", "absent", "disabled", "duplicate", "unsupported", "overrides",
    "revision", "change", "consumed", "foreign_origin", "other_action", "ambiguous", "changed_body",
    "old_pack", "dependency", "version", "unavailable", "opaque_drift", "wrong_change_owner", "absent_change",
    "extra_payload", "context", "message", "stored_route", "stored_choice", "forged_scope", "baseline_drift", "lifecycle", "chat_prereq",
])
async def test_recheck_rejects_changed_authority_and_never_consumes(owner, review, mutation, monkeypatch):
    actions, load, saved, chats = review
    source = load.return_value
    intent = OverviewIntent(action_id=RUN)
    proposal = await actions.propose(owner, "dashboard", intent)
    selection = _selection(proposal)
    portal = next(p for p in source.manifest.app.portals if p.id == "overview")
    pending = saved["pending_harness_decision"]
    scope = source.scope
    match mutation:
        case "wrong_change_owner":
            source.change.created_by_user_id = "peer"
        case "absent_change":
            load.return_value = replace(source, change=None)
        case "extra_payload":
            pending["trigger_payload"]["coding_request"] = {"scope": "other"}
        case "context":
            pending["context_variables"]["workflow_id"] = "ValueEngine"
        case "message":
            pending["message"] = "An unrelated decision"
        case "stored_route":
            source.change.router_decision["workflow_sequence"] = "full_rebuild"
        case "stored_choice":
            source.change.router_decision["harness_decision"]["actions"].clear()
        case "forged_scope":
            pending["selected_paths"] = ["other.py"]
        case "baseline_drift":
            source.baseline_state["updated_at"] = "2026-12-21T12:00:00.000+00:00"
        case "lifecycle":
            source.change.router_decision["execution_mode"] = "workflow"
        case "chat_prereq":
            async def denied(self, app, user, workflow, persistence):
                assert (app, user, workflow) == ("host", "alice", "DesignDocs")
                return False, "Denied"
            monkeypatch.setattr(PlatformHookRegistry, "call_chat_prereqs", denied)
        case "dashboard" | "artifact" | "source_chat":
            name = {"dashboard": "dashboard_app_id", "artifact": "artifact_version_id", "source_chat": "source_chat_id"}[mutation]
            load.return_value = replace(source, scope=scope.model_copy(update={name: "other"}))
        case "registry" | "build" | "target_app":
            name = {"registry": "build_registry_id", "build": "build_id", "target_app": "target_app_id"}[mutation]
            binding = scope.binding.model_copy(update={name: "other"})
            load.return_value = replace(source, scope=scope.model_copy(update={"binding": binding}))
        case "action_removed":
            load.return_value = replace(source, available_action_ids=frozenset())
        case "paid_workflow":
            load.return_value = replace(source, free_routes=frozenset())
        case "absent":
            portal.actions.clear()
        case "disabled":
            portal.enabled = False
        case "duplicate":
            portal.panels[0].actions.append(portal.actions[0])
        case "unsupported":
            portal.actions[0].type = "route"
            portal.actions[0].target = "/arbitrary"
        case "overrides":
            portal.actions[0].context["target_app_id"] = "other"
        case "revision":
            saved["active_revision_id"] = "other"
        case "change":
            saved["active_change_request_id"] = "other"
        case "consumed":
            saved["pending_harness_decision"] = None
        case "foreign_origin":
            pending["trigger_payload"]["refinement_request"]["target_app_id"] = "other"
        case "other_action":
            pending["actions"][0]["workflow_id"] = "ValueEngine"
        case "ambiguous":
            pending["actions"].append(deepcopy(pending["actions"][0]))
        case "changed_body":
            pending["trigger_payload"]["refinement_request"]["raw_user_request"] = "different"
        case "old_pack":
            saved.update(journey_instance_id="instance", journey_registry_digest="old")
        case "dependency":
            chats["value"]["run_build_binding"]["target_app_id"] = "other"
        case "opaque_drift":
            pending["metadata"]["review_note"] = "modified"
        case "version":
            selection = OverviewSelection(action_id=RUN, version="0" * 64)
        case "unavailable":
            load.return_value = None
    before = deepcopy((saved, chats))
    with pytest.raises(OverviewUnavailable):
        await actions.revalidate(owner, "dashboard", selection)
    with pytest.raises(OverviewUnavailable):
        await actions.revalidate_for_claim(owner, "dashboard", selection)
    if mutation not in {"version", "build"}:
        with pytest.raises(OverviewUnavailable):
            await actions.propose(owner, "dashboard", intent)
    assert before == (saved, chats)


@pytest.mark.parametrize("mutation", ["assignment", "permission", "no_adapter", "wrong_owner", "wrong_app", "bypass", "gate_removed", "different_gate", "missing_capability", "descriptor", "needs_input"])
async def test_module_checks_actual_permissions_and_plan_on_both_reads(owner, review, source, monkeypatch, mutation):
    actions, load, _, _ = review
    rows, reports = _Assignments(), _Reports()
    checker = ConfiguredEntitlementAdapter(config=_config(workspace_store=True), collection_resolver=lambda _: rows)
    audit = AsyncMock()
    monkeypatch.setattr(ModuleExecutor, "_emit_dispatch_audit", audit)

    def executor(adapter):
        result = ModuleExecutor(entitlement_checker=adapter)
        result.register(
            "reports", reports, action_method_map={EXPORT: EXPORT},
            action_permissions={EXPORT: ["export"]}, action_entitlements={EXPORT: GATE},
        )
        return result

    request = ModuleRequest(
        module="reports", action=EXPORT, app_id=APP_ID, user_id="alice", workspace_id="studio", tenant_id="tenant",
        authority=ModuleDispatchAuthority("authenticated_user", "enforce", "review", "alice", ("export",)),
        persistence_principal=PersistencePrincipal("alice", workspace_id="studio", tenant_id="tenant"),
    )
    live = replace(source, module_executor=executor(checker), module_request=request, expected_capability=GATE)
    load.return_value = live
    intent = OverviewIntent(action_id=EXPORT)
    rows.add(user_id="alice", workspace_id="studio")
    proposal = await actions.propose(owner, "dashboard", intent)
    assert await actions.revalidate(owner, "dashboard", _selection(proposal)) == proposal
    with pytest.raises(OverviewUnavailable):
        await actions.revalidate_for_claim(owner, "dashboard", _selection(proposal))
    match mutation:
        case "gate_removed":
            # An action that lost its dynamic adapter must not silently become free.
            naked = ModuleExecutor()
            naked.register("reports", reports, action_method_map={EXPORT: EXPORT})
            load.return_value = replace(live, module_executor=naked)
        case "different_gate":
            load.return_value = replace(live, expected_capability="reports.view")
        case "missing_capability":
            load.return_value = replace(live, expected_capability=None)
        case "needs_input":
            live.module_executor.register(
                "reports", reports, action_method_map={EXPORT: EXPORT}, action_entitlements={EXPORT: GATE},
                action_schemas={EXPORT: {"input": {"type": "object", "required": ["record_id"]}}},
            )
        case "descriptor":
            class Unsafe:
                @property
                def export_report(self):
                    pytest.fail("A projection must not invoke a descriptor")
            live.module_executor.register(
                "reports", Unsafe(), action_method_map={EXPORT: EXPORT}, action_entitlements={EXPORT: GATE},
            )
        case "assignment":
            rows.rows.clear()
        case "permission":
            request.authority = replace(request.authority, permissions=())
        case "no_adapter":
            load.return_value = replace(live, module_executor=executor(None))
        case "wrong_owner":
            request.persistence_principal = replace(request.persistence_principal, user_id="peer")
        case "wrong_app":
            request.app_id = "other"
        case "bypass":
            request.authority = ModuleDispatchAuthority("framework_internal", "trusted_bypass", "test", "alice")
    with pytest.raises(OverviewUnavailable):
        await actions.revalidate(owner, "dashboard", _selection(proposal))
    with pytest.raises(OverviewUnavailable):
        await actions.propose(owner, "dashboard", intent)
    audit.assert_not_called()
    assert reports.calls == 0


async def test_exact_private_snapshot_is_detached_and_uses_one_fresh_read(owner, review, monkeypatch):
    actions, load, saved, chats = review
    view = await actions.propose(owner, "dashboard", OverviewIntent(action_id=RUN))
    before = deepcopy((saved, chats))
    pending = deepcopy(saved["pending_harness_decision"])
    pending["created_at"] = pending["created_at"].isoformat()
    # Capture the exact validated read, never obtain a second, unvalidated one after checking.
    original = SessionRouter.get_session_snapshot
    reads = []

    async def capture(router, **kwargs):
        reads.append(await original(router, **kwargs))
        return reads[-1]

    monkeypatch.setattr(SessionRouter, "get_session_snapshot", capture)
    result = await actions.revalidate_for_claim(owner, "dashboard", _selection(view))
    assert len(reads) == 1 and load.await_count == 2
    assert before == (saved, chats)
    assert result.projection == view and result.scope == load.return_value.scope
    assert result.scope is not load.return_value.scope
    assert result.session_id == saved["_id"]
    assert result.session_updated_at == saved["updated_at"].isoformat()
    assert result.current_chat_id == saved["current_chat_id"]
    assert result.journey_instance_id == saved["journey_instance_id"]
    assert (result.decision_id, result.change_request_id) == ("change", "change")
    assert (result.decision_type, result.action_type) == ("core_restart", "confirm_workflow")
    assert (result.workflow_id, result.journey_id) == ("DesignDocs", "build")
    assert result.registry_digest == _make_pack().registry_digest()
    assert result.required_protection == "overview_workflow"
    assert result.expected_pending_decision == pending
    assert "Private detail" not in repr(result)
    assert "Private detail" not in view.model_dump_json()
    with pytest.raises(FrozenInstanceError):
        result.decision_id = "changed"
    with pytest.raises(ValidationError):
        result.scope.binding.target_app_id = "other"
    result.expected_pending_decision["actions"][0]["metadata"]["override"] = True
    reads[0]["pending_harness_decision"]["trigger_payload"].clear()
    assert result.expected_pending_decision == pending


@pytest.mark.parametrize("field", [
    "scope", "session_id", "required_protection", "decision_type", "expected_pending_decision", "registry_digest",
])
def test_no_confirmation_authority_on_wire(field):
    with pytest.raises(ValidationError):
        OverviewSelection.model_validate({"action_id": RUN, "version": "0" * 64, field: "supplied"})


@pytest.mark.parametrize("case", ["kind", "flag", "no_origin", "transition", "redirect", "inputs", "journey"])
async def test_only_exact_studio_continuations_produce_private_snapshots(owner, review, monkeypatch, case):
    actions, load, saved, chats = review
    source = load.return_value
    pending = saved["pending_harness_decision"]
    if case in {"kind", "flag"}:
        for decision in (source.change.router_decision["harness_decision"], pending):
            if case == "kind":
                decision["decision_type"] = "clarify_scope"
            else:
                decision["requires_confirmation"] = False
    elif case == "no_origin":
        pending["metadata"]["source_chat_id"] = None
        load.return_value = replace(source, scope=source.scope.model_copy(update={"source_chat_id": None}))
    elif case == "transition":
        saved["pending_transition_id"] = "existing"
    view = await actions.propose(owner, "dashboard", OverviewIntent(action_id=RUN))
    if case in {"redirect", "inputs", "journey"}:
        decision = RoutingDecision(
            workflow_id="DesignDocs", requested_workflow_id="DesignDocs",
            journey_id="other" if case == "journey" else "build", rerouted_by_dependency=case == "redirect",
            context_seed={"inputs": "unbound"} if case == "inputs" else {},
        )
        monkeypatch.setattr(SessionRouter, "route_trigger", AsyncMock(return_value=decision))
    before = deepcopy((saved, chats))
    with pytest.raises(OverviewUnavailable):
        await actions.revalidate_for_claim(owner, "dashboard", _selection(view))
    assert before == (saved, chats)
