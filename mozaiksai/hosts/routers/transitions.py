"""Workflow transitions and session-decision router.

Routes:
    GET  /api/transitions/{transition_id}  — fetch a single transition by id
    POST /api/transitions/resolve          — resolve and launch a transition
    GET  /api/session/state                — current session snapshot
    POST /api/session/decisions/resolve    — resolve a pending harness decision
"""
from __future__ import annotations

import re
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from mozaiksai.core.auth import UserPrincipal, require_user_scope
from mozaiksai.core.auth.dependencies import resolve_scope_from_principal
from mozaiksai.core.session.build_binding import BuildIdentity, RefinementModel
from mozaiksai.core.session.launcher import launch_transition
from mozaiksai.hosts.source_path_policy import authorize_http_workflow_source_paths

router = APIRouter(tags=["transitions"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_pack_graph_or_404():
    from mozaiksai.core.workflow.pack.config import load_global_pack_graph

    pack = load_global_pack_graph()
    if pack is None:
        raise HTTPException(status_code=404, detail="No extension registry found")
    return pack


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class TransitionResolveRequest(BaseModel):
    transition_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    option_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    journey_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    context_variables: dict[str, Any] = Field(default_factory=dict)
    app_id: str | None = None
    user_id: str | None = None
    build_registry_id: BuildIdentity | None = None
    source_chat_id: BuildIdentity | None = None
    refinement_model: RefinementModel | None = None


class SessionPendingDecisionResolveRequest(BaseModel):
    decision_id: str
    action_id: str | None = None
    accepted: bool = True
    source_chat_id: BuildIdentity | None = None
    build_registry_id: BuildIdentity | None = None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/api/transitions/{transition_id}")
async def get_transition_by_id(transition_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", transition_id):
        raise HTTPException(status_code=400, detail="Invalid transition id")

    pack = _load_pack_graph_or_404()
    from mozaiksai.core.workflow.pack.config import get_transition

    transition = get_transition(pack, transition_id)
    if transition is None:
        raise HTTPException(status_code=404, detail=f"Transition '{transition_id}' not found")
    return transition.model_dump(exclude_none=True)


@router.post("/api/transitions/resolve")
async def resolve_transition_route(
    body: TransitionResolveRequest,
    principal: UserPrincipal = Depends(require_user_scope),
    # FastAPI injects the concrete Request type. Direct calls may omit it.
    request: Request = cast(Request, None),
):
    from logs.logging_config import get_workflow_logger

    _logger = get_workflow_logger("transitions_router")
    authorize_http_workflow_source_paths(body.context_variables, principal=principal)
    try:
        app_id, user_id = resolve_scope_from_principal(principal, app_id=body.app_id, user_id=body.user_id)
        selected_model: RefinementModel | None = None
        hosts: set[str] = getattr(request.app.state, "mozaiks_repo_host_bootstrap_hosts", set()) if request else set()
        studio_create = "studio" in hosts and body.transition_id in {
            "app_type_selector", "brownfield_path_selector", "brownfield_repo_input",
        }
        if studio_create or body.refinement_model is not None:
            from mozaiksai.core.auth.anonymous_access import (
                ANONYMOUS_PROVENANCE,
                STUDIO_PUBLIC_MESSAGE,
            )

            if "studio" not in hosts or principal.auth_provenance == ANONYMOUS_PROVENANCE:
                raise HTTPException(status_code=403, detail=STUDIO_PUBLIC_MESSAGE)
            from mozaiksai.hosts.studio_model_policy import select_studio_model

            selected_model = await select_studio_model(principal, body.refinement_model)
        if (
            studio_create and body.transition_id == "app_type_selector" and body.option_id == "greenfield_app"
            and body.build_registry_id and not body.source_chat_id
        ):
            from mozaiksai.hosts.studio_validator import check_selector_build, local_studio

            if local_studio():
                await check_selector_build(
                    _load_pack_graph_or_404(), app_id=app_id, user_id=user_id,
                    build_registry_id=body.build_registry_id,
                )
        launch_result = await launch_transition(
            app_id=app_id,
            user_id=user_id,
            transition_id=body.transition_id,
            option_id=body.option_id,
            journey_id=body.journey_id,
            context_variables=body.context_variables or {},
            build_registry_id=body.build_registry_id,
            source_chat_id=body.source_chat_id,
            refinement_model=selected_model,
        )
    except HTTPException:
        raise
    except ValueError as route_err:
        raise HTTPException(status_code=400, detail=str(route_err)) from route_err
    except Exception as route_err:
        _logger.error("Transition resolution failed: %s", route_err, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to resolve transition") from route_err

    if launch_result.resolution_type == "transition":
        if launch_result.transition is None or not launch_result.next_transition_id:
            raise HTTPException(status_code=500, detail="Transition launch did not return the next transition")
        return {
            "resolution_type": "transition",
            "transition_id": body.transition_id,
            "option_id": launch_result.option_id,
            "journey_id": launch_result.journey_id,
            "next_transition_id": launch_result.next_transition_id,
            "transition": launch_result.transition.model_dump(exclude_none=True),
            "context_variables": launch_result.context_variables,
        }

    workflow_launch = launch_result.workflow_launch
    if workflow_launch is None:
        raise HTTPException(status_code=500, detail="Workflow transition launch did not start a workflow")

    if launch_result.resolution_type == "chat_session":
        return {
            "resolution_type": "chat_session",
            "chat_id": workflow_launch.chat_id,
            "workflow_id": workflow_launch.workflow_id,
            "option_id": launch_result.option_id,
            "journey_id": workflow_launch.journey_id,
            "websocket_url": workflow_launch.websocket_url,
            "context_variables": launch_result.context_variables,
        }

    return {
        "resolution_type": "workflow",
        "chat_id": workflow_launch.chat_id,
        "workflow_id": workflow_launch.workflow_id,
        "option_id": launch_result.option_id,
        "requested_workflow_id": workflow_launch.requested_workflow_id,
        "journey_id": workflow_launch.journey_id,
        "websocket_url": workflow_launch.websocket_url,
        "context_variables": launch_result.context_variables,
        "routing_explanation": workflow_launch.routing_explanation,
        "rerouted_by_dependency": workflow_launch.rerouted_by_dependency,
    }


async def _selected_session_router(
    *, app_id: str, user_id: str, source_chat_id: str | None, build_registry_id: str | None,
):
    from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
    from mozaiksai.core.session import get_session_router, get_session_router_for_chat

    if source_chat_id is not None and build_registry_id is not None:
        raise HTTPException(status_code=400, detail="Choose one workflow session selector")
    try:
        if source_chat_id is not None:
            return await get_session_router_for_chat(app_id=app_id, user_id=user_id, chat_id=source_chat_id)
        router = get_session_router()
        if build_registry_id is not None:
            fields = await get_platform_hooks().call_chat_session_fields(
                app_id=app_id, user_id=user_id, workflow_name="", chat_id="", phase="route",
                build_registry_id=build_registry_id,
            )
            if not fields.get("target_app_id"):
                raise ValueError("Registered workflow target is unavailable")
            router = router.for_target(fields["target_app_id"])
        return router
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Workflow session is not available") from exc


@router.get("/api/session/state")
async def get_session_state(
    app_id: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
    source_chat_id: BuildIdentity | None = Query(default=None),
    build_registry_id: BuildIdentity | None = Query(default=None),
    principal: UserPrincipal = Depends(require_user_scope),
):
    scoped_app_id, scoped_user_id = resolve_scope_from_principal(principal, app_id=app_id, user_id=user_id)
    session_router = await _selected_session_router(
        app_id=scoped_app_id, user_id=scoped_user_id,
        source_chat_id=source_chat_id, build_registry_id=build_registry_id,
    )
    snapshot = await session_router.get_session_snapshot(
        app_id=scoped_app_id,
        user_id=scoped_user_id,
    )
    return {"session_state": snapshot}


@router.post("/api/session/decisions/resolve")
async def resolve_session_pending_decision(
    body: SessionPendingDecisionResolveRequest,
    principal: UserPrincipal = Depends(require_user_scope),
):
    scoped_app_id, scoped_user_id = resolve_scope_from_principal(principal, app_id=None, user_id=None)
    session_router = await _selected_session_router(
        app_id=scoped_app_id, user_id=scoped_user_id,
        source_chat_id=body.source_chat_id, build_registry_id=body.build_registry_id,
    )
    snapshot = await session_router.resolve_pending_harness_decision(
        app_id=scoped_app_id,
        user_id=scoped_user_id,
        decision_id=body.decision_id,
        action_id=body.action_id,
        accepted=body.accepted,
    )
    return {"session_state": snapshot}


__all__ = ["router"]
