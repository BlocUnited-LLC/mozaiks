# ==============================================================================
# FILE: mozaiksai/core/admin/router.py
# DESCRIPTION: Admin data requires admin; config projects entitled app panels.
#              Surfaces data already captured by the runtime — no new storage.
# ==============================================================================
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from logs.logging_config import get_core_logger
from mozaiksai.core.admin.contract import DEFAULT_RUNTIME_PANELS
from mozaiksai.core.admin.email_promotion import is_admin_by_email, is_app_admin
from mozaiksai.core.admin.paths import resolve_admin_app_root as resolve_admin_app_root_path
from mozaiksai.core.admin.registry import load_admin_registry
from mozaiksai.core.auth.dependencies import UserPrincipal, require_user
from mozaiksai.core.data.models import WorkflowStatus
from mozaiksai.core.runtime.app.auth_contract import AppAuthContract
from mozaiksai.core.runtime.app.module_permissions import resolve_module_permissions

logger = get_core_logger("admin.router")

router = APIRouter(prefix="/api/admin", tags=["admin"])


_bearer = HTTPBearer(auto_error=False)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _get_chat_sessions_collection():
    from mozaiksai.core.core_config import get_mongo_client

    client = get_mongo_client()
    return client["mozaiksai"]["ChatSessions"]


def _get_app_registry_collection():
    from mozaiksai.core.core_config import get_mongo_client
    from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE

    client = get_mongo_client()
    return client[SYSTEM_DATABASE]["AppRegistryRecords"]


