"""Notifications router — platform_notifications collection CRUD.

Routes:
    GET    /api/notifications/count
    GET    /api/notifications
    POST   /api/notifications/{notification_id}/read
    POST   /api/notifications/mark-all-read
    DELETE /api/notifications
"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request

from logs.logging_config import get_workflow_logger
from mozaiksai.core.auth import UserPrincipal, require_user_scope
from mozaiksai.core.auth.dependencies import validate_path_id
from mozaiksai.core.runtime.app.module_permissions import resolve_module_permissions
from mozaiksai.core.runtime.composition.platform_hooks import (
    ModuleScopeResolutionError,
    get_platform_hooks,
)

router = APIRouter(tags=["notifications"])
logger = get_workflow_logger("platform_app")

# Fields excluded from notification list responses.
# source_event holds the whole originating event, which can include provider
# IDs (e.g. payment_provider_payment_intent_id) or message text, unless the
# notification rule declares `source_event: reference`; then it holds only the
# event's id, type and related type. Records stored before a rule declared it
# keep the whole event, so the field is always excluded.
_NOTIFICATION_SAFE_PROJECTION: dict[str, int] = {
    "_id": 0,
    "source_event": 0,
    "tenant_id": 0,
    "workspace_id": 0,
    "actor": 0,
    "audience": 0,
}


_SUPPORT_NOTIFICATION_MATCHES: tuple[dict[str, Any], ...] = (
    {"module_id": "workspace_support"},
    {"rule_id": {"$regex": r"^workspace_support\."}},
    {"event_type": {"$regex": r"^domain\.workspace_support\."}},
    {"context.related_type": "workspace_support.request"},
    # Earlier records hold the whole event; new ones keep related_type on the reference.
    {"source_event.payload.related_type": "workspace_support.request"},
    {"source_event.related_type": "workspace_support.request"},
)


async def _verified_notification_scope(
    request: Request, principal: UserPrincipal, app_id: str,
) -> dict[str, Any] | None:
    """Read the host's membership assertion, never request-selected workspace metadata."""
    if not principal.is_authenticated:
        return None
    hooks = get_platform_hooks()
    if hooks.has_notification_scope_resolver:
        return await hooks.call_notification_scope(principal=principal, app_id=app_id)
    # Existing self-hosted membership hooks can still verify a token-bound
    # workspace, but their module permissions are not notification grants.
    if not principal.workspace_id:
        return None
    if not hooks.has_module_scope_resolver:
        # Generated apps without a host membership service can verify their
        # own purchaser against the same profile used by subscription billing.
        # Never extend this to role audiences or other workspace messages.
        from mozaiksai.core.core_config import get_mongo_client
        from mozaiksai.core.profile.identity import is_verified_workspace_member

        if (getattr(request.app.state, "subscriptions_config", None) is None or not principal.tenant_id
                or not await is_verified_workspace_member(
                    get_mongo_client(), app_id=app_id, user_id=principal.user_id,
                    tenant_id=principal.tenant_id, workspace_id=principal.workspace_id,
                )):
            return None
        return {
            "app_id": app_id, "user_id": principal.user_id, "tenant_id": principal.tenant_id,
            "workspace_id": principal.workspace_id, "roles": [], "permissions": [], "subscriber_direct_only": True,
        }
    try:
        scope = await hooks.call_module_scope(
            principal=principal,
            module_name="workspace_support",
            action_name="list_support_requests",
            requested_scope={
                "app_id": app_id,
                "user_id": principal.user_id,
                "tenant_id": None,
                "workspace_id": principal.workspace_id,
            },
            params={},
            request=request,
            default_permissions=resolve_module_permissions(principal, app=request.app),
            fail_closed=True,
        )
    except ModuleScopeResolutionError:
        logger.warning("NOTIFICATION_WORKSPACE_VERIFICATION_FAILED")
        return None
    verified_workspace_id = scope.get("_verified_workspace_id")
    if (scope.get("app_id") != app_id or scope.get("user_id") != principal.user_id
            or verified_workspace_id != principal.workspace_id):
        return None
    return {
        "app_id": app_id,
        "user_id": principal.user_id,
        "tenant_id": scope.get("_verified_tenant_id"),
        "workspace_id": verified_workspace_id,
        "roles": [],
        "permissions": [],
    }


def _notification_workspace_filter(workspace_id: str | None) -> dict[str, Any]:
    # Historical support records have no owner. They cannot be safely assigned
    # to a workspace from their audience or app ID.
    app_wide = {"$nor": list(_SUPPORT_NOTIFICATION_MATCHES)}
    if not workspace_id:
        return app_wide
    return {"$or": [app_wide, {"$expr": {"$eq": ["$workspace_id", workspace_id]}}]}


