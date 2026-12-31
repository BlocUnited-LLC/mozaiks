"""Trusted Studio adapter for a stock, explicitly free full-rebuild review."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from mozaiksai.control_plane import FirstPartyHarnessDecisionPolicy, RefinementTriggerRouteResolver
from mozaiksai.core.artifacts import ChangeClassification
from mozaiksai.core.artifacts.store import BuildRecordStore
from mozaiksai.core.auth.dependencies import UserPrincipal
from mozaiksai.core.dashboard.actions import OverviewSource, OverviewUnavailable, _action
from mozaiksai.core.session.model import (
    PendingDecisionAction,
    PendingHarnessDecision,
    RoutingDecision,
    SessionLifecycle,
    TriggerInput,
)
from mozaiksai.core.session.overview import OverviewTurn
from mozaiksai.core.usage.context import AuxiliaryUsageContext
from mozaiksai.hosts.overview_artifacts import applicable_families, rebuild_evidence
from mozaiksai.hosts.overview_producer import AdmittedProposal
from mozaiksai.hosts.studio_overview import OverviewHost

_ACTION = "confirm_recommended_workflow"
_ROUTE = ("ValueEngine", "full_rebuild")


@dataclass(frozen=True)
class FactoryAdmission:
    """The host supplies fresh authorized selection and a configured resolver.

    No model-provided route or client-supplied build reference is an input.
    The change is recorded independently before the single protected write.
    """

    host: OverviewHost
    select: Callable[[UserPrincipal, str], Awaitable[OverviewSource]]
    resolver: RefinementTriggerRouteResolver
    store: BuildRecordStore

    async def _selection(self, actor: UserPrincipal, dashboard: str, turn: OverviewTurn):
        from mozaiksai.hosts.studio import _baseline_state

        origin = self.host.for_chat(actor, dashboard, turn.chat_id)
        record = await origin._owner()
        selected = await self.select(actor, dashboard)
        scope = selected.scope
        action = _action(selected.manifest, _ACTION)
        if (scope.host_app_id != self.host.host_app_id or scope.dashboard_app_id != dashboard
                or scope.owner_user_id != actor.user_id or scope.workspace_id != actor.workspace_id
                or scope.tenant_id != actor.tenant_id or not scope.revision_id
                or not scope.source_chat_id or scope.source_chat_id == turn.chat_id
                or turn.user_id != actor.user_id or turn.app_id != scope.host_app_id
                or scope.binding.build_registry_id != turn.registry_id
                or record["build_registry_id"] != turn.registry_id or record["app_id"] != scope.binding.target_app_id
                or _ACTION not in selected.available_action_ids or _ROUTE not in selected.free_routes
                or action.type != "workflow_sequence" or action.target != _ROUTE[1] or not action.requires_confirmation):
            raise OverviewUnavailable
        await origin._historical_source(scope)
        bundle = await self.host.load_artifact(app_id=scope.binding.target_app_id, build_record_id=scope.artifact_version_id)
        if not bundle or _baseline_state(bundle) != selected.baseline_state:
            raise OverviewUnavailable
        evidence = await rebuild_evidence(scope, self.host.load_artifact)
        return selected, bundle, evidence

    async def __call__(self, actor: UserPrincipal, dashboard: str, turn: OverviewTurn,
                       subject: Callable[[], UserPrincipal]) -> AdmittedProposal:
        selected, bundle, evidence = await self._selection(actor, dashboard, turn)
        scope = selected.scope
        request = self.resolver.request_from_payload(
            usage_context=AuxiliaryUsageContext(
                app_id=turn.app_id, user_id=actor.user_id,
                tenant_id=actor.tenant_id, workspace_id=actor.workspace_id,
            ),
            payload={"refinement_request": {
                "build_family": "app_bundle", "build_key": bundle.build_key, "build_record_id": bundle.id,
                "raw_user_request": turn.question, "extra": {
                    "canonical_inputs_version": bundle.canonical_inputs_version,
                    "files_manifest": [entry.model_dump(mode="python") for entry in bundle.files_manifest],
                },
            }},
            app_id=turn.app_id, target_app_id=scope.binding.target_app_id, user_id=turn.user_id,
        )
        if not request or request.raw_user_request != turn.question:
            raise OverviewUnavailable
        if subject() != actor:
            raise OverviewUnavailable
        route = await self.resolver.route(request)
        policy = FirstPartyHarnessDecisionPolicy().for_workflow_route(route)
        families = self.host.check_harness()
        if (not policy or not route.is_full_restart or route.change_class != "core"
                or not route.impact_set.requires_rebuild or (route.workflow_id, route.workflow_sequence) != _ROUTE
                or route.impact_set.workflow_sequence != _ROUTE[1]
                or set(route.impact_set.affected_declarative_families) != set(families)
                or policy.decision_type != "core_restart" or not policy.requires_confirmation
                or policy.recommended_workflow_id != _ROUTE[0]
                or [(a.action_id, a.action_type, a.workflow_id) for a in policy.actions] != [
                    (_ACTION, "confirm_workflow", _ROUTE[0])
                ]):
            raise OverviewUnavailable
        current, _, now = await self._selection(actor, dashboard, turn)
        if subject() != actor or current.scope != scope or current.baseline_state != selected.baseline_state or now != evidence:
            raise OverviewUnavailable
        impact = route.impact_set.model_dump(mode="python")
        impact["affected_declarative_families"] = applicable_families(families, evidence)
        payload = request.model_dump(mode="python")
        change = await self.store.create_change_request(
            app_id=scope.binding.target_app_id, build_family="app_bundle", build_key=bundle.build_key,
            build_record_id=bundle.id, raw_user_request=turn.question, classification=ChangeClassification("core"),
            refinement_request=payload, change_intent=route.change_intent.model_dump(mode="python"),
            impact_set=impact, created_by_user_id=actor.user_id,
            router_decision={
                "workflow_id": route.workflow_id, "workflow_sequence": route.workflow_sequence,
                "requested_workflow_id": None, "explanation": route.explanation,
                "is_full_restart": True, "rerouted_by_dependency": False, "execution_mode": "harness_decision",
                "harness_decision": policy.model_dump(), "baseline_state": selected.baseline_state,
                "overview_inputs": evidence, "overview_revision_id": scope.revision_id,
            },
        )
        trigger = TriggerInput(
            app_id=turn.app_id, user_id=turn.user_id, trigger_source="refinement", journey_id=route.workflow_sequence,
            trigger_payload={"refinement_request": payload, "revision_id": scope.revision_id, "change_request_id": change.id},
        )
        decision = RoutingDecision(
            workflow_id=route.workflow_id, requested_workflow_id=route.workflow_id, journey_id=route.workflow_sequence,
            explanation=route.explanation, is_full_restart=True, lifecycle_state=SessionLifecycle.STALE,
            context_seed={**route.context_seed, "revision_id": scope.revision_id, "change_request_id": change.id,
                          "impact_set": impact},
        )
        pending = PendingHarnessDecision(
            **policy.model_dump(exclude={"actions", "metadata"}),
            actions=[PendingDecisionAction(**a.model_dump()) for a in policy.actions],
            decision_id=change.id, change_request_id=change.id, revision_id=scope.revision_id,
            journey_id=route.workflow_sequence, trigger_payload=trigger.trigger_payload,
            metadata={**policy.metadata, "build_registry_id": turn.registry_id, "source_chat_id": scope.source_chat_id},
        )
        return AdmittedProposal(actor, dashboard, turn.chat_id, turn.channel, turn.facts, turn.question,
                                trigger, decision, pending)
