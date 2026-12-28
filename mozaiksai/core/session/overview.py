"""Private, fail-closed session boundary for server-validated Overview decisions.

The Studio host owns principal resolution, proposal stamping, entitlement and
fresh registry reads. Neither a client projection nor a receipt grants launch.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from copy import copy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from mozaiksai.core.artifacts import get_build_record_store
from mozaiksai.core.dashboard.actions import (
    OverviewScope,
    OverviewUnavailable,
    OverviewWorkflowSnapshot,
)
from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
from mozaiksai.core.workflow.pack.config import load_global_pack_graph

from .build_binding import ExpectedBuildBaseline, RunBuildBinding
from .launcher import launch_prepared_workflow, prepare_routed_workflow_launch
from .model import RoutingDecision, SessionLifecycle, SessionState, TriggerInput
from .persistence import SessionStateStore
from .router import SessionRouter
from .trigger_routing import TriggerRoutingContribution

RegistryRead = Callable[[OverviewScope], Awaitable[dict[str, Any]]]
Authorize = Callable[[OverviewWorkflowSnapshot], Awaitable[bool]]


@dataclass(frozen=True, slots=True, repr=False)
class OverviewTurn:
    """Only an explicit, authenticated continuation can supply a committed turn."""

    app_id: str
    user_id: str
    chat_id: str
    registry_id: str
    channel: str
    human: str
    facts: str
    reply: str
    question: str
    agent_message: str

    @property
    def key(self) -> str:
        return f"{self.chat_id}:{self.channel}:AdvisorAgent:{self.facts}"

    def seal(self, scope: OverviewScope, guard: dict[str, Any], request: dict[str, Any]) -> tuple[str, dict[str, str]]:
        if (self.app_id != scope.host_app_id or self.user_id != scope.owner_user_id
                or self.chat_id != getattr(scope, "advisor_chat_id", None)
                or self.registry_id != scope.binding.build_registry_id
                or self.question != request.get("raw_user_request")
                or guard["action_id"] != "confirm_recommended_workflow"
                or guard["original"]["is_full_restart"] is not True
                or (guard["workflow_id"], guard["journey_id"]) != ("ValueEngine", "full_rebuild")):
            raise OverviewUnavailable
        key = json.dumps([self.app_id, self.user_id, self.chat_id, self.channel, self.human])
        transcript = json.dumps([self.question, self.agent_message, guard["action_id"]])
        return hashlib.sha256(key.encode()).hexdigest(), {
            "channel": self.channel, "human": self.human, "facts": self.facts, "reply": self.reply,
            "content_sha256": hashlib.sha256(transcript.encode()).hexdigest(),
            "decision_id": guard["decision_id"],
        }


async def committed_overview_turn(
    result: Any, *, app_id: str, user_id: str | None, chat_id: str, message: str, persistence: Any,
) -> OverviewTurn | None:
    """Read only the just-sent WAL suffix. A validated pre-send event cannot qualify."""
    from ag2.network import EV_PACKET, EV_TEXT

    from mozaiksai.core.data.models import WorkflowStatus
    from mozaiksai.core.ports.orchestration import RunStatus
    from mozaiksai.core.workflow.outputs.runtime_validation import validate_agent_structured_output
    from mozaiksai.core.workflow.outputs.structured import get_structured_outputs_for_workflow

    workflow = "StudioAdvisor"
    if (not user_id or not message.strip() or not getattr(result, "committed_input_id", None)
            or result.input_accepted is not True or result.status is not RunStatus.PAUSED
            or result.close_reason != "awaiting_user_input" or result.error
            or (result.app_id, result.chat_id, result.workflow_name) != (app_id, chat_id, workflow)
            or result.context_variables.get("project_verified") is not True):
        return None
    registry = result.context_variables.get("project_registry_id")
    events = [e for e in result.wal if e["event_type"] in (EV_TEXT, EV_PACKET)]
    if len(events) != 3:
        return None
    human, facts, reply = events
    ids = [e["envelope_id"] for e in events]
    if (not all(isinstance(v, str) and v.strip() for v in [*ids, result.channel_id, registry, user_id, app_id, chat_id])
            or len(set(ids)) != 3 or any(e["channel_id"] != result.channel_id for e in events)
            or [e["event_type"] for e in events] != [EV_TEXT, EV_PACKET, EV_PACKET]
            or [result.agent_name_by_id.get(e["sender_id"]) for e in events] != ["user", "ProjectFactsAgent", "AdvisorAgent"]
            or ids[0] != result.committed_input_id or human["event_data"].get("text") != message
            or facts["causation_id"] != ids[0] or reply["causation_id"] != ids[1]):
        return None
    checked = validate_agent_structured_output(
        agent_name="AdvisorAgent", reply=reply["event_data"].get("body"),
        structured_registry=get_structured_outputs_for_workflow(workflow),
    )
    if not checked or not checked.validation_passed or checked.model_name != "AdvisorReply":
        return None
    data = checked.structured_data
    if (not data or data.get("action_id") != "confirm_recommended_workflow"
            or not data["agent_message"].strip() or not result.structured_outputs
            or result.structured_outputs[-1] != {"agent": "AdvisorAgent", "model_name": checked.model_name,
                                                "structured_data": data}):
        return None
    owner = {"_id": chat_id, "app_id": app_id, "user_id": user_id, "workflow_name": workflow,
             "project_registry_id": registry, "status": int(WorkflowStatus.IN_PROGRESS)}
    if not await (await persistence._coll()).find_one(owner, {"_id": 1}):
        return None
    return OverviewTurn(app_id, user_id, chat_id, registry, result.channel_id, ids[0], ids[1], ids[2],
                        message, data["agent_message"])


def receipt_key(decision_id: str) -> str:
    return "overview_receipts." + hashlib.sha256(decision_id.encode()).hexdigest()


def _scope(scope: OverviewScope) -> dict[str, str]:
    app, owner, target = scope.host_app_id, scope.owner_user_id, scope.binding.target_app_id
    return {"_id": SessionStateStore.session_id_for_scope(app, owner, target),
            "app_id": app, "user_id": owner, "target_app_id": target}


class OverviewNotStarted(OverviewUnavailable):
    """A terminal, fenced non-start. A new review is required."""


async def _original_change(
    scope: OverviewScope, decision_id: str, workflow: str, journey: str, restart: bool,
) -> dict[str, Any]:
    """Read the authoritative proposal, never obtain retry metadata from the caller."""
    store = get_build_record_store()
    change = await store.get_change_request(
        app_id=scope.binding.target_app_id, change_request_id=decision_id,
    )
    if change is None:
        raise OverviewUnavailable
    request = change.refinement_request
    routing = change.router_decision
    if (
        change.id != decision_id or change.app_id != scope.binding.target_app_id
        or change.created_by_user_id != scope.owner_user_id or request.user_id != scope.owner_user_id
        or request.target_app_id != change.app_id or request.app_id != scope.host_app_id
        or change.build_record_id != scope.artifact_version_id or request.build_record_id != change.build_record_id
        or request.build_family != change.build_family or request.raw_user_request != change.raw_user_request
        or change.build_key != (str(request.build_key or request.build_family).strip() or request.build_family)
        or change.classification != change.change_intent.change_class
        or change.impact_set.workflow_sequence != journey or routing.get("workflow_sequence") != journey
        or routing.get("workflow_id") != workflow or routing.get("is_full_restart") is not restart
        or routing.get("execution_mode") != "harness_decision" or routing.get("rerouted_by_dependency") is not False
        or (routing.get("baseline_state") or {}).get("build_record_id") != scope.artifact_version_id
    ):
        raise OverviewUnavailable
    # Resolve impact only from this proposal's immutable build inputs. The
    # current session may already reference a different generation.
    refs: dict[str, str] = {}
    if change.impact_set.requires_rebuild:
        families = change.impact_set.affected_declarative_families or [change.build_family]
        inputs = {change.build_family: change.build_record_id}
        if any(family != change.build_family for family in families):
            base = await store.get_build_record(app_id=change.app_id, build_record_id=change.build_record_id)
            if (
                base is None or base.id != change.build_record_id or base.app_id != change.app_id
                or base.build_family != change.build_family or base.build_key != change.build_key
                or base.commit_metadata.author_user_id != scope.owner_user_id
                or base.commit_metadata.metadata.get("target_app_id") != change.app_id
                or base.commit_metadata.metadata.get("build_registry_id") != scope.binding.build_registry_id
                or request.extra.get("canonical_inputs_version") != base.canonical_inputs_version
            ):
                raise OverviewUnavailable
            inputs = {**base.canonical_inputs_version, **inputs}
        for family in families:
            if not family.strip() or not inputs.get(family, "").strip():
                raise OverviewUnavailable
            refs[family] = inputs[family]
    canonical = json.dumps(change.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {
        "affected_refs": refs,
        "change_sha256": hashlib.sha256(canonical.encode()).hexdigest(),
        "impact_set": change.impact_set.model_dump(mode="json"),
        "is_full_restart": restart,
        "retry": {
            "build_record_id": change.build_record_id, "build_family": change.build_family,
            "change_class": change.classification.value, "workflow_sequence": journey,
        },
    }


async def proposal_guard(
    state: SessionState, scope: OverviewScope, decision: RoutingDecision,
) -> tuple[str, dict[str, Any]]:
    """For use only in the first write, never adopt an exposed pending row."""
    p = state.pending_harness_decision
    pack = load_global_pack_graph()
    seed = decision.context_seed
    expected = _scope(scope)
    if (
        p is None or pack is None or not scope.source_chat_id or not scope.revision_id
        or state.session_id != expected["_id"] or state.app_id != expected["app_id"]
        or state.user_id != expected["user_id"] or state.target_app_id != expected["target_app_id"]
        or state.lifecycle_state != SessionLifecycle.AWAITING_DECISION or state.pending_transition_id
        or p.trigger_source != "refinement" or p.context_variables
        or not p.journey_id or not p.recommended_workflow_id
        or decision.workflow_id != p.recommended_workflow_id or decision.journey_id != p.journey_id
        or decision.rerouted_by_dependency or decision.unmet_dependency is not None
        or seed.get("build_mode") != "revision" or seed.get("change_request_id") != p.decision_id
        or seed.get("revision_id") != scope.revision_id
        or p.decision_id != p.change_request_id or p.decision_id != state.active_change_request_id
        or p.revision_id != scope.revision_id or state.active_revision_id != scope.revision_id
        or p.metadata.get("build_registry_id") != scope.binding.build_registry_id
        or p.metadata.get("source_chat_id") != scope.source_chat_id
        or p.trigger_payload.get("change_request_id") != p.decision_id
        or p.trigger_payload.get("revision_id") != scope.revision_id
    ):
        raise OverviewUnavailable
    action = {
        ("core_restart", True): ("confirm_recommended_workflow", "confirm_workflow"),
        ("fallback_workflow", False): ("run_recommended_workflow", "run_workflow"),
    }.get((p.decision_type, p.requires_confirmation))
    if not action or [(a.action_type, a.workflow_id) for a in p.actions if a.action_id == action[0]] != [
        (action[1], p.recommended_workflow_id)
    ]:
        raise OverviewUnavailable
    original = await _original_change(
        scope, p.decision_id, p.recommended_workflow_id, p.journey_id, decision.is_full_restart,
    )
    retry = original["retry"]
    for key, field in (("artifact_version_id", "build_record_id"), ("artifact_kind", "build_family"),
                       ("revision_scope", "change_class"), ("workflow_sequence", "workflow_sequence")):
        if key in seed and seed[key] != retry[field]:
            raise OverviewUnavailable
    return receipt_key(p.decision_id), {
        "original": original,
        "phase": "pending", "kind": "overview_workflow", "scope": scope.model_dump(mode="json"),
        "route": {"context_seed": seed, "explanation": decision.explanation,
                  "is_full_restart": decision.is_full_restart, "lifecycle_state": decision.lifecycle_state.value},
        "decision_id": p.decision_id, "decision_type": p.decision_type, "action_id": action[0],
        "action_type": action[1], "workflow_id": p.recommended_workflow_id,
        "journey_id": p.journey_id, "registry_digest": pack.registry_digest(),
    }


async def _check_route(router: SessionRouter, review: OverviewWorkflowSnapshot, authorize: Authorize) -> None:
    scope = review.scope
    if await authorize(review) is not True:
        raise OverviewUnavailable
    allowed, _ = await get_platform_hooks().call_chat_prereqs(
        scope.host_app_id, scope.owner_user_id, review.workflow_id, router._persistence,
    )
    pack = load_global_pack_graph()
    if not allowed or pack is None or pack.registry_digest() != review.registry_digest:
        raise OverviewUnavailable
    route = await router.route_trigger(
        TriggerInput(app_id=scope.host_app_id, user_id=scope.owner_user_id, trigger_source="refinement",
                     workflow_id=review.workflow_id, journey_id=review.journey_id),
        contribution=TriggerRoutingContribution(
            workflow_id=review.workflow_id, journey_id=review.journey_id, require_exact_route=True,
        ), persist=False,
    )
    if (route.workflow_id != review.workflow_id or route.requested_workflow_id != review.workflow_id
            or route.journey_id != review.journey_id or route.context_seed
            or route.rerouted_by_dependency or route.unmet_dependency is not None):
        raise OverviewUnavailable


def _restore_cursor(identity: dict[str, Any]) -> dict[str, Any]:
    prior = identity.get("prior")
    if not isinstance(prior, dict) or set(prior) != {"active_revision_id", "active_change_request_id", "lifecycle_state"}:
        raise OverviewUnavailable
    if prior["lifecycle_state"] not in {state.value for state in SessionLifecycle} or any(
        prior[key] is not None and not isinstance(prior[key], str)
        for key in ("active_revision_id", "active_change_request_id")
    ):
        raise OverviewUnavailable
    return prior


async def _claim(router: SessionRouter, review: OverviewWorkflowSnapshot, accepted: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    scope = review.scope
    store = router._store
    state = await store.load(app_id=scope.host_app_id, user_id=scope.owner_user_id,
                             target_app_id=scope.binding.target_app_id)
    if state is None or not state._overview_epoch or state.pending_harness_decision is None:
        raise OverviewUnavailable
    key = receipt_key(review.decision_id)
    coll = await store._coll()
    row = await coll.find_one({**_scope(scope), "overview_epoch": state._overview_epoch}, {"overview_guard": 1})
    stamp = (row or {}).get("overview_guard")
    if (
        not isinstance(stamp, dict) or stamp.get("phase") != "pending" or not stamp.get("route")
        or stamp.get("scope") != scope.model_dump(mode="json")
        or type(accepted) is not bool or review.session_id != state.session_id
        or review.required_protection != stamp["kind"] or review.decision_id != stamp["decision_id"]
        or review.change_request_id != review.decision_id or review.decision_type != stamp["decision_type"]
        or review.projection.action_id != stamp["action_id"] or review.action_type != stamp["action_type"]
        or review.workflow_id != stamp["workflow_id"] or review.journey_id != stamp["journey_id"]
        or review.registry_digest != stamp["registry_digest"]
        or review.current_chat_id != state.current_chat_id or review.journey_instance_id != state.journey_instance_id
        or review.session_updated_at != state.updated_at.isoformat()
        or review.expected_pending_decision != router._serialize_state(state)["pending_harness_decision"]
    ):
        raise OverviewUnavailable
    identity = {**stamp, "version": review.projection.version}
    del identity["phase"]
    route = identity.pop("route")
    update: dict[str, Any] = {
        "overview_epoch": uuid4().hex, "pending_harness_decision": None,
        "lifecycle_state": SessionLifecycle.ACTIVE.value, "updated_at": datetime.now(UTC),
    }
    changes: dict[str, Any] = {"$set": update}
    if accepted:
        identity.update(attempt_id=uuid4().hex, chat_id=str(uuid4()))
        update["overview_guard"] = {"phase": "claimed", "attempt_id": identity["attempt_id"]}
    else:
        update.update(_restore_cursor(identity))
        changes["$unset"] = {"overview_guard": ""}
    update[key] = {"identity": identity, "phase": "claimed" if accepted else "dismissed"}
    result = await coll.update_one({
        **_scope(scope), "overview_guard": stamp, "overview_epoch": state._overview_epoch,
        key: {"$exists": False}, "updated_at": state.updated_at,
        "current_chat_id": review.current_chat_id, "journey_instance_id": review.journey_instance_id,
        "active_revision_id": scope.revision_id, "active_change_request_id": review.change_request_id,
        "pending_transition_id": None, "lifecycle_state": SessionLifecycle.AWAITING_DECISION.value,
        "pending_harness_decision": asdict(state.pending_harness_decision),
    }, changes, upsert=False)
    if result.matched_count != 1:
        raise OverviewUnavailable
    return identity, route


def _claimed(scope: OverviewScope, identity: dict[str, Any]) -> dict[str, Any]:
    key = receipt_key(identity["decision_id"])
    return {
        **_scope(scope), "overview_guard": {"phase": "claimed", "attempt_id": identity["attempt_id"]},
        "active_revision_id": scope.revision_id, "active_change_request_id": identity["decision_id"],
        "pending_transition_id": None, "pending_harness_decision": None, key + ".identity": identity,
    }


async def resolve_overview(
    router: SessionRouter, review: OverviewWorkflowSnapshot, *, accepted: bool,
    authorize: Authorize, registry: RegistryRead,
) -> str | None:
    """One call per explicit answer. On any exception only reconcile, never redrive."""
    scope = review.scope
    scoped = copy(router.for_target(scope.binding.target_app_id))
    if accepted:
        await _check_route(scoped, review, authorize)
    identity, route = await _claim(scoped, review, accepted)
    if not accepted:
        return None
    scoped._store = copy(scoped._store)
    scoped._store._overview_writer = identity["attempt_id"]
    coll = await scoped._store._coll()
    key = receipt_key(review.decision_id)
    query = {**_claimed(scope, identity), key + ".phase": "claimed"}
    fence = uuid4().hex

    async def begin(target: str) -> None:
        if target != scope.binding.target_app_id or query[key + ".phase"] != "claimed":
            raise OverviewUnavailable
        await _check_route(scoped, review, authorize)
        if await _original_change(
            scope, review.decision_id, review.workflow_id, review.journey_id, route["is_full_restart"],
        ) != identity["original"]:
            raise OverviewUnavailable
        result = await coll.update_one(query, {"$set": {key + ".phase": "allocating", key + ".fence": fence}})
        if result.matched_count != 1:
            raise OverviewUnavailable
        query[key + ".phase"] = "allocating"

    try:
        payload = review.expected_pending_decision["trigger_payload"]
        launch = await prepare_routed_workflow_launch(
            session_router=scoped, chat_id=identity["chat_id"], app_id=scope.host_app_id,
            user_id=scope.owner_user_id, workflow_id=review.workflow_id, journey_id=review.journey_id,
            trigger_source="refinement", trigger_payload=payload, build_registry_id=scope.binding.build_registry_id,
            source_chat_id=scope.source_chat_id, _before_allocation=begin,
            refinement_model=payload["refinement_request"].get("refinement_model"),
            expected_baseline=ExpectedBuildBaseline(
                build_id=scope.binding.build_id, artifact_version_id=scope.artifact_version_id,
            ),
            routing_contribution=TriggerRoutingContribution(
                workflow_id=review.workflow_id, journey_id=review.journey_id, require_exact_route=True,
                context_seed=route["context_seed"], explanation=route["explanation"],
                is_full_restart=route["is_full_restart"], lifecycle_state=SessionLifecycle(route["lifecycle_state"]),
            ),
            extra_trigger_meta={
                **identity["original"]["retry"],
                "overview_attempt_id": identity["attempt_id"], "action_id": identity["action_id"],
            },
        )
        binding = RunBuildBinding.model_validate(launch.session_fields.get("run_build_binding"))
        if (binding.target_app_id != scope.binding.target_app_id or binding.phase != "refinement"
                or binding.build_registry_id != scope.binding.build_registry_id
                or binding.build_id == scope.binding.build_id or launch.chat_id != identity["chat_id"]
                or launch.workflow_id != review.workflow_id or launch.journey_id != review.journey_id
                or launch.session_router is not scoped):
            raise OverviewUnavailable
        result = await coll.update_one(
            {**query, key + ".binding": {"$exists": False}},
            {"$set": {key + ".binding": binding.model_dump(mode="json")}},
        )
        if result.matched_count != 1:
            raise OverviewUnavailable
        await launch_prepared_workflow(launch)
        outcome = await reconcile_overview(router, scope, review.decision_id, registry=registry)
        if outcome != identity["chat_id"]:
            raise OverviewUnavailable
        return outcome
    except BaseException:
        if query[key + ".phase"] == "claimed":
            # Only this call knows the hook has never been entered, even if
            # the fence write committed before its acknowledgement was lost.
            await _stop_before_allocation(coll, scope, identity, unacknowledged_fence=fence)
        else:
            await coll.update_one(query, {"$set": {key + ".phase": "uncertain"}})
        raise


async def _stop_before_allocation(
    coll: Any, scope: OverviewScope, identity: dict[str, Any], *, unacknowledged_fence: str | None = None,
) -> None:
    key = receipt_key(identity["decision_id"])
    query = _claimed(scope, identity)
    update = {
        "$set": {key + ".phase": "not_started", "overview_epoch": uuid4().hex,
                 "updated_at": datetime.now(UTC), **_restore_cursor(identity)},
        "$unset": {"overview_guard": ""},
    }
    result = await coll.update_one({**query, key + ".phase": "claimed"}, update)
    if not result.matched_count and unacknowledged_fence is not None:
        result = await coll.update_one({
            **query, key + ".phase": "allocating", key + ".fence": unacknowledged_fence,
            key + ".binding": {"$exists": False},
        }, update)
    if result.matched_count != 1:
        raise OverviewUnavailable


async def reconcile_overview(
    router: SessionRouter, scope: OverviewScope, decision_id: str, *, registry: RegistryRead, abort_unstarted: bool = False,
) -> str | None:
    """Read by original server-resolved ownership. No allocation, launch or automatic retry."""
    coll = await router._store._coll()
    key = receipt_key(decision_id)
    row = await coll.find_one({
        **_scope(scope), key + ".identity.scope": scope.model_dump(mode="json"),
        key + ".identity.decision_id": decision_id, key + ".identity.kind": "overview_workflow",
    })
    if not row:
        raise OverviewUnavailable
    receipt = row["overview_receipts"][key.split(".")[1]]
    if receipt["phase"] == "dismissed":
        return None
    identity = receipt["identity"]
    if receipt["phase"] == "not_started":
        raise OverviewNotStarted
    if abort_unstarted is True:
        if receipt["phase"] != "claimed" or "fence" in receipt or "binding" in receipt:
            raise OverviewUnavailable
        await _stop_before_allocation(coll, scope, identity)
        raise OverviewNotStarted
    if receipt["phase"] not in ("allocating", "uncertain", "published") or not receipt.get("binding"):
        raise OverviewUnavailable
    binding = RunBuildBinding.model_validate(receipt["binding"])
    chat, workflow = identity["chat_id"], identity["workflow_id"]
    run_scope = {"active_chat_id": chat, "active_workflow_id": workflow}
    record = await registry(scope)
    run = record.get("current_build_run")
    if (
        not chat or not workflow or not identity["attempt_id"]
        or chat in (scope.source_chat_id, identity["scope"].get("advisor_chat_id"))
        or binding.target_app_id != scope.binding.target_app_id or binding.phase != "refinement"
        or binding.build_registry_id != scope.binding.build_registry_id or binding.build_id == scope.binding.build_id
        or record.get("build_registry_id") != binding.build_registry_id
        or record.get("app_id") != binding.target_app_id or record.get("chat_app_id") != scope.host_app_id
        or record.get("owner_user_id") != scope.owner_user_id or not isinstance(run, dict)
        or run.get("build_id") != binding.build_id or run.get("phase") != binding.phase
        or any(record.get(k) != v or run.get(k) != v for k, v in run_scope.items())
        or not row.get("journey_instance_id") or row.get("journey_key") != identity["journey_id"]
        or row.get("journey_registry_digest") != identity["registry_digest"]
        or row.get("current_chat_id") != chat or row.get("current_workflow_id") != workflow
        or row.get("active_revision_id") != scope.revision_id or row.get("active_change_request_id") != decision_id
    ):
        raise OverviewUnavailable
    journey = {k: row[k] for k in ("journey_instance_id", "journey_key", "journey_position", "journey_total_steps")}
    chats = await router._persistence._coll()
    if not await chats.find_one({
        "_id": chat, "app_id": scope.host_app_id, "user_id": scope.owner_user_id, "workflow_name": workflow,
        "trigger_meta.overview_attempt_id": identity["attempt_id"], "session_router_session_id": row["_id"],
        "change_request_id": decision_id, "revision_id": scope.revision_id,
        "trigger_meta.action_id": identity["action_id"], "trigger_meta.journey_id": identity["journey_id"],
        "trigger_meta.trigger_source": "refinement", "trigger_meta.resolved_workflow_id": workflow,
        "trigger_meta.requested_workflow_id": workflow, "trigger_meta.rerouted_by_dependency": False,
        "run_build_binding": receipt["binding"], **journey,
        **{"trigger_meta." + k: v for k, v in identity["original"]["retry"].items()},
    }, {"_id": 1}):
        raise OverviewUnavailable
    if receipt["phase"] != "published":
        result = await coll.update_one({
            **_claimed(scope, identity), key: receipt, "overview_epoch": row["overview_epoch"],
            "current_chat_id": chat, "current_workflow_id": workflow, **journey,
            "journey_registry_digest": identity["registry_digest"],
        }, {"$set": {
            key + ".phase": "published", "overview_epoch": uuid4().hex,
            "overview_guard": {"phase": "finalizing", "attempt_id": identity["attempt_id"]},
        }})
        if result.matched_count != 1:
            raise OverviewUnavailable
    return str(chat)


@dataclass(frozen=True, slots=True, repr=False)
class OverviewCompletion:
    """Private host input. An attempt owns one durable effect across workers."""

    scope: OverviewScope
    decision_id: str
    attempt_id: str
    chat_id: str
    binding: RunBuildBinding
    _identity_json: bytes

    @property
    def identity(self) -> dict[str, Any]:
        return dict(json.loads(self._identity_json))


async def finish_overview(
    router: SessionRouter, scope: OverviewScope, decision_id: str, *, chat_id: str, version: str,
    registry: RegistryRead, finished: Callable[[OverviewCompletion], Awaitable[bool]],
    finish_once: Callable[[OverviewCompletion], Awaitable[bool]],
) -> str:
    """Release only after verified host completion. Never allocate or issue another workflow.

    The host authenticates the advisor, selection and may-resume policy. Its
    finish_once must be idempotent by attempt across concurrent callers.
    """
    coll = await router._store._coll()
    key = receipt_key(decision_id)
    query = {
        **_scope(scope), "active_revision_id": scope.revision_id, "active_change_request_id": decision_id,
        "current_chat_id": chat_id, "pending_transition_id": None, "pending_harness_decision": None,
        key + ".phase": "published", key + ".identity.scope": scope.model_dump(mode="json"),
        key + ".identity.decision_id": decision_id, key + ".identity.version": version,
        key + ".identity.chat_id": chat_id,
    }
    row = await coll.find_one(query)
    if not row or await reconcile_overview(router, scope, decision_id, registry=registry) != chat_id:
        raise OverviewUnavailable
    receipt = row["overview_receipts"][key.split(".")[1]]
    identity = receipt["identity"]
    guard = {"phase": "finalizing", "attempt_id": identity["attempt_id"]}
    complete = receipt.get("completed") is True
    if not complete and row.get("overview_guard") != guard:
        raise OverviewUnavailable
    proof = OverviewCompletion(
        scope, decision_id, identity["attempt_id"], chat_id, RunBuildBinding.model_validate(receipt["binding"]),
        json.dumps(identity, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(),
    )
    verified = await finished(proof)
    if verified is False and not complete:
        # The host read may have outlived this binding. Its writer must also
        # condition the durable effect on this same active attempt and build.
        if await reconcile_overview(router, scope, decision_id, registry=registry) != chat_id:
            raise OverviewUnavailable
        if await finish_once(proof) is not True:
            raise OverviewUnavailable
        verified = await finished(proof)
    if verified is not True or await reconcile_overview(router, scope, decision_id, registry=registry) != chat_id:
        raise OverviewUnavailable
    if not complete:
        result = await coll.update_one(
            {**query, key: receipt, "overview_guard": guard, "overview_epoch": row["overview_epoch"]},
            {"$set": {key + ".completed": True, "overview_epoch": uuid4().hex}, "$unset": {"overview_guard": ""}},
        )
        # A concurrent reconciler may already have released exactly this attempt.
        if result.matched_count != 1 and not await coll.find_one({
            **query, key: {**receipt, "completed": True}, "overview_guard": {"$exists": False},
        }, {"_id": 1}):
            raise OverviewUnavailable
    return chat_id