def _notification_owner_scope_filter(
    tenant_id: str | None, workspace_id: str | None,
) -> dict[str, Any]:
    # Every owner-bearing record needs a current verified membership, including
    # direct recipients and empty audiences. Ownerless broad audiences stay hidden.
    ownerless: dict[str, Any] = {
        "$and": [
            {"workspace_id": {"$exists": False}},
            {"tenant_id": {"$exists": False}},
            {"$or": [{"audience.roles": {"$exists": False}}, {"audience.roles": []}]},
            {"$or": [{"audience.permissions": {"$exists": False}}, {"audience.permissions": []}]},
        ],
    }
    if not workspace_id:
        return ownerless

    workspace_owner = {
        "$or": [
            {"workspace_id": {"$exists": False}},
            {"$expr": {"$eq": ["$workspace_id", workspace_id]}},
        ]
    }
    tenant_owner: dict[str, Any] = {"tenant_id": {"$exists": False}}
    if tenant_id:
        tenant_owner = {
            "$or": [
                tenant_owner,
                {"$expr": {"$eq": ["$tenant_id", tenant_id]}},
            ]
        }
    return {"$or": [
        ownerless,
        {"$and": [
            {"$or": [{"workspace_id": {"$exists": True}}, {"tenant_id": {"$exists": True}}]},
            workspace_owner,
            tenant_owner,
        ]},
    ]}


def _notification_scope_filters(
    tenant_id: str | None, workspace_id: str | None,
) -> list[dict[str, Any]]:
    return [
        _notification_workspace_filter(workspace_id),
        _notification_owner_scope_filter(tenant_id, workspace_id),
    ]


def _notification_query_for_principal(
    principal: UserPrincipal, app_id: str, scope: dict[str, Any] | None,
    *, status: str | None = None, notification_id: str | None = None,
) -> dict[str, Any]:
    tenant_id = scope["tenant_id"] if scope else None
    workspace_id = scope["workspace_id"] if scope else None
    query: dict[str, Any] = {"app_id": app_id}
    if status in {"read", "unread"}:
        query["status"] = status
    if notification_id is not None:
        query["notification_id"] = notification_id
    query["$or"] = _notification_visibility_filter(principal, scope)
    query["$and"] = _notification_scope_filters(tenant_id, workspace_id)
    customer_alert = {
        "module_id": "billing_portal", "rule_id": "subscriber_notice",
        "event_type": "hosted.billing.subscription.notice", "audience.user_ids": [principal.user_id],
    }
    if scope and scope.get("subscriber_direct_only"):
        query["$and"].append({"$or": [{"$and": _notification_scope_filters(None, None)}, customer_alert]})
    other_rules = {"$or": [{"module_id": {"$ne": "billing_portal"}}, {"rule_id": {"$ne": "subscriber_notice"}}]}
    query["$and"].append({"$or": [other_rules, customer_alert]} if principal.is_authenticated else other_rules)
    return query


def _notification_app_id(
    request: Request, principal: UserPrincipal, requested_app_id: str | None = None,
) -> str:
    loaded_app_id = getattr(request.app.state, "loaded_app_id", None)
    if not isinstance(loaded_app_id, str) or not loaded_app_id.strip():
        raise HTTPException(status_code=503, detail="Loaded app identity unavailable")
    if (principal.app_id and principal.app_id != loaded_app_id) or (
        requested_app_id and requested_app_id != loaded_app_id
    ):
        raise HTTPException(status_code=403, detail="App ID does not match the loaded app")
    return loaded_app_id


