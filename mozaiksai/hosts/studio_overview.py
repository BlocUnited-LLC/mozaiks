"""Owner-only Overview handoffs. A host must explicitly register a free route and completion policy."""

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from mozaiksai.control_plane import load_refinement_harness
from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.auth.dependencies import UserPrincipal
from mozaiksai.core.dashboard.actions import (
    OverviewActions,
    OverviewIntent,
    OverviewProjection,
    OverviewScope,
    OverviewSelection,
    OverviewSource,
    OverviewUnavailable,
    OverviewWorkflowSnapshot,
    _action,
    _recorded_proposal,
)
from mozaiksai.core.data.models import WorkflowStatus
from mozaiksai.core.session.build_binding import BuildIdentity, RunBuildBinding
from mozaiksai.core.session.model import PendingHarnessDecision, RoutingDecision, TriggerInput
from mozaiksai.core.session.overview import (
    OverviewCompletion,
    OverviewNotStarted,
    OverviewTurn,
    finish_overview,
    receipt_key,
    reconcile_overview,
    resolve_overview,
)
from mozaiksai.core.session.persistence import SessionStateStore
from mozaiksai.core.session.router import SessionRouter
from mozaiksai.core.workflow.pack.config import (
    load_global_pack_graph,
    require_workflow_sequence_member,
)
from mozaiksai.hosts.overview_artifacts import capture_impact


class StudioScope(OverviewScope):
    # Included in both the first atomic guard and the immutable attempt receipt.
    advisor_chat_id: BuildIdentity
    # Frozen descriptor used only for declining the original selection on policy drift.
    review_action: str
    review_baselines: str


@dataclass(frozen=True)
class OverviewHost:
    """Trusted dependencies, never populated from HTTP or a model.

    source reloads the owned build, lineage, original change, mounted manifest,
    permitted actions and explicit free grant. finish_once must verify the
    original change, persist workflow routing and invalidate only the original
    impact set once, including when reconciliation observes a lost reply.
    May-resume authorizes the exact already-launched route against today's
    policy. The original build can legitimately be stale after completion.
    finished is a read-only check of the exact host completion receipt.
    """

    app_root: Path
    load_artifact: Callable[..., Awaitable[BuildRecord | None]]
    host_app_id: str
    router: SessionRouter
    registry: Callable[[UserPrincipal, str], Awaitable[dict[str, Any]]]
    source: Callable[[UserPrincipal, str, str, str], Awaitable[OverviewSource]]
    may_resume: Callable[[UserPrincipal, StudioScope, str, str, str | None], Awaitable[bool]]
    finished: Callable[[OverviewCompletion], Awaitable[bool]]
    finish_once: Callable[[OverviewCompletion], Awaitable[bool]]

    # A mounted (dashboard, registry, target) is a discovery hint, never a
    # grant. A replay must not consume the same human turn on another target.
    registrations: frozenset[tuple[str, str, str]] = frozenset()

    def dashboard_for(self, registry: str) -> str:
        matches = [dashboard for dashboard, key, _ in self.registrations if key == registry]
        if len(matches) != 1:
            raise OverviewUnavailable
        return matches[0]

    def check_harness(self):
        policy = load_refinement_harness(app_root=self.app_root)
        sequence = policy.routing_for_artifact("app_bundle").routes.core.workflow_sequence
        pack = load_global_pack_graph(self.app_root.parent / "workflows")
        if not pack or sequence != "full_rebuild":
            raise OverviewUnavailable
        journey = require_workflow_sequence_member(pack, sequence, "ValueEngine")
        if not journey.steps or journey.steps[0].workflows != ["ValueEngine"]:
            raise OverviewUnavailable
        return journey.affected_declarative_families

    def advertise(self, principal: UserPrincipal, apps: list[dict]) -> None:
        for record in apps:
            if (principal.is_authenticated and principal.chat_id is None
                    and principal.app_id in (None, self.host_app_id)
                    and record.get("chat_app_id") == self.host_app_id
                    and any((record.get("app_id"), record.get("build_registry_id")) == (dashboard, registry)
                            for dashboard, registry, _ in self.registrations)):
                record["overview_reviews"] = True

    def for_chat(self, principal: UserPrincipal, app_id: str, advisor: str) -> "Handoff":
        if not principal.is_authenticated or principal.app_id not in (None, self.host_app_id) or principal.chat_id:
            raise OverviewUnavailable
        return Handoff(self, principal, app_id, advisor)


