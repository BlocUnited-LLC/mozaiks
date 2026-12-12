from __future__ import annotations

from typing import TYPE_CHECKING

from logs.logging_config import get_core_logger
from mozaiksai.core.artifacts import BuildRecordStore, get_artifact_store
from mozaiksai.core.session.persistence import SessionStateStore

if TYPE_CHECKING:
    from .implementations.refinement_router import RefinementRequest, RefinementRoutingDecision

logger = get_core_logger("control_plane_invalidation")


class ArtifactInvalidationService:
    """Persist stale build record status for revision requests.

    Marks stale, by id, the build records that the request and the session's
    ``artifact_version_refs`` name for the families in the routing decision's
    impact set. It does not propagate staleness to downstream families.
    """

    def __init__(
        self,
        *,
        session_store: SessionStateStore | None = None,
        artifact_store: BuildRecordStore | None = None,
    ) -> None:
        self._session_store = session_store
        self._artifact_store = artifact_store

    async def invalidate_for_change_request(
        self,
        *,
        refinement_request: RefinementRequest,
        routing_decision: RefinementRoutingDecision,
        change_request_id: str | None,
        artifact_store: BuildRecordStore | None = None,
    ) -> dict[str, object]:
        resolved_change_request_id = str(change_request_id or "").strip() or None
        affected_build_families = [
            str(kind).strip()
            for kind in list(routing_decision.impact_set.affected_declarative_families or [])
            if str(kind).strip()
        ]
        if not resolved_change_request_id:
            return {
                "change_request_id": None,
                "affected_build_families": affected_build_families,
                "invalidated_build_record_ids": [],
            }

        if not routing_decision.impact_set.requires_rebuild:
            return {
                "change_request_id": resolved_change_request_id,
                "affected_build_families": affected_build_families,
                "invalidated_build_record_ids": [],
            }

        app_id = str(refinement_request.artifact_app_id or "").strip()
        if not app_id:
            return {
                "change_request_id": resolved_change_request_id,
                "affected_build_families": affected_build_families,
                "invalidated_build_record_ids": [],
            }

        resolved_store = artifact_store or self._artifact_store or get_artifact_store()
        reason = f"change_request:{resolved_change_request_id}"

        # --- Invalidation by id via session-tracked version refs ---
        artifact_version_refs: dict[str, str] = {}
        user_id = str(refinement_request.user_id or "").strip()
        if user_id:
            try:
                state = await (self._session_store or SessionStateStore()).load(app_id=app_id, user_id=user_id)
            except Exception as exc:
                logger.warning("Failed to load session state for artifact invalidation: %s", exc)
                state = None
            if state is not None:
                artifact_version_refs.update(dict(state.artifact_version_refs or {}))

        request_build_family = str(refinement_request.build_family or "").strip()
        request_build_record_id = str(refinement_request.build_record_id or "").strip()
        if request_build_family and request_build_record_id:
            artifact_version_refs[request_build_family] = request_build_record_id

        if not affected_build_families and request_build_family:
            affected_build_families = [request_build_family]

        invalidated_build_record_ids: list[str] = []
        if artifact_version_refs and affected_build_families:
            invalidated_build_record_ids = await resolved_store.invalidate_artifact_version_refs(
                app_id=app_id,
                artifact_version_refs=artifact_version_refs,
                affected_artifact_kinds=affected_build_families,
                reason=reason,
            )

        return {
            "change_request_id": resolved_change_request_id,
            "affected_build_families": affected_build_families,
            "invalidated_build_record_ids": invalidated_build_record_ids,
        }


_invalidation_service: ArtifactInvalidationService | None = None


def get_artifact_invalidation_service() -> ArtifactInvalidationService:
    global _invalidation_service
    if _invalidation_service is None:
        _invalidation_service = ArtifactInvalidationService()
    return _invalidation_service


__all__ = ["ArtifactInvalidationService", "get_artifact_invalidation_service"]