def _notification_visibility_filter(
    principal: UserPrincipal, scope: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return the $or visibility filter for platform_notifications queries."""
    visibility: list[dict[str, Any]] = [
        {"audience.user_ids": principal.user_id},
    ]
    # Only the current host-verified membership can grant a broad audience.
    # The owner filter below still hides ownerless broad and foreign records.
    if scope:
        if scope["roles"]:
            visibility.append({"audience.roles": {"$in": scope["roles"]}})
        if scope["permissions"]:
            visibility.append({"audience.permissions": {"$in": scope["permissions"]}})
    visibility.append(
        {
            "$and": [
                {"$or": [{"audience.user_ids": {"$exists": False}}, {"audience.user_ids": []}]},
                {"$or": [{"audience.roles": {"$exists": False}}, {"audience.roles": []}]},
                {"$or": [{"audience.permissions": {"$exists": False}}, {"audience.permissions": []}]},
            ]
        }
    )
    return visibility


@router.get("/api/notifications/count")
async def notifications_count_fallback(
    request: Request,
    principal: UserPrincipal = Depends(require_user_scope),
):
    app_id = _notification_app_id(request, principal)
    try:
        from mozaiksai.core.core_config import get_mongo_client

        scope = await _verified_notification_scope(request, principal, app_id)
        collection = get_mongo_client()["mozaiks"]["platform_notifications"]
        unread_count = await collection.count_documents(
            _notification_query_for_principal(principal, app_id, scope, status="unread")
        )
        return {"count": int(unread_count), "unread_count": int(unread_count)}
    except Exception as exc:
        logger.debug("NOTIFICATION_COUNT_SKIPPED: %s", exc)
        return {"count": 0, "unread_count": 0}


@router.get("/api/notifications")
async def list_notifications(
    request: Request,
    status: str = "all",
    limit: int = 50,
    app_id: str | None = None,
    kind: Literal["subscription"] | None = None,
    principal: UserPrincipal = Depends(require_user_scope),
):
    """
    List platform notifications visible to the authenticated principal.

    Returns notifications from the platform_notifications collection filtered by
    direct or app-wide audience and the loaded host app ID.

    Safe fields only — source_event (which may contain provider IDs) is excluded.

    Query params:
        status: "all" | "unread" | "read"  (default: "all")
        limit:  1–200  (default: 50)
        app_id: optional assertion that must match the loaded host app ID
    """
    bounded_limit = max(1, min(int(limit), 200))
    host_app_id = _notification_app_id(request, principal, app_id)

    try:
        from mozaiksai.core.core_config import get_mongo_client

        scope = await _verified_notification_scope(request, principal, host_app_id)
        query = _notification_query_for_principal(principal, host_app_id, scope, status=status)
        if kind == "subscription":
            query.update({"module_id": "billing_portal", "rule_id": "subscriber_notice"})
        collection = get_mongo_client()["mozaiks"]["platform_notifications"]
        cursor = (
            collection.find(query, _NOTIFICATION_SAFE_PROJECTION)
            .sort("created_at", -1)
            .limit(bounded_limit)
        )
        notifications = await cursor.to_list(length=bounded_limit)
        unread_count = sum(1 for n in notifications if n.get("status") == "unread")
        return {
            "notifications": notifications,
            "count": len(notifications),
            "unread_count": unread_count,
        }
    except Exception as exc:
        logger.debug("NOTIFICATION_LIST_SKIPPED: %s", exc)
        return {"notifications": [], "count": 0, "unread_count": 0}


@router.post("/api/notifications/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    request: Request,
    principal: UserPrincipal = Depends(require_user_scope),
):
    """Mark a single notification as read. Only updates records visible to the principal."""
    validate_path_id(notification_id, "notification_id")
    app_id = _notification_app_id(request, principal)
    try:
        from mozaiksai.core.core_config import get_mongo_client

        scope = await _verified_notification_scope(request, principal, app_id)
        collection = get_mongo_client()["mozaiks"]["platform_notifications"]
        match_query = _notification_query_for_principal(
            principal, app_id, scope, notification_id=notification_id,
        )
        result = await collection.update_one(match_query, {"$set": {"status": "read"}})
        return {"success": result.modified_count > 0, "notification_id": notification_id}
    except Exception as exc:
        logger.debug("NOTIFICATION_MARK_READ_SKIPPED: %s", exc)
        return {"success": False, "notification_id": notification_id}


@router.post("/api/notifications/mark-all-read")
async def mark_all_notifications_read(
    request: Request,
    app_id: str | None = None,
    principal: UserPrincipal = Depends(require_user_scope),
):
    """Mark all visible unread notifications as read for the authenticated principal."""
    host_app_id = _notification_app_id(request, principal, app_id)
    try:
        from mozaiksai.core.core_config import get_mongo_client

        scope = await _verified_notification_scope(request, principal, host_app_id)
        collection = get_mongo_client()["mozaiks"]["platform_notifications"]
        query = _notification_query_for_principal(principal, host_app_id, scope, status="unread")
        result = await collection.update_many(query, {"$set": {"status": "read"}})
        return {"success": True, "marked_count": result.modified_count}
    except Exception as exc:
        logger.debug("NOTIFICATION_MARK_ALL_READ_SKIPPED: %s", exc)
        return {"success": False, "marked_count": 0}


@router.delete("/api/notifications")
async def clear_all_notifications(
    request: Request,
    app_id: str | None = None,
    principal: UserPrincipal = Depends(require_user_scope),
):
    """Hard-delete all notifications visible to the authenticated principal."""
    host_app_id = _notification_app_id(request, principal, app_id)
    try:
        from mozaiksai.core.core_config import get_mongo_client

        scope = await _verified_notification_scope(request, principal, host_app_id)
        collection = get_mongo_client()["mozaiks"]["platform_notifications"]
        query = _notification_query_for_principal(principal, host_app_id, scope)
        result = await collection.delete_many(query)
        return {"success": True, "cleared_count": result.deleted_count}
    except Exception as exc:
        logger.debug("NOTIFICATION_CLEAR_SKIPPED: %s", exc)
        return {"success": False, "cleared_count": 0}
