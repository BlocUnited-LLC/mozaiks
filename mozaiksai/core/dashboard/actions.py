"""Read-only Overview actions. Neither projection nor revalidation grants a launch."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from mozaiksai.core.artifacts.models import ChangeRequestDoc, RefinementRequestPayload
from mozaiksai.core.auth.dependencies import UserPrincipal
from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor, ModuleRequest
from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
from mozaiksai.core.session.build_binding import BuildIdentity, RunBuildBinding
from mozaiksai.core.session.model import RoutingDecision, SessionLifecycle, TriggerInput
from mozaiksai.core.session.persistence import SessionStateStore
from mozaiksai.core.session.router import SessionRouter
from mozaiksai.core.session.trigger_routing import TriggerRoutingContribution
from mozaiksai.core.workflow.pack.config import load_global_pack_graph

from .manifest import DashboardAction, DashboardManifest

ActionId = Annotated[str, Field(min_length=1, max_length=128)]


class OverviewIntent(BaseModel):
    """The only model input. An informational response has no action."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    action_id: ActionId | None


class OverviewSelection(BaseModel):
    """Untrusted reference to the review the user saw, never a bearer grant."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    action_id: ActionId
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class OverviewProjection(OverviewSelection):
    label: str
    type: Literal["workflow", "workflow_sequence", "module_action"]
    requires_confirmation: Literal[True] = True


class OverviewScope(BaseModel):
    """Fresh, unique, host-owned registry and baseline resolution, never request data."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    host_app_id: BuildIdentity
    dashboard_app_id: BuildIdentity
    owner_user_id: str = Field(min_length=1)
    tenant_id: str | None
    workspace_id: str | None
    binding: RunBuildBinding
    artifact_version_id: BuildIdentity
    revision_id: BuildIdentity | None
    source_chat_id: BuildIdentity | None


@dataclass(frozen=True)
class OverviewSource:
    """Host must reload permissions, mounted manifest and target runtime on each read."""

    scope: OverviewScope
    manifest: DashboardManifest
    available_action_ids: frozenset[str]
    # Positive permission for (workflow, journey). Paid launches have no grant (#770).
    free_routes: frozenset[tuple[str, str]] = frozenset()
    # The host verifies lineage via _require_unchanged_confirmation_baseline
    # and supplies _baseline_state for the *current* owned artifact.
    change: ChangeRequestDoc | None = None
    baseline_state: dict[str, str | None] | None = None
    expected_capability: str | None = None
    module_executor: ModuleExecutor | None = None
    module_request: ModuleRequest | None = None


@dataclass(frozen=True, slots=True, repr=False)
class OverviewWorkflowSnapshot:
    """Private comparison input only. Never deserialize from a request or return to a client.

    The claim writer must independently require protection for this exact decision
    and atomically compare fresh persisted state. This object cannot authorize a launch.
    """

    scope: OverviewScope
    projection: OverviewProjection
    session_id: str
    session_updated_at: str
    current_chat_id: str | None
    journey_instance_id: str | None
    decision_id: str
    change_request_id: str
    decision_type: str
    action_type: str
    workflow_id: str
    journey_id: str
    registry_digest: str
    _pending_json: bytes
    required_protection: Literal["overview_workflow"] = field(default="overview_workflow", init=False)

    @property
    def expected_pending_decision(self) -> dict:
        """Independent router-format copy, including the original ISO timestamp, never a BSON filter."""
        return cast(dict, json.loads(self._pending_json))


@dataclass(frozen=True, slots=True, repr=False)
class _WorkflowRead:
    session: dict
    route: RoutingDecision
    evidence: dict


class OverviewUnavailable(ValueError):
    """Reject without revealing another app's actions or a private decision payload."""


def _action(manifest: DashboardManifest, action_id: str) -> DashboardAction:
    portals = [p for p in manifest.app.enabled_portals() if p.id == "overview"]
    if len(portals) != 1:
        raise OverviewUnavailable
    portal = portals[0]
    candidates = [*portal.actions, *(a for panel in portal.panels for a in panel.actions)]
    matches = [a for a in candidates if a.id == action_id]
    if len(matches) != 1 or matches[0].params or matches[0].context:
        raise OverviewUnavailable
    return matches[0]


async def _module_access(source: OverviewSource, action: DashboardAction) -> str:
    scope, request = source.scope, source.module_request
    if request is None or source.module_executor is None or not source.expected_capability:
        raise OverviewUnavailable
    actor = request.persistence_principal
    if (
        actor is None or actor.source != "authenticated"
        or request.authority.kind != "authenticated_user"
        or request.authority.permission_mode != "enforce"
        or request.authority.actor_id != scope.owner_user_id
        or actor.user_id != scope.owner_user_id or request.user_id != actor.user_id
        or actor.tenant_id != scope.tenant_id or request.tenant_id != actor.tenant_id
        or actor.workspace_id != scope.workspace_id or request.workspace_id != actor.workspace_id
        or request.app_id != scope.binding.target_app_id
        or action.target.split(".") != [request.module, request.action]
        or request.params
    ):
        raise OverviewUnavailable
    result = await source.module_executor.check_access(request, expected_capability=source.expected_capability)
    if not result.success or result.capability_id != source.expected_capability:
        raise OverviewUnavailable
    return result.capability_id