def _serialize_datetime(value: Any) -> str | None:
    """ISO 8601 with a UTC offset.

    The Mongo client returns naive datetimes, and they are UTC. Sent without an
    offset, a browser reads them as local time and shows every timestamp shifted
    by the viewer's UTC offset.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            return None
    return None


async def _load_app_registry_maps() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    coll = _get_app_registry_collection()
    by_app_id: dict[str, dict[str, Any]] = {}
    by_chat_id: dict[str, dict[str, Any]] = {}
    cursor = coll.find(
        {},
        {
            "_id": 1,
            "app_id": 1,
            "name": 1,
            "name_status": 1,
            "name_source": 1,
            "lifecycle_state": 1,
            "active_chat_id": 1,
        },
    )
    async for doc in cursor:
        app_id = str(doc.get("app_id") or "").strip()
        active_chat_id = str(doc.get("active_chat_id") or "").strip()
        record = {
            "build_registry_id": str(doc.get("_id") or ""),
            "app_id": app_id,
            "app_name": doc.get("name"),
            "name_status": doc.get("name_status") or ("named" if doc.get("name") else "provisional"),
            "name_source": doc.get("name_source") or ("manual" if doc.get("name") else "provisional"),
            "lifecycle_state": doc.get("lifecycle_state"),
        }
        if app_id:
            by_app_id[app_id] = record
        if active_chat_id:
            by_chat_id[active_chat_id] = record
    return by_app_id, by_chat_id


def _usage_app_display_name(record: dict[str, Any] | None, app_id: str | None) -> str | None:
    if record and record.get("name_status") == "named" and record.get("app_name"):
        return str(record["app_name"])
    if app_id:
        suffix = str(app_id).split("-")[-1][:6].upper()
        return f"Draft {suffix}" if suffix else "Draft App"
    return None


async def _enrich_usage_with_app_registry(usage: dict[str, Any]) -> dict[str, Any]:
    by_app_id, by_chat_id = await _load_app_registry_maps()

    def enrich_row(row: dict[str, Any]) -> dict[str, Any]:
        app_id = str(row.get("app_id") or "").strip()
        chat_id = str(row.get("chat_id") or "").strip()
        record = by_app_id.get(app_id) if app_id else None
        if record is None and chat_id:
            record = by_chat_id.get(chat_id)
            if record and record.get("app_id"):
                app_id = str(record["app_id"])
                row["app_id"] = app_id
        if record:
            row["build_registry_id"] = record.get("build_registry_id")
            row["app_name"] = _usage_app_display_name(record, app_id)
            row["name_status"] = record.get("name_status")
            row["name_source"] = record.get("name_source")
            row["lifecycle_state"] = record.get("lifecycle_state")
        elif app_id:
            row["app_name"] = app_id
        return row

    for key in ("by_run", "events"):
        rows = usage.get(key)
        if isinstance(rows, list):
            usage[key] = [enrich_row(dict(row)) for row in rows if isinstance(row, dict)]
    return usage


def _count_assistant_turns(messages: Any) -> int:
    if not isinstance(messages, list):
        return 0
    return sum(1 for message in messages if isinstance(message, dict) and message.get("role") == "assistant")


def _session_ended_at(doc: dict[str, Any]) -> Any:
    """When a session stopped. A failed session records ``failed_at``, not ``completed_at``."""
    return doc.get("completed_at") or doc.get("failed_at")


def _compute_session_runtime_sec(doc: dict[str, Any], *, now: datetime) -> float:
    stored_duration = float(doc.get("duration_sec") or 0.0)
    created_at = doc.get("created_at")
    completed_at = _session_ended_at(doc)

    if hasattr(created_at, "tzinfo") and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    if hasattr(completed_at, "tzinfo") and completed_at.tzinfo is None:
        completed_at = completed_at.replace(tzinfo=UTC)

    try:
        if created_at and completed_at:
            return max(stored_duration, float((completed_at - created_at).total_seconds()))
        if created_at and doc.get("status") == int(WorkflowStatus.IN_PROGRESS):
            return max(stored_duration, float((now - created_at).total_seconds()))
    except Exception as exc:
        logger.warning(
            "SESSION_RUNTIME_COMPUTE_FAILED chat=%s — using stored_duration: %s",
            doc.get("_id") or doc.get("chat_id"),
            exc,
        )
        return stored_duration
    return stored_duration


async def _build_persisted_admin_stats(*, app_id: str | None = None) -> dict[str, Any]:
    coll = _get_chat_sessions_collection()
    pipeline: list[dict[str, Any]] = []
    if app_id:
        pipeline.append({"$match": {"app_id": app_id}})
    pipeline += [
        {
            "$project": {
                "status": 1,
            }
        },
        {
            "$group": {
                "_id": None,
                "tracked_chats": {"$sum": 1},
                "active_chats": {
                    "$sum": {
                        "$cond": [{"$eq": ["$status", int(WorkflowStatus.IN_PROGRESS)]}, 1, 0]
                    }
                },
                "completed_chats": {
                    "$sum": {
                        "$cond": [{"$eq": ["$status", int(WorkflowStatus.COMPLETED)]}, 1, 0]
                    }
                },
                "failed_chats": {
                    "$sum": {
                        "$cond": [{"$eq": ["$status", int(WorkflowStatus.FAILED)]}, 1, 0]
                    }
                },
            }
        },
    ]
    rows = [doc async for doc in coll.aggregate(pipeline)]
    aggregate = rows[0] if rows else {}
    return {
        "active_chats": int(aggregate.get("active_chats") or 0),
        "tracked_chats": int(aggregate.get("tracked_chats") or 0),
        "completed_chats": int(aggregate.get("completed_chats") or 0),
        "failed_chats": int(aggregate.get("failed_chats") or 0),
        "telemetry_source": "ag2_opentelemetry",
    }


async def _build_persisted_admin_runs(
    *,
    app_id: str | None,
    active_only: bool,
    limit: int,
) -> dict[str, Any]:
    coll = _get_chat_sessions_collection()
    query: dict[str, Any] = {}
    if app_id:
        query["app_id"] = app_id
    if active_only:
        query["status"] = int(WorkflowStatus.IN_PROGRESS)

    cursor = coll.find(
        query,
        {
            "_id": 1,
            "app_id": 1,
            "workflow_name": 1,
            "user_id": 1,
            "status": 1,
            "created_at": 1,
            "completed_at": 1,
            "failed_at": 1,
            "duration_sec": 1,
            "messages": 1,
        },
    ).sort("created_at", -1).limit(limit)

    now = _utc_now()
    runs = []
    async for doc in cursor:
        runs.append(
            {
                "chat_id": str(doc.get("_id")),
                "app_id": doc.get("app_id"),
                "workflow_name": doc.get("workflow_name"),
                "user_id": doc.get("user_id"),
                "started_at": _serialize_datetime(doc.get("created_at")),
                "ended_at": _serialize_datetime(_session_ended_at(doc)),
                "agent_turns": _count_assistant_turns(doc.get("messages")),
                "runtime_sec": _compute_session_runtime_sec(doc, now=now),
                "status": int(doc.get("status")) if doc.get("status") is not None else None,
                "telemetry_source": "ag2_opentelemetry",
            }
        )

    return {"runs": runs, "total": len(runs)}


async def _require_admin(
    request: Request,
    authorization: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> UserPrincipal:
    """
    Admin gate with two checks:

    1. The principal carries the "admin" role: granted by the auth provider,
       or, with authentication off, by AUTH_ANON_ROLES to a request that has
       development access (a fresh scaffold grants it)
    2. The principal's email is in the app.json admins allowlist, and the
       identity provider verified that email (``email_verified``)

    Either is sufficient. An unverified email never is: on a provider with
    self-registration, anyone can sign up with an admin's address before the
    admin does. Development access needs no verification, because it may
    already assume any role. Authentication being off is never sufficient on
    its own: anonymous visitors carry no roles and no email.
    """
    principal = await require_user(request, authorization)

    # Already has admin role (auth provider or AUTH_ANON_ROLES assigned it)
    if is_app_admin(principal):
        if not principal.has_role("admin"):
            principal.roles = list(principal.roles) + ["admin"]
        return principal

    # Email allowlist promotion, for a verified email only
    if is_admin_by_email(principal.email):
        # The refusal says only "Admin access required", like any other, so a
        # self-registered account cannot learn which addresses are admins.
        logger.warning(
            "ADMIN_EMAIL_UNVERIFIED: user_id=%r provider=%r has an email on the app.json "
            "admins allowlist that its identity provider has not verified "
            "(email_verified is not true); admin not granted",
            principal.user_id,
            principal.provider,
        )

    if principal.has_local_development_access:
        # Development access without the admin role: authentication off, and a
        # workspace whose AUTH_ANON_ROLES does not grant it (scaffolds created
        # before AUTH_ANON_ROLES=admin,user was written, for example).
        raise HTTPException(
            status_code=403,
            detail=(
                "Admin access required. With authentication off, give the anonymous user "
                "the admin role: set AUTH_ANON_ROLES=admin,user."
            ),
        )
    raise HTTPException(status_code=403, detail="Admin access required")


def _admin_app_scope(user: UserPrincipal, requested_app_id: str | None) -> str | None:
    """The app an admin read covers.

    A principal bound to one app (its token carries an app claim) reads that
    app only: naming another app is refused, and naming none means its own
    app, never every app. An admin bound to no app, the deployment's
    operator, may filter by any app or read them all.
    """
    requested = str(requested_app_id or "").strip() or None
    bound = str(getattr(user, "app_id", None) or "").strip() or None
    if bound and requested and requested != bound:
        logger.warning("ADMIN_APP_SCOPE_MISMATCH: bound=%s requested=%s", bound, requested)
        raise HTTPException(status_code=403, detail="app_id does not match the admin's app")
    return bound or requested


# ---------------------------------------------------------------------------
# Stats — aggregate across persisted chat sessions
# ---------------------------------------------------------------------------

@router.get("/stats")
async def get_admin_stats(
    app_id: str | None = Query(None, description="Filter stats to a specific app"),
    user: UserPrincipal = Depends(_require_admin),
):
    """Aggregate lifecycle stats. Token metering is served by /api/admin/usage."""
    app_id = _admin_app_scope(user, app_id)
    try:
        return await _build_persisted_admin_stats(app_id=app_id)
    except Exception as e:
        logger.warning("[admin] stats query failed: %s", e)
        raise HTTPException(status_code=500, detail="Failed to load persisted admin stats") from e


# ---------------------------------------------------------------------------
# Runs — recent persisted workflow sessions
# ---------------------------------------------------------------------------

@router.get("/runs")
async def get_admin_runs(
    app_id: str | None = Query(None, description="Filter by app_id"),
    active_only: bool = Query(False, description="Only return runs still in progress"),
    limit: int = Query(100, ge=1, le=500, description="Max runs to return"),
    user: UserPrincipal = Depends(_require_admin),
):
    """List current and recent workflow runs, preferring persisted chat sessions."""
    app_id = _admin_app_scope(user, app_id)
    try:
        return await _build_persisted_admin_runs(app_id=app_id, active_only=active_only, limit=limit)
    except Exception as e:
        logger.warning("[admin] runs query failed: %s", e)
        raise HTTPException(status_code=500, detail="Failed to load persisted admin runs") from e


# ---------------------------------------------------------------------------
# Usage — token metering from runtime usage events
# ---------------------------------------------------------------------------

@router.get("/usage")
async def get_admin_usage(
    app_id: str | None = Query(None, description="Filter usage to a specific app"),
    user_id: str | None = Query(None, description="Filter usage to a specific end user"),
    limit: int = Query(500, ge=1, le=1000, description="Max usage events to aggregate"),
    user: UserPrincipal = Depends(_require_admin),
):
    """Return token usage and wallet aggregate totals from the runtime ledgers.

    Usage events come from the runtime usage ledger (LLM call metering).
    wallet_totals are summed across all user/tenant scopes for the app
    from the token wallet ledger — provider-neutral. Returns an empty list
    when the wallet ledger is unavailable or no wallets are configured.
    """
    app_id = _admin_app_scope(user, app_id)
    try:
        from mozaiksai.core.usage import (
            get_runtime_token_budget_alert_ledger,
            get_runtime_usage_ledger,
        )

        ledger = get_runtime_usage_ledger()
        alert_ledger = get_runtime_token_budget_alert_ledger()
        usage = await ledger.query_usage(app_id=app_id, user_id=user_id, limit=limit)
        usage = await _enrich_usage_with_app_registry(usage)

        wallet_totals: list[dict[str, Any]] = []
        try:
            from mozaiksai.core.tokens.wallet import get_token_wallet_ledger

            token_ledger = get_token_wallet_ledger()
            balances_coll, _ = await token_ledger._collections()
            pipeline: list[dict[str, Any]] = [
                *(
                    [{"$match": {"app_id": app_id}}]
                    if app_id
                    else []
                ),
                {
                    "$group": {
                        "_id": "$wallet_id",
                        "total_balance": {"$sum": "$balance"},
                        "total_credited": {"$sum": "$total_credited"},
                        # Balance documents store spend as total_spent; the
                        # response keeps the total_debited key for consumers.
                        "total_debited": {"$sum": "$total_spent"},
                        "scope_count": {"$sum": 1},
                    }
                },
            ]
            wallet_docs = await balances_coll.aggregate(pipeline).to_list(length=100)
            wallet_totals = [
                {
                    "wallet_id": doc["_id"],
                    "label": doc["_id"],
                    "total_balance_remaining": doc.get("total_balance", 0),
                    "total_credited": doc.get("total_credited", 0),
                    "total_debited": doc.get("total_debited", 0),
                    "active_scopes": doc.get("scope_count", 0),
                }
                for doc in wallet_docs
            ]
        except Exception as wallet_exc:
            logger.debug("[admin] wallet totals unavailable: %s", wallet_exc)

        # The deployment's model provider refusing its account: shown to admins
        # so they hear of it before their users do. Provider details only when
        # MOZAIKS_PROVIDER_ALERT_DETAILS is on.
        provider_alerts: list[dict[str, Any]] = []
        try:
            from mozaiksai.core.usage.provider_alerts import (
                admin_provider_alerts,
                get_runtime_provider_alert_ledger,
            )

            provider_alerts = admin_provider_alerts(
                await get_runtime_provider_alert_ledger().active(app_id=app_id),
            )
        except Exception as provider_alert_exc:
            logger.debug("[admin] provider alerts unavailable: %s", provider_alert_exc)

        return {
            **usage,
            "token_budget_alerts": await alert_ledger.query_alerts(
                app_id=app_id,
                user_id=user_id,
                limit=min(limit, 100),
            ),
            "provider_alerts": provider_alerts,
            "wallet_totals": wallet_totals,
        }
    except Exception as e:
        logger.warning("[admin] usage query failed: %s", e)
        raise HTTPException(status_code=500, detail="Failed to load runtime usage") from e


# ---------------------------------------------------------------------------
# Runtime metrics — live AG2 agent/LLM/tool signals from MetricsMiddleware
# ---------------------------------------------------------------------------

@router.get("/metrics/runtime")
async def get_runtime_agent_metrics(
    user: UserPrincipal = Depends(_require_admin),
):
    """Return a structured summary of live AG2 agent/LLM/tool metrics.

    Reads from the in-process Prometheus CollectorRegistry populated by
    AG2 MetricsMiddleware. Returns ``{"available": false}`` when
    AG2_METRICS_ENABLED is not set or ag2[metrics] is not installed.

    Metrics reset on server restart — use /api/admin/usage for durable token history.
    """
    try:
        from mozaiksai.core.observability import get_metrics_registry

        registry = get_metrics_registry()
        if registry is None:
            return {"available": False, "reason": "AG2_METRICS_ENABLED is not enabled"}

        agent_turns: dict[str, Any] = {"total": 0, "by_outcome": {}}
        llm_calls: dict[str, Any] = {"total": 0, "duration_sum": 0.0, "duration_count": 0, "by_model": {}}
        llm_tokens: dict[str, int] = {"input": 0, "output": 0, "total": 0}
        tool_calls: dict[str, Any] = {"total": 0, "by_outcome": {}}

        for metric_family in registry.collect():
            name: str = metric_family.name
            for sample in metric_family.samples:
                val = float(sample.value or 0)
                labels: dict = sample.labels or {}

                if name == "ag2_agent_turns_total":
                    agent_turns["total"] += val
                    outcome = labels.get("outcome", "unknown")
                    agent_turns["by_outcome"][outcome] = agent_turns["by_outcome"].get(outcome, 0) + val

                elif name == "ag2_llm_calls_total":
                    llm_calls["total"] += val
                    model = labels.get("model", "unknown")
                    llm_calls["by_model"][model] = llm_calls["by_model"].get(model, 0) + val

                elif name == "ag2_llm_call_duration_seconds_sum":
                    llm_calls["duration_sum"] += val
                elif name == "ag2_llm_call_duration_seconds_count":
                    llm_calls["duration_count"] += val

                elif name == "ag2_llm_tokens_total":
                    token_type = labels.get("token_type", "total")
                    if token_type == "input":
                        llm_tokens["input"] += int(val)
                    elif token_type == "output":
                        llm_tokens["output"] += int(val)
                    llm_tokens["total"] = llm_tokens["input"] + llm_tokens["output"]

                elif name == "ag2_tool_calls_total":
                    tool_calls["total"] += val
                    outcome = labels.get("outcome", "unknown")
                    tool_calls["by_outcome"][outcome] = tool_calls["by_outcome"].get(outcome, 0) + val

        avg_llm_duration = (
            round(llm_calls["duration_sum"] / llm_calls["duration_count"], 3)
            if llm_calls["duration_count"] > 0
            else None
        )

        return {
            "available": True,
            "agent_turns": {
                "total": int(agent_turns["total"]),
                "by_outcome": {k: int(v) for k, v in agent_turns["by_outcome"].items()},
            },
            "llm_calls": {
                "total": int(llm_calls["total"]),
                "avg_duration_seconds": avg_llm_duration,
                "by_model": {k: int(v) for k, v in llm_calls["by_model"].items()},
            },
            "llm_tokens": llm_tokens,
            "tool_calls": {
                "total": int(tool_calls["total"]),
                "by_outcome": {k: int(v) for k, v in tool_calls["by_outcome"].items()},
            },
        }
    except Exception as exc:
        logger.warning("[admin] runtime metrics unavailable: %s", exc)
        return {"available": False, "reason": str(exc)}


# ---------------------------------------------------------------------------
# Sessions — persisted chat sessions from MongoDB
# ---------------------------------------------------------------------------

@router.get("/sessions")
async def get_admin_sessions(
    app_id: str | None = Query(None, description="Filter by app_id"),
    workflow: str | None = Query(None, description="Filter by workflow name"),
    limit: int = Query(50, ge=1, le=200),
    user: UserPrincipal = Depends(_require_admin),
):
    """List persisted chat sessions from MongoDB (most recent first)."""
    app_id = _admin_app_scope(user, app_id)
    try:
        from mozaiksai.core.core_config import get_mongo_client
        client = get_mongo_client()
        coll = client["mozaiksai"]["ChatSessions"]

        query: dict = {}
        if app_id:
            query["app_id"] = app_id
        if workflow:
            query["workflow_name"] = workflow

        cursor = coll.find(
            query,
            {
                "_id": 1,
                "app_id": 1,
                "workflow_name": 1,
                "user_id": 1,
                "status": 1,
                "created_at": 1,
                "completed_at": 1,
                "failed_at": 1,
                "duration_sec": 1,
            },
        ).sort("created_at", -1).limit(limit)

        sessions = []
        async for doc in cursor:
            doc["id"] = str(doc.pop("_id"))
            ended_at = _session_ended_at(doc)
            for field in ("created_at", "completed_at", "failed_at"):
                if field in doc:
                    doc[field] = _serialize_datetime(doc[field])
            doc["ended_at"] = _serialize_datetime(ended_at)
            sessions.append(doc)

        return {"sessions": sessions, "total": len(sessions)}
    except Exception as e:
        logger.warning("[admin] sessions query failed: %s", e)
        return {"sessions": [], "total": 0, "error": "Sessions query failed"}


# ---------------------------------------------------------------------------
# Config — read the framework-owned admin shell config
# ---------------------------------------------------------------------------

def is_app_admin_path(value: Any) -> bool:
    """An app-local static portal path, never a Studio or external destination."""
    if not isinstance(value, str) or not value.startswith("/admin"):
        return False
    segments = value.rstrip("/").split("/")
    return segments[1] == "admin" and all(
        segment and segment not in {".", ".."}
        and all(character.isascii() and (character.isalnum() or character in "_~.-") for character in segment)
        for segment in segments[1:]
    )


def build_admin_config(user: UserPrincipal, *, app: Any) -> dict[str, Any]:
    """Project metadata for existing app grants; this never grants an admin role."""
    if not (user.is_authenticated or user.has_local_development_access):
        raise HTTPException(status_code=401, detail="Authentication required")
    state = getattr(app, "state", None)
    loaded_app_id = getattr(state, "loaded_app_id", None)
    if user.app_id and (not loaded_app_id or user.app_id != loaded_app_id):
        raise HTTPException(status_code=403, detail="App ID does not match the loaded app")
    full_admin = is_app_admin(user)
    if not full_admin and not loaded_app_id:
        raise HTTPException(status_code=403, detail="App admin access required")
    app_root = _resolve_admin_app_root()
    registry = load_admin_registry(app_root)
    pages = [page.model_dump() for page in registry.enabled_pages()]
    panels = _load_module_admin_panels(app_root)
    if not full_admin:
        granted = set(resolve_module_permissions(user, app=app))
        # Role names in panel contracts refer only to roles declared by this app.
        contract = getattr(state, "auth_contract", None)
        declared_roles = {role.id for role in contract.authorization.roles} if isinstance(contract, AppAuthContract) else set()
        granted.update(declared_roles.intersection(user.roles))
        panels = [panel for panel in panels if
            (panel["permissions"] or panel["permissions_any"])
            and set(panel["permissions"]).issubset(granted)
            and (not panel["permissions_any"] or granted.intersection(panel["permissions_any"]))]
        panel_pages = {panel["page"] for panel in panels}
        pages = [page for page in pages if page["scope"] == "app"
                 and is_app_admin_path(page["path"]) and page["id"] in panel_pages
                 and (page["surfaces"] is None or "platform" in page["surfaces"])]
        page_ids = {page["id"] for page in pages}
        panels = [panel for panel in panels if panel["page"] in page_ids]
        if not panels:
            raise HTTPException(status_code=403, detail="App admin access required")
    entry = next((page["path"] for page in pages
                  if page["show_in_navigation"] and is_app_admin_path(page["path"])), None)
    return {
        "pages": pages,
        "runtime_panels": list(DEFAULT_RUNTIME_PANELS) if full_admin else [],
        "module_panels": panels,
        "is_admin": full_admin,
        "entry_path": entry,
    }


@router.get("/config")
async def get_admin_config(
    request: Request,
    user: UserPrincipal = Depends(require_user),
):
    """Return only the portal metadata admitted by the caller's existing app grants."""
    return build_admin_config(user, app=request.app)


