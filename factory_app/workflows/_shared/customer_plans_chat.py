"""App-bound, standalone SubscriptionContractDesigner edits of live plan drafts."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from factory_app.app.modules.app_registry.backend.service import AppRegistryService
from factory_app.workflows._shared import subscription_revision
from mozaiksai.core.artifacts import ArtifactLifecycleStatus, get_artifact_store
from mozaiksai.core.data.models import WorkflowStatus
from mozaiksai.core.multitenant import build_app_scope_filter
from mozaiksai.core.runtime.app.live_catalog import CustomerPlans
from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig
from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
from mozaiksai.core.session.launcher import (
    _PERSISTENCE_MANAGER,
    admit_launch_context,
    create_routed_chat_session,
)
from mozaiksai.core.workflow.context.context_utils import context_to_dict

_WORKFLOW = "SubscriptionContractDesigner"


async def _current_build(artifact_store: Any, *, app_id: str, owner_user_id: str, build_id: str) -> Any:
    record = await artifact_store.get_build_record(app_id=app_id, build_record_id=build_id)
    if (not record or record.id != build_id or record.app_id != app_id or record.build_family != "app_bundle"
            or record.lifecycle_status != ArtifactLifecycleStatus.CURRENT
            or record.commit_metadata.author_user_id != owner_user_id or record.app_validation_status != "passed"):
        raise PermissionError("The selected app no longer has this accepted subscription build.")
    return record


async def open_subscription_chat(
    catalog: CustomerPlans, *, chat_app_id: str, build_registry_id: str, request: str,
    expected_version: int, artifact_store: Any,
) -> dict[str, str]:
    """Open or resume only this owner's selected draft. Never launch a build journey."""
    actor = catalog.owner_user_id
    record = await _current_build(
        artifact_store, app_id=catalog.app_id, owner_user_id=actor, build_id=catalog.build_id,
    )
    baseline = await subscription_revision.capture_subscription_revision_baseline(
        app_record=record, owner_user_id=actor, build_registry_id=build_registry_id, artifact_store=artifact_store,
    )
    if SubscriptionsConfig.model_validate(baseline["catalog"]).model_dump(mode="json") != catalog.seed:
        raise ValueError("The approved build and generated subscription contract differ.")
    state = await catalog.read()
    if type(expected_version) is not int or state["version"] != expected_version:
        raise RuntimeError("Customer plans changed. Reload before opening the chat.")
    result = {"app_id": chat_app_id, "workflow_id": _WORKFLOW}
    persistence = _PERSISTENCE_MANAGER
    allowed, reason = await get_platform_hooks().call_chat_prereqs(chat_app_id, actor, _WORKFLOW, persistence)
    if not allowed:
        raise PermissionError(reason or "The subscription chat is unavailable.")
    chat_id = state["chat_id"] or str(uuid4())
    binding = await AppRegistryService().resolve_build_binding(
        owner_user_id=actor, app_id=chat_app_id, chat_id=chat_id, workflow_name=_WORKFLOW,
        build_registry_id=build_registry_id, persisted_binding=baseline["app_binding"],
    )
    if state["chat_id"]:
        saved = await (await persistence._coll()).find_one({
            "_id": chat_id, "workflow_name": _WORKFLOW, "user_id": actor, **build_app_scope_filter(chat_app_id),
            "run_build_binding": binding.model_dump(), "trigger_meta.catalog_build_id": catalog.build_id,
            "trigger_meta.catalog_version": expected_version,
        }, {"status": 1})
        if not saved:
            raise PermissionError("The saved subscription chat cannot be verified for this app.")
        if saved["status"] == WorkflowStatus.IN_PROGRESS:
            return {**result, "chat_id": chat_id}
        chat_id = str(uuid4())
    if not isinstance(request, str) or not request.strip() or len(request) > 3000:
        raise ValueError("Describe your changes in 1 to 3000 characters.")
    context = admit_launch_context(_WORKFLOW, {
        "subscription_revision_baseline": baseline, "design_docs_artifact_version_id": baseline["design_record"]["_id"],
        "refinement_request": request.strip(), "build_mode": "revision",
        "customer_plans_edit": {
            "app_id": catalog.app_id, "build_id": catalog.build_id, "version": expected_version + 1,
            "live": state["live"], "draft": state["draft"], "editable_features": state["features"],
            "replacements": state["replacements"],
        },
    })
    await create_routed_chat_session(
        workflow_id=_WORKFLOW, app_id=chat_app_id, user_id=actor, chat_id=chat_id,
        context_variables=context, persistence_manager=persistence, session_fields={"run_build_binding": binding.model_dump()},
        trigger_meta={"trigger_source": "manual", "resolved_workflow_id": _WORKFLOW,
                      "catalog_build_id": catalog.build_id, "catalog_version": expected_version + 1},
    )
    try:
        await catalog.bind_chat(chat_id, expected_version)
    except Exception:
        await persistence.mark_chat_failed(chat_id, app_id=chat_app_id)
        raise
    return {**result, "chat_id": chat_id}


async def stage_subscription_chat(context: Any, proposal: dict[str, Any]) -> None:
    """Recheck the exact approved app before writing the review to its shared draft."""
    baseline = subscription_revision.subscription_revision_baseline(context)
    data = context_to_dict(context)
    if not baseline or not data.get("customer_plans_edit") or not data.get("chat_id"):
        raise PermissionError("A verified subscription editor session is required.")
    app_id = baseline.app_binding.target_app_id
    await _current_build(
        get_artifact_store(), app_id=app_id, owner_user_id=baseline.owner_user_id, build_id=baseline.app_bundle_id,
    )
    await AppRegistryService().resolve_build_binding(
        owner_user_id=baseline.owner_user_id, app_id=data["app_id"], chat_id=data["chat_id"], workflow_name=_WORKFLOW,
        build_registry_id=baseline.app_binding.build_registry_id, persisted_binding=baseline.app_binding.model_dump(),
        resume=True,
    )
    await CustomerPlans.stage_chat(
        app_id=app_id, owner_user_id=baseline.owner_user_id, build_id=baseline.app_bundle_id, chat_id=data["chat_id"],
        version=data["customer_plans_edit"]["version"], seed=SubscriptionsConfig.model_validate(baseline.catalog),
        proposal=SubscriptionsConfig.model_validate(proposal),
    )