def _recorded_proposal(source: OverviewSource, pending: dict) -> dict:
    scope = source.scope
    workflow, journey = pending["recommended_workflow_id"], pending["journey_id"]
    # The pending session is not the authority for the proposal. Confirm the
    # original choice and baseline against the independently stored change.
    change = source.change
    if change is None or not source.baseline_state:
        raise OverviewUnavailable
    recorded = change.router_decision
    proposed = recorded.get("harness_decision")
    payload = pending["trigger_payload"]
    # Only the three fields produced by ordinary Studio confirmations are
    # bound to this review. Never forward unverified context or overrides.
    if pending["context_variables"] or set(payload) != {"refinement_request", "change_request_id", "revision_id"}:
        raise OverviewUnavailable
    origin = RefinementRequestPayload.model_validate(payload.get("refinement_request"))
    if (
        change.id != pending["change_request_id"] or change.id != pending["decision_id"]
        or change.created_by_user_id != scope.owner_user_id
        or change.app_id != scope.binding.target_app_id
        or change.build_record_id != scope.artifact_version_id
        or source.baseline_state.get("build_record_id") != scope.artifact_version_id
        or recorded.get("baseline_state") != source.baseline_state
        or recorded.get("execution_mode") != "harness_decision"
        or recorded.get("workflow_id") != workflow or recorded.get("workflow_sequence") != journey
        or recorded.get("requested_workflow_id") != pending["requested_workflow_id"]
        or recorded.get("rerouted_by_dependency") is not False
        or not isinstance(proposed, dict)
        or pending["metadata"] != {
            **proposed.get("metadata", {}), "build_registry_id": scope.binding.build_registry_id,
            "source_chat_id": scope.source_chat_id,
        }
        or any(proposed.get(k) != pending[k] for k in (
            "decision_type", "message", "rationale", "confidence", "clarification_question",
            "recommended_workflow_id", "actions", "selected_paths", "requires_confirmation",
        ))
        or origin != change.refinement_request or origin.build_family != change.build_family
        or origin.raw_user_request != change.raw_user_request
        or origin.app_id != scope.host_app_id or origin.user_id != scope.owner_user_id
        or origin.target_app_id != scope.binding.target_app_id
        or origin.build_record_id != scope.artifact_version_id
        or payload.get("change_request_id") != change.id
        or payload.get("revision_id") != scope.revision_id
    ):
        raise OverviewUnavailable
    return recorded


async def _workflow_review(
    router: SessionRouter, source: OverviewSource, action: DashboardAction, persistence: AG2PersistenceManager,
) -> _WorkflowRead:
    scope = source.scope
    scoped = router.for_target(scope.binding.target_app_id)
    snapshot = await scoped.get_session_snapshot(app_id=scope.host_app_id, user_id=scope.owner_user_id)
    pending = snapshot["pending_harness_decision"]
    if (
        not pending or snapshot["lifecycle_state"] != SessionLifecycle.AWAITING_DECISION
        or snapshot["app_id"] != scope.host_app_id or snapshot["user_id"] != scope.owner_user_id
        or snapshot["target_app_id"] != scope.binding.target_app_id
        or not scope.revision_id or snapshot["active_revision_id"] != scope.revision_id
        or pending["revision_id"] != scope.revision_id or not pending["change_request_id"]
        or snapshot["active_change_request_id"] != pending["change_request_id"]
        or pending["trigger_source"] != "refinement"
    ):
        raise OverviewUnavailable
    workflow, journey = pending["recommended_workflow_id"], pending["journey_id"]
    choice = [a for a in pending["actions"] if a["action_id"] == action.id]
    kinds = {"confirm_recommended_workflow": "confirm_workflow", "run_recommended_workflow": "run_workflow"}
    if (
        not workflow or not journey or (workflow, journey) not in source.free_routes
        or action.target != (workflow if action.type == "workflow" else journey)
        or len(choice) != 1 or choice[0]["workflow_id"] != workflow
        or choice[0]["action_type"] != kinds.get(action.id)
    ):
        raise OverviewUnavailable
    recorded = _recorded_proposal(source, pending)
    allowed, _ = await get_platform_hooks().call_chat_prereqs(
        scope.host_app_id, scope.owner_user_id, workflow, persistence,
    )
    if not allowed:
        raise OverviewUnavailable
    pack = load_global_pack_graph()
    if pack is None:
        raise OverviewUnavailable
    digest = pack.registry_digest()
    if snapshot["journey_instance_id"] and snapshot["journey_registry_digest"] != digest:
        raise OverviewUnavailable
    # Supply the exact server choice. No classifier, build allocation or session writes.
    route = await scoped.route_trigger(
        TriggerInput(
            app_id=scope.host_app_id, user_id=scope.owner_user_id, trigger_source="refinement",
            workflow_id=workflow, journey_id=journey,
        ),
        contribution=TriggerRoutingContribution(
            workflow_id=workflow, journey_id=journey, require_exact_route=True,
        ),
        persist=False,
    )
    return _WorkflowRead(snapshot, route, {"registry": digest, "pending": pending, "proposal": recorded})