class _ClosedAdvisor(OverviewUnavailable):
    """Only an authenticated status read may identify a terminal thread."""


@dataclass(frozen=True)
class Handoff:
    host: OverviewHost
    user: UserPrincipal
    dashboard: str
    advisor: str
    change_id: str | None = None

    async def _owned_advisor(self) -> tuple[dict[str, Any], int]:
        record = await self.host.registry(self.user, self.dashboard)
        host, owner = self.host.host_app_id, self.user.user_id
        if (not record or record.get("chat_app_id") != host or record.get("owner_user_id") != owner
                or not record.get("app_id") or not record.get("build_registry_id")
                or (self.dashboard, record.get("build_registry_id"), record.get("app_id")) not in self.host.registrations):
            raise OverviewUnavailable
        chats = await self.host.router._persistence._coll()
        query = {"_id": self.advisor, "app_id": host, "user_id": owner, "workflow_name": "StudioAdvisor",
                 "project_registry_id": record["build_registry_id"]}
        row = await chats.find_one(query)
        if not row or any(row.get(k) != v for k, v in query.items()):
            raise OverviewUnavailable
        status = row.get("status")
        if type(status) is not int or status not in (WorkflowStatus.IN_PROGRESS, WorkflowStatus.COMPLETED, WorkflowStatus.FAILED):
            raise OverviewUnavailable
        return record, status

    async def _owner(self, scope: OverviewScope | None = None) -> dict[str, Any]:
        record, status = await self._owned_advisor()
        host, owner = self.host.host_app_id, self.user.user_id
        if status != WorkflowStatus.IN_PROGRESS:
            raise OverviewUnavailable
        if scope is not None and (
            not isinstance(scope, StudioScope) or scope.advisor_chat_id != self.advisor
            or scope.host_app_id != host or scope.dashboard_app_id != self.dashboard
            or scope.owner_user_id != owner or scope.workspace_id != self.user.workspace_id
            or scope.tenant_id != self.user.tenant_id or not scope.source_chat_id
            or scope.source_chat_id == self.advisor or scope.binding.target_app_id != record["app_id"]
            or scope.binding.build_registry_id != record["build_registry_id"]
        ):
            raise OverviewUnavailable
        return record

    async def _load(self, principal: UserPrincipal, dashboard: str, action_id: str) -> OverviewSource:
        if principal != self.user or dashboard != self.dashboard:
            raise OverviewUnavailable
        await self._owner()
        change_id = self.change_id or (await self._record())[0].get("decision_id")
        if not change_id:
            raise OverviewUnavailable
        source = await self.host.source(self.user, dashboard, action_id, change_id)
        if (not source or action_id not in source.available_action_ids or not source.change
                or source.change.id != change_id):
            raise OverviewUnavailable
        action = _action(source.manifest, action_id)
        baselines = await capture_impact(source, self.host.check_harness(), self.host.load_artifact)
        scope = StudioScope.model_validate({
            "review_baselines": baselines,
            **source.scope.model_dump(), "advisor_chat_id": self.advisor, "review_action": action.model_dump_json(),
        })
        await self._owner(scope)
        await self._historical_source(scope)
        return replace(source, scope=scope)

    async def _historical_source(self, scope: OverviewScope) -> None:
        chats = await self.host.router._persistence._coll()
        expected = {"_id": scope.source_chat_id, "app_id": scope.host_app_id, "user_id": scope.owner_user_id}
        source = await chats.find_one(expected)
        if (not source or any(source.get(k) != v for k, v in expected.items())
                or source.get("run_build_binding") != scope.binding.model_dump(mode="json")):
            raise OverviewUnavailable

    def _actions(self) -> OverviewActions:
        return OverviewActions(host_app_id=self.host.host_app_id, router=self.host.router,
                               persistence=self.host.router._persistence, load=self._load)

    @staticmethod
    def _verify(source: OverviewSource, action_id: str, pending: dict) -> None:
        workflow, journey = pending["recommended_workflow_id"], pending["journey_id"]
        action = _action(source.manifest, action_id)
        if (action_id != "confirm_recommended_workflow" or action.type != "workflow_sequence"
                or action.target != journey or action.requires_confirmation is not True
                or (workflow, journey) != ("ValueEngine", "full_rebuild")
                or pending.get("decision_type") != "core_restart" or pending.get("requires_confirmation") is not True
                or source.change is None or not source.change.impact_set.requires_rebuild
                or source.change.build_family != "app_bundle" or source.change.classification != "core"
                or source.change.router_decision.get("is_full_restart") is not True
                or (workflow, journey) not in source.free_routes):
            raise OverviewUnavailable
        _recorded_proposal(source, pending)

    def _turn_digest(self, channel: str, human: str) -> str:
        # The durable key from OverviewTurn.seal survives cancellation and completion.
        key = [self.host.host_app_id, self.user.user_id, self.advisor, channel, human]
        return hashlib.sha256(json.dumps(key).encode()).hexdigest()

    async def can_propose(self, turn: OverviewTurn) -> bool:
        record = await self._owner()
        if (turn.user_id != self.user.user_id or turn.chat_id != self.advisor
                or turn.registry_id != record["build_registry_id"] or turn.app_id != self.host.host_app_id
                or not all(isinstance(v, str) and v.strip() for v in (
                    turn.human, turn.facts, turn.reply, turn.channel, turn.question, turn.agent_message,
                )) or len({turn.human, turn.facts, turn.reply}) != 3):
            raise OverviewUnavailable
        # Avoid even invoking the harness on replay. The store still enforces
        # one consume in the atomic first write if two callbacks race.
        coll = await self.host.router._store._coll()
        sid = SessionStateStore.session_id_for_scope(turn.app_id, turn.user_id, record["app_id"])
        prior = await coll.find_one({"_id": sid}) or {}
        if prior and (prior.get("app_id") != turn.app_id or prior.get("user_id") != turn.user_id
                      or prior.get("target_app_id") != record["app_id"]):
            raise OverviewUnavailable
        return not (prior.get("overview_guard") or prior.get("pending_harness_decision")
                    or prior.get("pending_transition_id")
                    or self._turn_digest(turn.channel, turn.human) in prior.get("overview_turns", {}))

    async def propose(
        self, intent: OverviewIntent, *, trigger: TriggerInput, decision: RoutingDecision, pending: PendingHarnessDecision,
        overview_turn: OverviewTurn, subject: Callable[[], UserPrincipal],
    ) -> None:
        """Internal only. Called instead of the first ordinary pending write, never after it."""
        if intent.action_id is None:
            return
        source = await replace(self, change_id=pending.decision_id)._load(
            self.user, self.dashboard, intent.action_id,
        )
        self._verify(source, intent.action_id, asdict(pending))
        if (trigger.app_id != self.host.host_app_id or trigger.user_id != self.user.user_id
                or trigger.trigger_source != "refinement" or trigger.context_variables
                or trigger.trigger_payload != pending.trigger_payload
                or intent.action_id not in {a.action_id for a in pending.actions}):
            raise OverviewUnavailable
        if (not isinstance(overview_turn, OverviewTurn) or subject() != self.user
                or overview_turn.question != trigger.trigger_payload["refinement_request"]["raw_user_request"]):
            raise OverviewUnavailable
        scoped = self.host.router.for_target(source.scope.binding.target_app_id)
        await scoped.persist_revision_intent(
            trigger=trigger, decision=decision, pending_harness_decision=pending, overview_scope=source.scope,
            overview_turn=overview_turn,
        )

        stamp, receipt, _ = await self._record()
        if (receipt or stamp.get("scope") != source.scope.model_dump(mode="json")
                or stamp.get("decision_id") != pending.decision_id or stamp.get("phase") != "pending"):
            raise OverviewUnavailable
        _, proof = overview_turn.seal(source.scope, stamp, trigger.trigger_payload["refinement_request"])
        if stamp.get("turn") != proof:
            raise OverviewUnavailable

    @staticmethod
    def _proof(stamp: dict, receipt: dict) -> OverviewCompletion:
        return OverviewCompletion(
            StudioScope.model_validate(stamp["scope"]), stamp["decision_id"], stamp["attempt_id"],
            stamp["chat_id"], RunBuildBinding.model_validate(receipt["binding"]),
            json.dumps(stamp, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(),
        )

    async def _settled(self, stamp: dict, receipt: dict) -> bool:
        return (receipt["phase"] == "published" and receipt.get("completed") is True
                and await self.host.finished(self._proof(stamp, receipt)) is True)

    async def _record(self) -> tuple[dict, dict | None, dict]:
        record, status = await self._owned_advisor()
        target = record["app_id"]
        host, user = self.host.host_app_id, self.user.user_id
        coll = await self.host.router._store._coll()
        row = await coll.find_one({
            "_id": SessionStateStore.session_id_for_scope(host, user, target),
            "app_id": host, "user_id": user, "target_app_id": target,
        }) or {}
        decision = row.get("active_change_request_id")
        receipt = (row.get("overview_receipts") or {}).get(receipt_key(decision).split(".")[1]) if decision else None
        guard = row.get("overview_guard") or {}
        stamp = receipt["identity"] if receipt else guard
        if status != WorkflowStatus.IN_PROGRESS:
            if guard or row.get("pending_harness_decision") or row.get("pending_transition_id"):
                raise OverviewUnavailable
            if receipt and receipt["phase"] not in ("dismissed", "not_started") and not await self._settled(stamp, receipt):
                raise OverviewUnavailable
            raise _ClosedAdvisor
        if stamp:
            scope = StudioScope.model_validate(stamp["scope"])
            if (stamp["decision_id"] != decision or stamp["kind"] != "overview_workflow"
                    or scope.revision_id != row.get("active_revision_id")):
                raise OverviewUnavailable
            if receipt and scope.advisor_chat_id != self.advisor:
                # Never forward another advisor's receipt. Only a settled
                # outcome leaves a fresh, independently owned thread idle.
                if receipt["phase"] in ("dismissed", "not_started") or await self._settled(stamp, receipt):
                    return {}, None, row
            await self._owner(scope)
            await self._historical_source(scope)
            proof = stamp.get("turn")
            if (not isinstance(proof, dict) or proof.get("decision_id") != decision
                    or not all(proof.get(k) for k in ("channel", "human", "facts", "reply", "content_sha256"))
                    or row.get("overview_turns", {}).get(self._turn_digest(proof["channel"], proof["human"])) != decision):
                raise OverviewUnavailable
        return stamp, receipt, row

    async def _resume_scope(self, stamp: dict) -> StudioScope:
        scope = StudioScope.model_validate(stamp["scope"])
        if await self.host.may_resume(
            self.user, scope, stamp["action_id"], stamp["workflow_id"], stamp["journey_id"],
        ) is not True:
            raise OverviewUnavailable
        return scope

    async def _advanced(self, scope: StudioScope, stamp: dict, receipt: dict, row: dict) -> bool:
        # A completed launch receipt is immutable. Once the same journey
        # advances, Project owns recovery, including between two steps.
        position = row.get("journey_position")
        if type(position) is int and position == 0:
            return False
        if (type(position) is not int or type(row.get("journey_total_steps")) is not int
                or not 0 < position < row["journey_total_steps"] or not row.get("journey_instance_id")
                or row.get("journey_key") != stamp["journey_id"]
                or row.get("journey_registry_digest") != stamp["registry_digest"]
                or row.get("current_chat_id") == stamp["chat_id"]):
            raise OverviewUnavailable
        chats = await self.host.router._persistence._coll()
        if not await chats.find_one({
            "_id": stamp["chat_id"], "app_id": scope.host_app_id, "user_id": scope.owner_user_id,
            "workflow_name": stamp["workflow_id"], "session_router_session_id": row["_id"],
            "change_request_id": stamp["decision_id"], "revision_id": scope.revision_id,
            "trigger_meta.overview_attempt_id": stamp["attempt_id"], "run_build_binding": receipt["binding"],
            "journey_instance_id": row["journey_instance_id"], "journey_key": stamp["journey_id"],
            "journey_total_steps": row["journey_total_steps"], "journey_position": 0,
        }, {"_id": 1}):
            raise OverviewUnavailable
        return True

    async def read(self) -> dict:
        try:
            stamp, receipt, row = await self._record()
        except _ClosedAdvisor:
            return {"state": "closed"}
        if not stamp or (receipt and receipt["phase"] in ("dismissed", "not_started")):
            return {"state": "idle"}
        if receipt:
            choice = {"action_id": stamp["action_id"], "version": stamp["version"]}
            if receipt["phase"] == "claimed" and "binding" not in receipt and "fence" not in receipt:
                return {"state": "abortable", **choice}
            scope = await self._resume_scope(stamp)
            settled = await self._settled(stamp, receipt)
            if settled and await self._advanced(scope, stamp, receipt, row):
                return {"state": "idle"}
            return {"state": "check" if settled else "uncertain", **choice}
        try:
            return await self._pending(stamp)
        except OverviewUnavailable:
            original = await self._decline_only(stamp)
            return {"state": "dismiss_only", "action_id": original.projection.action_id,
                    "version": original.projection.version}

    async def _decline_only(self, stamp: dict) -> OverviewWorkflowSnapshot:
        """Reconstruct only the frozen decline comparison. Never passed to an acceptance."""
        from mozaiksai.core.session import overview

        scope = StudioScope.model_validate(stamp["scope"])
        await self._owner(scope)
        await self._historical_source(scope)
        scoped = self.host.router.for_target(scope.binding.target_app_id)
        saved = await scoped.get_session_snapshot(app_id=scope.host_app_id, user_id=scope.owner_user_id)
        pending = saved.get("pending_harness_decision")
        if (not pending or stamp.get("phase") != "pending" or pending["decision_id"] != stamp["decision_id"]
                or pending["revision_id"] != scope.revision_id or saved.get("pending_transition_id")):
            raise OverviewUnavailable
        change = await overview.get_build_record_store().get_change_request(
            app_id=scope.binding.target_app_id, change_request_id=stamp["decision_id"],
        )
        if change is None:
            raise OverviewUnavailable
        def encode(value):
            return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if hashlib.sha256(encode(change.model_dump(mode="json"))).hexdigest() != stamp["original"]["change_sha256"]:
            raise OverviewUnavailable
        action = json.loads(scope.review_action)
        evidence = {"registry": stamp["registry_digest"], "pending": pending, "proposal": change.router_decision}
        version = hashlib.sha256(encode([stamp["scope"], action, evidence])).hexdigest()
        return OverviewWorkflowSnapshot(
            scope=scope, projection=OverviewProjection(
                action_id=stamp["action_id"], version=version, label=action["label"], type=action["type"],
            ),
            session_id=saved["session_id"], session_updated_at=saved["updated_at"],
            current_chat_id=saved["current_chat_id"], journey_instance_id=saved["journey_instance_id"],
            decision_id=stamp["decision_id"], change_request_id=stamp["decision_id"],
            decision_type=stamp["decision_type"], action_type=stamp["action_type"], workflow_id=stamp["workflow_id"],
            journey_id=stamp["journey_id"], registry_digest=stamp["registry_digest"], _pending_json=encode(pending),
        )

    async def _pending(self, stamp: dict) -> dict:
        view = await self._actions().propose(self.user, self.dashboard, OverviewIntent(action_id=stamp["action_id"]))
        if view is None:
            raise OverviewUnavailable
        review = await self._actions().revalidate_for_claim(
            self.user, self.dashboard, OverviewSelection(action_id=view.action_id, version=view.version),
        )
        if review.scope.model_dump(mode="json") != stamp["scope"] or review.decision_id != stamp["decision_id"]:
            raise OverviewUnavailable
        pending = review.expected_pending_decision
        return {"state": "pending", **view.model_dump(), "message": pending["message"],
                "rationale": pending["rationale"], "decision_type": review.decision_type}

    async def _authorize(self, review: OverviewWorkflowSnapshot) -> bool:
        # Called before AND after consumption. Do not require a pending waiter after the claim.
        source = await self._load(self.user, self.dashboard, review.projection.action_id)
        self._verify(source, review.projection.action_id, review.expected_pending_decision)
        return source.scope == review.scope

    async def answer(self, selection: OverviewSelection, *, accepted: bool) -> dict:
        stamp, receipt, _ = await self._record()
        if not stamp or type(accepted) is not bool:
            raise OverviewUnavailable
        if accepted is False:
            if receipt:
                if (receipt["phase"] != "claimed" or "binding" in receipt or "fence" in receipt
                        or selection.version != stamp["version"] or selection.action_id != stamp["action_id"]):
                    raise OverviewUnavailable
                try:
                    await reconcile_overview(
                        self.host.router, StudioScope.model_validate(stamp["scope"]), stamp["decision_id"],
                        registry=self._owner, abort_unstarted=True,
                    )
                except OverviewNotStarted:
                    # The active cursor was restored. Look up only the aborted
                    # attempt, never the restored or a successor decision.
                    scope = StudioScope.model_validate(stamp["scope"])
                    await self._owner(scope)
                    await self._historical_source(scope)
                    coll = await self.host.router._store._coll()
                    if await coll.find_one({
                        "_id": SessionStateStore.session_id_for_scope(
                            scope.host_app_id, scope.owner_user_id, scope.binding.target_app_id,
                        ),
                        "app_id": scope.host_app_id, "user_id": scope.owner_user_id,
                        "target_app_id": scope.binding.target_app_id,
                        receipt_key(stamp["decision_id"]): {"identity": stamp, "phase": "not_started"},
                    }, {"_id": 1}):
                        return {"state": "idle"}
                raise OverviewUnavailable
            original = await self._decline_only(stamp)
            if selection.action_id != original.projection.action_id or selection.version != original.projection.version:
                raise OverviewUnavailable
            await resolve_overview(
                self.host.router, original, accepted=False, authorize=self._authorize, registry=self._owner,
            )
            return {"state": "idle"}
        if receipt:
            raise OverviewUnavailable
        review = await self._actions().revalidate_for_claim(self.user, self.dashboard, selection)
        if (review.scope.model_dump(mode="json") != stamp["scope"] or review.decision_id != stamp["decision_id"]
                or not await self._authorize(review)):
            raise OverviewUnavailable
        chat = await resolve_overview(
            self.host.router, review, accepted=True, authorize=self._authorize, registry=self._owner,
        )
        return await self.reconcile(selection, expected=chat)

    async def reconcile(self, selection: OverviewSelection, *, expected: str | None = None) -> dict:
        stamp, receipt, _ = await self._record()
        if not receipt or stamp["version"] != selection.version or stamp["action_id"] != selection.action_id:
            raise OverviewUnavailable
        if receipt["phase"] in ("dismissed", "not_started"):
            return {"state": "idle"}
        scope = await self._resume_scope(stamp)
        chat = await reconcile_overview(self.host.router, scope, stamp["decision_id"], registry=self._owner)
        if not chat:
            return {"state": "idle"}
        if chat in (self.advisor, scope.source_chat_id) or (expected and expected != chat):
            raise OverviewUnavailable
        chat = await finish_overview(
            self.host.router, scope, stamp["decision_id"], chat_id=chat, version=stamp["version"],
            registry=self._owner, finished=self.host.finished, finish_once=self.host.finish_once,
        )
        await self._owner(scope)
        await self._resume_scope(stamp)
        return {"state": "launched", "chat_id": chat, "workflow_id": stamp["workflow_id"]}


def create_overview_router(authenticate: Callable) -> APIRouter:
    routes = APIRouter(prefix="/api/studio/apps/{dashboard}/advisor/{advisor}/review")

    async def active(request: Request, response: Response, dashboard: BuildIdentity, advisor: BuildIdentity,
                     principal: UserPrincipal = Depends(authenticate)) -> Handoff:
        response.headers["Cache-Control"] = "no-store"
        host = getattr(request.app.state, "overview_handoffs", None)
        if not isinstance(host, OverviewHost) or not principal.is_authenticated or principal.chat_id:
            raise HTTPException(404, "Review unavailable")
        try:
            return host.for_chat(principal, dashboard, advisor)
        except OverviewUnavailable:
            raise HTTPException(404, "Review unavailable") from None

    async def checked(operation):
        try:
            return await operation
        except (OverviewUnavailable, ValueError, TypeError, KeyError):
            raise HTTPException(409, "Review unavailable. Check the selected conversation.") from None
        except Exception:
            raise HTTPException(503, "Could not verify review status.") from None

    @routes.get("")
    async def review(handoff: Annotated[Handoff, Depends(active)]):
        return await checked(handoff.read())

    @routes.post("/confirm")
    async def confirm(selection: OverviewSelection, handoff: Annotated[Handoff, Depends(active)]):
        return await checked(handoff.answer(selection, accepted=True))

    @routes.post("/cancel")
    async def cancel(selection: OverviewSelection, handoff: Annotated[Handoff, Depends(active)]):
        return await checked(handoff.answer(selection, accepted=False))

    @routes.post("/reconcile")
    async def reconcile(selection: OverviewSelection, handoff: Annotated[Handoff, Depends(active)]):
        return await checked(handoff.reconcile(selection))

    return routes
