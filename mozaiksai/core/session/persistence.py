from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager

from .model import (
    PendingDecisionAction,
    PendingHarnessDecision,
    RevisionEntry,
    RoutingDecision,
    SequenceStatus,
    SessionLifecycle,
    SessionState,
)

if TYPE_CHECKING:
    from mozaiksai.core.dashboard.actions import OverviewScope

    from .overview import OverviewTurn


def _coerce_datetime(value: Any, *, fallback: datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=UTC)
            return parsed
        except Exception:
            return fallback
    return fallback


def _coerce_string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key or "").strip()
        val = str(raw_value or "").strip()
        if key and val:
            normalized[key] = val
    return normalized


def _coerce_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _coerce_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    normalized: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            normalized.append(text)
    return normalized


def _default_sequence_status(lifecycle_state: SessionLifecycle) -> SequenceStatus:
    if lifecycle_state == SessionLifecycle.COMPLETED:
        return SequenceStatus.COMPLETED
    if lifecycle_state == SessionLifecycle.STALE:
        return SequenceStatus.STALE
    return SequenceStatus.IN_PROGRESS


def _coerce_revision_history(value: Any, *, fallback: datetime) -> list[RevisionEntry]:
    if not isinstance(value, list):
        return []
    entries: list[RevisionEntry] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        revision_id = str(item.get("revision_id") or "").strip()
        if not revision_id:
            continue
        entries.append(
            RevisionEntry(
                revision_id=revision_id,
                change_request_id=str(item.get("change_request_id") or "").strip() or None,
                scope=str(item.get("scope") or "").strip() or None,
                origin_workflow=str(item.get("origin_workflow") or "").strip() or None,
                target_workflow=str(item.get("target_workflow") or "").strip() or None,
                from_version_refs=_coerce_string_map(item.get("from_version_refs")),
                to_version_refs=_coerce_string_map(item.get("to_version_refs")),
                timestamp=_coerce_datetime(item.get("timestamp"), fallback=fallback),
            )
        )
    return entries


def _coerce_pending_actions(value: Any) -> list[PendingDecisionAction]:
    if not isinstance(value, list):
        return []
    actions: list[PendingDecisionAction] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        action_id = str(item.get("action_id") or "").strip()
        label = str(item.get("label") or "").strip()
        if not action_id or not label:
            continue
        actions.append(
            PendingDecisionAction(
                action_id=action_id,
                label=label,
                action_type=str(item.get("action_type") or "run_workflow").strip() or "run_workflow",
                workflow_id=str(item.get("workflow_id") or "").strip() or None,
                metadata=_coerce_dict(item.get("metadata")),
            )
        )
    return actions


def _coerce_pending_harness_decision(
    value: Any,
    *,
    fallback: datetime,
) -> PendingHarnessDecision | None:
    if not isinstance(value, dict):
        return None
    decision_id = str(value.get("decision_id") or "").strip()
    decision_type = str(value.get("decision_type") or "").strip()
    message = str(value.get("message") or "").strip()
    rationale = str(value.get("rationale") or "").strip()
    if not decision_id or not decision_type or not message or not rationale:
        return None
    return PendingHarnessDecision(
        decision_id=decision_id,
        decision_type=decision_type,
        message=message,
        rationale=rationale,
        confidence=float(value.get("confidence") or 0.0),
        recommended_workflow_id=str(value.get("recommended_workflow_id") or "").strip() or None,
        selected_paths=_coerce_string_list(value.get("selected_paths")),
        clarification_question=str(value.get("clarification_question") or "").strip() or None,
        change_request_id=str(value.get("change_request_id") or "").strip() or None,
        revision_id=str(value.get("revision_id") or "").strip() or None,
        requires_confirmation=bool(value.get("requires_confirmation", False)),
        trigger_source=str(value.get("trigger_source") or "refinement").strip() or "refinement",
        requested_workflow_id=str(value.get("requested_workflow_id") or "").strip() or None,
        journey_id=str(value.get("journey_id") or "").strip() or None,
        context_variables=_coerce_dict(value.get("context_variables")),
        trigger_payload=_coerce_dict(value.get("trigger_payload")),
        actions=_coerce_pending_actions(value.get("actions")),
        metadata=_coerce_dict(value.get("metadata")),
        created_at=_coerce_datetime(value.get("created_at"), fallback=fallback),
    )


