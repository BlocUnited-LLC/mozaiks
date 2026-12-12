"""Workflow catalog and ordinary app launch router.

Routes:
    GET  /api/workflows         — list all available workflows
    GET  /api/workflows/config  — full workflow config objects
    POST /api/workflows/trigger — ordinary app page/action workflow launch
"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from logs.logging_config import get_workflow_logger
from mozaiksai.core.auth import UserPrincipal, require_any_auth, require_user_scope
from mozaiksai.core.auth.dependencies import resolve_scope_from_principal, validate_path_id
from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
from mozaiksai.core.session.launcher import launch_prepared_workflow, prepare_routed_workflow_launch
from mozaiksai.hosts.source_path_policy import authorize_http_workflow_source_paths

router = APIRouter(tags=["workflows"])
logger = get_workflow_logger("workflows_router")


class AppWorkflowTriggerRequest(BaseModel):
    """Ordinary app launches; Studio owns refinement and build management."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: str = Field(min_length=1, max_length=128)
    trigger_source: Literal["page", "action", "route", "manual", "chat", "transition"] = "page"
    context_variables: dict[str, Any] = Field(default_factory=dict)
    action_id: str | None = Field(default=None, max_length=128)
    journey_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    app_id: str | None = None
    user_id: str | None = None


def _require_interactive_workflow(workflow_id: str) -> None:
    from mozaiksai.core.workflow.workflow_manager import workflow_manager

    validate_path_id(workflow_id, "workflow_id")
    if workflow_id not in workflow_manager.get_all_workflow_names():
        raise HTTPException(status_code=404, detail=f"Workflow '{workflow_id}' not found")
    config = workflow_manager.get_config(workflow_id)
    if config.get("workflow_startup_mode") == "BackendOnly":
        raise HTTPException(status_code=403, detail="This workflow is available only through its declared event triggers")


@router.post("/api/workflows/trigger")
async def trigger_app_workflow(
    body: AppWorkflowTriggerRequest,
    principal: UserPrincipal = Depends(require_user_scope),
):
    app_id, user_id = resolve_scope_from_principal(principal, app_id=body.app_id, user_id=body.user_id)
    authorize_http_workflow_source_paths(body.context_variables, principal=principal)
    _require_interactive_workflow(body.workflow_id)
    try:
        prepared = await prepare_routed_workflow_launch(
            workflow_id=body.workflow_id, app_id=app_id, user_id=user_id,
            trigger_source=body.trigger_source, context_variables=body.context_variables,
            journey_id=body.journey_id,
            extra_trigger_meta={"action_id": body.action_id},
        )
        _require_interactive_workflow(prepared.workflow_id)
        launch = await launch_prepared_workflow(prepared)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("App workflow launch failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to start workflow") from exc
    return {
        "execution_mode": "workflow", "chat_id": launch.chat_id, "workflow_id": launch.workflow_id,
        "requested_workflow_id": launch.requested_workflow_id, "journey_id": launch.journey_id,
        "websocket_url": launch.websocket_url, "trigger_source": launch.trigger_source,
        "routing_explanation": launch.routing_explanation, "rerouted_by_dependency": launch.rerouted_by_dependency,
    }


@router.get("/api/workflows")
async def get_workflows(
    principal: UserPrincipal = Depends(require_any_auth),
):
    _ = principal
    from mozaiksai.core.workflow.startup_messages import (
        load_workflow_launch_entries,
        resolve_workflow_launch_taxonomy,
    )
    from mozaiksai.core.workflow.workflow_manager import workflow_manager

    ordered_names = get_platform_hooks().call_workflow_ordering(sorted(workflow_manager.get_all_workflow_names()))
    registry_entries = load_workflow_launch_entries()
    workflows = []
    for workflow_name in ordered_names:
        config = workflow_manager.get_config(workflow_name)
        startup_mode = str(config.get("workflow_startup_mode") or "").strip() or "AgentDriven"
        launch_taxonomy = resolve_workflow_launch_taxonomy(
            workflow_name,
            workflow_startup_mode=startup_mode,
            registry_entries=registry_entries,
        )
        structured_outputs = workflow_manager.get_structured_output_registry(workflow_name)
        structured_output_components = {
            agent_name: model_name
            for agent_name, model_name in structured_outputs.items()
            if model_name
        }
        workflows.append({
            "name": workflow_name,
            "display_name": config.get("display_name") or config.get("name") or workflow_name,
            "initial_agent": config.get("initial_agent"),
            "visual_agents": config.get("visual_agents") or [],
            "startup_mode": startup_mode,
            "workflow_startup_mode": startup_mode,
            "interaction_mode": launch_taxonomy.get("interaction_mode"),
            "launch_behavior": launch_taxonomy.get("launch_behavior"),
            "handoff_style": launch_taxonomy.get("handoff_style"),
            "structured_outputs": structured_outputs,
            "structured_output_components": structured_output_components,
            "status": "ready",
        })
    return {"workflows": workflows}


@router.get("/api/workflows/config")
async def get_workflow_configs(
    principal: UserPrincipal = Depends(require_any_auth),
):
    _ = principal
    from mozaiksai.core.workflow.workflow_manager import workflow_manager

    ordered_names = get_platform_hooks().call_workflow_ordering(sorted(workflow_manager.get_all_workflow_names()))
    return {workflow_name: workflow_manager.get_config(workflow_name) for workflow_name in ordered_names}


__all__ = ["router"]