class OverviewActions:
    def __init__(
        self, *, host_app_id: str, router: SessionRouter, persistence: AG2PersistenceManager,
        load: Callable[[UserPrincipal, str, str], Awaitable[OverviewSource | None]],
    ) -> None:
        self._host = host_app_id
        self._router = router
        self._persistence = persistence
        self._load = load

    async def propose(
        self, principal: UserPrincipal, dashboard_app_id: str, intent: OverviewIntent,
    ) -> OverviewProjection | None:
        if intent.action_id is None:
            return None
        projection, _, _ = await self._resolve(principal, dashboard_app_id, intent.action_id)
        return projection

    async def _resolve(
        self, principal: UserPrincipal, dashboard_app_id: str, action_id: str,
    ) -> tuple[OverviewProjection, OverviewScope, _WorkflowRead | None]:
        if not principal.is_authenticated or principal.app_id not in (None, self._host):
            raise OverviewUnavailable
        source = await self._load(principal, dashboard_app_id, action_id)
        if source is None or action_id not in source.available_action_ids:
            raise OverviewUnavailable
        scope = source.scope
        if (
            scope.host_app_id != self._host or scope.dashboard_app_id != dashboard_app_id
            or scope.owner_user_id != principal.user_id or scope.tenant_id != principal.tenant_id
            or scope.workspace_id != principal.workspace_id
            or (principal.chat_id is not None and principal.chat_id != scope.source_chat_id)
        ):
            raise OverviewUnavailable
        action = _action(source.manifest, action_id)
        workflow = None
        try:
            evidence: dict
            if action.type == "module_action":
                evidence = {"capability": await _module_access(source, action)}
            elif action.type in ("workflow", "workflow_sequence"):
                workflow = await _workflow_review(self._router, source, action, self._persistence)
                evidence = workflow.evidence
            else:
                raise OverviewUnavailable
            # Pin the entire review, including opaque decision fields, without exposing them.
            snapshot = json.dumps(
                [scope.model_dump(mode="json"), action.model_dump(mode="json"), evidence],
                sort_keys=True, separators=(",", ":"), allow_nan=False,
            )
        except (TypeError, ValueError):
            raise OverviewUnavailable from None
        projection = OverviewProjection(
            action_id=action.id, type=action.type, label=action.label,
            version=hashlib.sha256(snapshot.encode()).hexdigest(),
        )
        return projection, scope, workflow

    async def revalidate(
        self, principal: UserPrincipal, dashboard_app_id: str, selection: OverviewSelection,
    ) -> OverviewProjection:
        """Repeat every check at the execution boundary. Do not consume or dispatch."""
        current = await self.propose(
            principal, dashboard_app_id, OverviewIntent(action_id=selection.action_id),
        )
        if current is None or current.version != selection.version:
            raise OverviewUnavailable
        return current

    async def revalidate_for_claim(
        self, principal: UserPrincipal, dashboard_app_id: str, selection: OverviewSelection,
    ) -> OverviewWorkflowSnapshot:
        """Host-only. Capture the same read that passed review, without consuming it."""
        view, scope, workflow = await self._resolve(principal, dashboard_app_id, selection.action_id)
        if workflow is None or view.version != selection.version or not scope.source_chat_id:
            raise OverviewUnavailable
        session, route = workflow.session, workflow.route
        pending = workflow.evidence["pending"]
        choice = next(a for a in pending["actions"] if a["action_id"] == view.action_id)
        # Only the persisted refinement continuations emitted by Studio. A
        # transition or a producer-input handoff needs its own approval contract.
        if (
            (pending["decision_type"], view.action_id, pending["requires_confirmation"]) not in {
                ("core_restart", "confirm_recommended_workflow", True),
                ("fallback_workflow", "run_recommended_workflow", False),
            }
            or session["session_id"] != SessionStateStore.session_id_for_scope(
                scope.host_app_id, scope.owner_user_id, scope.binding.target_app_id,
            )
            or session["pending_transition_id"] is not None or route.context_seed
            or route.rerouted_by_dependency or route.unmet_dependency is not None
            or route.workflow_id != pending["recommended_workflow_id"]
            or route.requested_workflow_id != route.workflow_id
            or not route.journey_id or route.journey_id != pending["journey_id"]
        ):
            raise OverviewUnavailable
        return OverviewWorkflowSnapshot(
            scope=scope.model_copy(deep=True), projection=view,
            session_id=session["session_id"], session_updated_at=session["updated_at"],
            current_chat_id=session["current_chat_id"], journey_instance_id=session["journey_instance_id"],
            decision_id=pending["decision_id"], change_request_id=pending["change_request_id"],
            decision_type=pending["decision_type"], action_type=choice["action_type"],
            workflow_id=route.workflow_id, journey_id=route.journey_id,
            registry_digest=workflow.evidence["registry"],
            _pending_json=json.dumps(pending, separators=(",", ":"), allow_nan=False).encode(),
        )