# ---------------------------------------------------------------------------
# Health — quick liveness check (no data, just confirms admin API is up)
# ---------------------------------------------------------------------------

@router.get("/health")
async def get_admin_health(
    user: UserPrincipal = Depends(_require_admin),
):
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resolve_admin_app_root() -> Path:
    """Find the active app root without importing the platform host."""
    return resolve_admin_app_root_path()


def _load_module_admin_panels(app_root: Path) -> list[dict]:
    """Discover module panels from modules/{module}/contracts/admin.yaml."""
    from mozaiksai.core.runtime.app.module_loader import ModuleAdminManifest

    modules_dir = app_root / "modules"
    if not modules_dir.is_dir():
        return []

    panels: list[dict] = []
    for module_dir in sorted(modules_dir.iterdir(), key=lambda d: d.name.lower()):
        if not module_dir.is_dir():
            continue
        admin_path = module_dir / "contracts" / "admin.yaml"
        if not admin_path.exists():
            continue
        try:
            raw = yaml.safe_load(admin_path.read_text(encoding="utf-8")) or {}
            manifest = ModuleAdminManifest.model_validate(raw)
        except Exception as exc:
            logger.warning("[admin] failed to read %s: %s", admin_path, exc)
            continue
        for manifest_panel in manifest.panels:
            panel = manifest_panel.model_dump(mode="python")
            panel_id = panel.get("id")
            if not isinstance(panel_id, str) or not panel_id.strip():
                continue
            panel["module_id"] = module_dir.name
            panel["source"] = "module"
            panels.append(panel)
    return panels