class SessionStateStore:
    """Persistence layer for SessionRouter state."""

    def __init__(self, persistence: AG2PersistenceManager | None = None) -> None:
        self._persistence = persistence or AG2PersistenceManager()
        self._overview_writer: str | None = None

    @staticmethod
    def session_id_for_scope(app_id: str, user_id: str, target_app_id: str | None = None) -> str:
        app = str(app_id or "").strip()
        user = str(user_id or "").strip()
        suffix = f"::{target_app_id}" if target_app_id else ""
        return f"session_router::{app}::{user}{suffix}"

    async def _coll(self):
        coll_getter = getattr(self._persistence, "_coll", None)
        if callable(coll_getter):
            try:
                return await coll_getter("SessionRouterState")
            except TypeError:
                pass

        persistence_root = getattr(self._persistence, "persistence", None)
        if persistence_root is None:
            raise TypeError("Persistence backend does not expose SessionRouterState collection access")

        await persistence_root._ensure_client()
        if persistence_root.client is None:
            raise RuntimeError("Mongo client not initialized")
        return persistence_root.client["mozaiksai"]["SessionRouterState"]

    async def load(self, *, app_id: str, user_id: str, target_app_id: str | None = None) -> SessionState | None:
        coll = await self._coll()
        session_id = self.session_id_for_scope(app_id, user_id, target_app_id)
        doc = await coll.find_one({"_id": session_id})
        if not isinstance(doc, dict):
            return None

        now = datetime.now(UTC)
        raw_lifecycle = str(doc.get("lifecycle_state") or SessionLifecycle.INITIAL.value)
        try:
            lifecycle_state = SessionLifecycle(raw_lifecycle)
        except Exception:
            lifecycle_state = SessionLifecycle.INITIAL
        raw_sequence_status = str(doc.get("sequence_status") or "").strip()
        try:
            sequence_status = (
                SequenceStatus(raw_sequence_status)
                if raw_sequence_status
                else _default_sequence_status(lifecycle_state)
            )
        except Exception:
            sequence_status = _default_sequence_status(lifecycle_state)

        return SessionState(
            session_id=session_id,
            _read_at=doc.get("updated_at"),
            _overview_epoch=doc.get("overview_epoch"),
            app_id=str(doc.get("app_id") or app_id),
            user_id=str(doc.get("user_id") or user_id),
            target_app_id=target_app_id,
            sequence_status=sequence_status,
            sequence_completed_at=(
                _coerce_datetime(doc.get("sequence_completed_at"), fallback=now)
                if doc.get("sequence_completed_at") is not None
                else None
            ),
            active_revision_id=str(doc.get("active_revision_id") or "").strip() or None,
            active_change_request_id=str(doc.get("active_change_request_id") or "").strip() or None,
            current_revision_scope=str(doc.get("current_revision_scope") or "").strip() or None,
            revision_origin_workflow=str(doc.get("revision_origin_workflow") or "").strip() or None,
            restart_from_workflow=str(doc.get("restart_from_workflow") or "").strip() or None,
            lifecycle_state=lifecycle_state,
            current_workflow_id=doc.get("current_workflow_id"),
            current_chat_id=doc.get("current_chat_id"),
            journey_instance_id=doc.get("journey_instance_id"),
            journey_key=doc.get("journey_key"),
            journey_registry_digest=doc.get("journey_registry_digest"),
            journey_position=int(doc.get("journey_position") or 0),
            journey_total_steps=int(doc.get("journey_total_steps") or 0),
            pending_transition_id=doc.get("pending_transition_id"),
            pending_harness_decision=_coerce_pending_harness_decision(
                doc.get("pending_harness_decision"),
                fallback=now,
            ),
            last_trigger_source=doc.get("last_trigger_source"),
            last_requested_workflow_id=doc.get("last_requested_workflow_id"),
            last_route_explanation=doc.get("last_route_explanation"),
            artifact_version_refs=_coerce_string_map(doc.get("artifact_version_refs")),
            stale_layers=_coerce_string_map(doc.get("stale_layers")),
            revision_history=_coerce_revision_history(doc.get("revision_history"), fallback=now),
            created_at=_coerce_datetime(doc.get("created_at"), fallback=now),
            updated_at=_coerce_datetime(doc.get("updated_at"), fallback=now),
        )

    async def upsert(
        self, state: SessionState, *, overview_scope: OverviewScope | None = None,
        overview_route: RoutingDecision | None = None, overview_prior: dict[str, str | None] | None = None,
        overview_turn: OverviewTurn | None = None,
    ) -> None:
        if state.pending_harness_decision is not None:
            # Approval snapshots and atomic consumption must compare the same
            # canonical decision that load() reconstructs from the document.
            pending = _coerce_pending_harness_decision(
                asdict(state.pending_harness_decision), fallback=state.updated_at,
            )
            if pending is None:
                raise ValueError("Pending harness decision requires a nonempty id, type, message, and rationale")
            state.pending_harness_decision = pending
        coll = await self._coll()
        payload: dict[str, Any] = asdict(state)
        read_at = payload.pop("_read_at")
        epoch = payload.pop("_overview_epoch")
        payload["_id"] = state.session_id
        payload["lifecycle_state"] = state.lifecycle_state.value
        payload["sequence_status"] = state.sequence_status.value
        # Receipts live outside the serialized session. An old whole-state save
        # cannot restore a consumed decision, even after the guard is released.
        query: dict[str, Any] = {
            "_id": state.session_id,
            "overview_epoch": epoch if epoch else {"$exists": False},
            "overview_guard": {"$exists": False},
        }
        if self._overview_writer:
            if overview_scope or state.pending_harness_decision or not epoch:
                raise ValueError("Invalid launch cursor")
            query["overview_guard"] = {"phase": "claimed", "attempt_id": self._overview_writer}
        if epoch and state.pending_harness_decision:
            from .overview import receipt_key

            query[receipt_key(state.pending_harness_decision.decision_id)] = {"$exists": False}
        if overview_scope is not None:
            from .overview import proposal_guard

            if overview_route is None or overview_prior is None:
                raise ValueError("Missing protected route or previous cursor")
            key, payload["overview_guard"] = await proposal_guard(state, overview_scope, overview_route)
            payload["overview_guard"]["prior"] = overview_prior
            if read_at is not None:
                # This review owns the pending cursor, never the accepted
                # artifacts or historical sequence stored on an existing row.
                payload = {name: payload[name] for name in (
                    "active_revision_id", "active_change_request_id", "lifecycle_state",
                    "pending_harness_decision", "overview_guard", "updated_at",
                    "journey_instance_id", "current_chat_id",
                )}
            if overview_turn is not None:
                # Consume the authenticated turn and create its protected proposal
                # in the same write. A retry cannot mint another decision.
                pending = state.pending_harness_decision
                if not pending:
                    raise ValueError("Missing pending review")
                digest, proof = overview_turn.seal(
                    overview_scope, payload["overview_guard"], pending.trigger_payload.get("refinement_request") or {},
                )
                payload["overview_guard"]["turn"] = proof
                if read_at is None:
                    payload["overview_turns"] = {digest: pending.decision_id}
                else:
                    path = "overview_turns." + digest
                    query[path] = {"$exists": False}
                    payload[path] = pending.decision_id
            query.update({"app_id": overview_scope.host_app_id, "user_id": overview_scope.owner_user_id,
                          "target_app_id": overview_scope.binding.target_app_id,
                          "pending_harness_decision": None, "pending_transition_id": None,
                          key: {"$exists": False}, "updated_at": read_at})
        if epoch or overview_scope:
            payload["overview_epoch"] = uuid4().hex
        if overview_scope and read_at is None:
            inserted = await coll.insert_one(payload)
            if getattr(inserted, "acknowledged", True) is not True:
                raise ValueError("Protected proposal was not acknowledged")
        else:
            result = await coll.update_one(query, {"$set": payload}, upsert=read_at is None and not epoch)
            if result is not None and read_at is not None and result.matched_count != 1:
                raise ValueError("Session changed or reserved by a protected review")
        state._read_at = state.updated_at
        state._overview_epoch = payload.get("overview_epoch")

    async def restore_failed_stage_cursor(
        self, *, app_id: str, user_id: str, target_app_id: str, change_id: str, revision_id: str,
        workflow_id: str, replacement_chat_id: str, failed_chat_id: str,
    ) -> None:
        """Revert a partially bound retry only while it still owns this revision's cursor."""
        coll = await self._coll()
        await coll.update_one(
            {"_id": self.session_id_for_scope(app_id, user_id, target_app_id),
             "app_id": app_id, "user_id": user_id, "target_app_id": target_app_id,
             "active_change_request_id": change_id, "active_revision_id": revision_id,
             "current_workflow_id": workflow_id, "current_chat_id": replacement_chat_id,
             "overview_guard": {"$exists": False}},
            {"$set": {"current_chat_id": failed_chat_id, "updated_at": datetime.now(UTC)}},
        )

    async def claim_journey_advance(self, state: SessionState, *, expected: dict[str, Any]) -> bool:
        """Advance this exact existing phase once; never create a cursor or rewind it."""
        coll = await self._coll()
        fields = (
            "journey_instance_id", "journey_key", "journey_registry_digest", "journey_position", "journey_total_steps",
            "current_workflow_id", "current_chat_id", "pending_transition_id", "sequence_completed_at",
            "active_revision_id", "active_change_request_id", "current_revision_scope", "revision_history",
            "revision_origin_workflow", "restart_from_workflow", "updated_at", "artifact_version_refs", "stale_layers",
        )
        data = asdict(state)
        updates = {key: data[key] for key in fields}
        updates.update(lifecycle_state=state.lifecycle_state.value, sequence_status=state.sequence_status.value)
        result = await coll.update_one(
            {"_id": state.session_id, "app_id": state.app_id, "user_id": state.user_id,
             "target_app_id": state.target_app_id, **expected, "overview_guard": {"$exists": False}},
            {"$set": updates}, upsert=False,
        )
        if result.matched_count == 1:
            return True
        return False

    async def restore_saved_stage_cursor(
        self, *, app_id: str, user_id: str, target_app_id: str, journey_key: str, journey_instance_id: str,
        journey_total_steps: int, expected_workflow_id: str, expected_chat_id: str, expected_position: int,
        workflow_id: str, chat_id: str, journey_position: int,
    ) -> bool:
        """Select a terminal step's history for review without completing or restarting its journey."""
        if not (0 <= expected_position < journey_total_steps and 0 <= journey_position < journey_total_steps):
            return False
        scope = {
            "_id": self.session_id_for_scope(app_id, user_id, target_app_id),
            "app_id": app_id, "user_id": user_id, "target_app_id": target_app_id,
            "overview_guard": {"$exists": False},
            "journey_key": journey_key, "journey_instance_id": journey_instance_id, "journey_total_steps": journey_total_steps,
            "active_revision_id": None, "active_change_request_id": None,
            "pending_transition_id": None, "pending_harness_decision": None,
            "sequence_status": SequenceStatus.IN_PROGRESS.value, "sequence_completed_at": None,
        }
        previous = {
            "current_workflow_id": expected_workflow_id, "current_chat_id": expected_chat_id,
            "journey_position": expected_position, "lifecycle_state": SessionLifecycle.ACTIVE.value,
        }
        restored = {
            "current_workflow_id": workflow_id, "current_chat_id": chat_id,
            "journey_position": journey_position, "lifecycle_state": SessionLifecycle.COMPLETED.value,
        }
        coll = await self._coll()
        result = await coll.update_one({**scope, **previous}, {"$set": {**restored, "updated_at": datetime.now(UTC)}})
        if result.matched_count:
            return True
        # A retry may have lost the acknowledgement of the successful write.
        return await coll.find_one({**scope, **restored}, {"_id": 1}) is not None

    async def consume_pending_harness_decision(self, state: SessionState, *, explanation: str) -> bool:
        """Clear precisely the decision read by this caller, once and without upsert."""
        pending = state.pending_harness_decision
        if pending is None:
            return False
        coll = await self._coll()
        now = datetime.now(UTC)
        epoch = uuid4().hex
        result = await coll.update_one(
            {
                "_id": self.session_id_for_scope(state.app_id, state.user_id, state.target_app_id),
                "app_id": state.app_id,
                "user_id": state.user_id,
                "target_app_id": state.target_app_id,
                "lifecycle_state": SessionLifecycle.AWAITING_DECISION.value,
                "active_revision_id": state.active_revision_id,
                "active_change_request_id": state.active_change_request_id,
                "pending_harness_decision": asdict(pending),
                "overview_guard": {"$exists": False},
                "overview_epoch": state._overview_epoch if state._overview_epoch else {"$exists": False},
            },
            {"$set": {
                "overview_epoch": epoch,
                "pending_harness_decision": None,
                "lifecycle_state": SessionLifecycle.ACTIVE.value,
                "last_route_explanation": explanation,
                "updated_at": now,
            }},
            upsert=False,
        )
        if result.matched_count != 1:
            return False
        state._overview_epoch = epoch
        state._read_at = now
        state.pending_harness_decision = None
        state.lifecycle_state = SessionLifecycle.ACTIVE
        state.last_route_explanation = explanation
        state.updated_at = now
        return True
