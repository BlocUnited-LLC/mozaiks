"""Tell the operator, not the customer, that the model provider refused the account.

A :class:`~mozaiksai.core.adapters.provider_refusal.ModelProviderRefused`
reaches a user as a provider-neutral message. The operator who has to act on
it — add credits, replace a key, grant access — needs the opposite: which
provider refused which model, and where to fix it. This module routes those
details to the operator only:

- the server log, always, at ERROR level;
- :class:`RuntimeProviderAlertLedger`, one open alert per app, provider, model
  and kind of refusal, which ``GET /api/admin/usage`` serves to the admin
  Overview page; the provider, model and console link are included only when
  ``MOZAIKS_PROVIDER_ALERT_DETAILS`` is on, so a deployment whose app admins
  are its customers keeps the provider to itself;
- an optional webhook, ``MOZAIKS_OPERATOR_ALERT_WEBHOOK_URL`` (a Slack or
  Discord incoming webhook, or any endpoint accepting JSON), at most once an
  hour per open alert.

A later successful call to the same provider and model closes the alert. An
alert this process cannot close (another process recorded it, or the server
restarted) stops showing 24 hours after its last refusal.

Every step is best-effort: reporting a refusal never replaces the refusal.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from mozaiksai.core.core_config import get_mongo_client
from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE, RuntimeCollections

if TYPE_CHECKING:
    from mozaiksai.core.adapters.provider_refusal import ModelProviderRefused

logger = logging.getLogger(__name__)

ALERTS_COLLECTION = RuntimeCollections.RUNTIME_PROVIDER_ALERTS

DETAILS_ENV = "MOZAIKS_PROVIDER_ALERT_DETAILS"
WEBHOOK_ENV = "MOZAIKS_OPERATOR_ALERT_WEBHOOK_URL"

NOTIFY_INTERVAL = timedelta(hours=1)
ACTIVE_WINDOW = timedelta(hours=24)
WEBHOOK_TIMEOUT_SECONDS = 5.0
# Bounds the ledger write on the failure path, so an unreachable database
# cannot hold the refusal back.
LEDGER_TIMEOUT_SECONDS = 5.0

_TRUE = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class ProviderConsole:
    label: str
    billing_url: str
    keys_url: str
    access_url: str


# Keyed by the ``api_type`` of the agent's model configuration.
PROVIDER_CONSOLES: dict[str, ProviderConsole] = {
    "google": ProviderConsole(
        label="Google AI Studio",
        billing_url="https://ai.studio/projects",
        keys_url="https://aistudio.google.com/apikey",
        access_url="https://ai.studio/projects",
    ),
    "openai": ProviderConsole(
        label="OpenAI",
        billing_url="https://platform.openai.com/settings/organization/billing/overview",
        keys_url="https://platform.openai.com/api-keys",
        access_url="https://platform.openai.com/settings/organization/limits",
    ),
    "anthropic": ProviderConsole(
        label="Anthropic",
        billing_url="https://console.anthropic.com/settings/billing",
        keys_url="https://console.anthropic.com/settings/keys",
        access_url="https://console.anthropic.com/settings/limits",
    ),
}


def _provider_key(provider: str | None) -> str:
    return str(provider or "").strip().lower() or "unknown"


def provider_label(provider: str | None) -> str:
    key = _provider_key(provider)
    console = PROVIDER_CONSOLES.get(key)
    return console.label if console else key


def console_url(provider: str | None, kind: str) -> str | None:
    console = PROVIDER_CONSOLES.get(_provider_key(provider))
    if console is None:
        return None
    if kind == "credentials":
        return console.keys_url
    if kind == "billing":
        return console.billing_url
    return console.access_url


def operator_action(provider: str | None, model: str | None, kind: str) -> str:
    """What the operator has to do, naming the provider and model."""
    label = provider_label(provider)
    model_name = model or "the configured model"
    if kind == "credentials":
        return f"Replace the {label} API key this deployment uses."
    if kind == "billing":
        return f"Add credits or restore billing on the {label} account."
    if kind == "permission":
        return f"Grant the {label} account access to {model_name}."
    return f"{model_name} is not available to the {label} account; choose another model."


def operator_notice(
    refusal: ModelProviderRefused, *, agent_name: str | None = None, workflow_name: str | None = None,
) -> str:
    """One line for the log and the webhook: who refused what, and the fix."""
    label = provider_label(refusal.provider)
    where = "/".join(part for part in (workflow_name, agent_name) if part)
    parts = [
        f"{label} refused {refusal.model or 'the configured model'} "
        f"(HTTP {refusal.status}, {refusal.kind})" + (f" for {where}" if where else "") + ".",
        operator_action(refusal.provider, refusal.model, refusal.kind),
    ]
    url = console_url(refusal.provider, refusal.kind)
    if url:
        parts.append(url)
    return " ".join(parts)


def provider_alert_details_enabled() -> bool:
    return os.getenv(DETAILS_ENV, "").strip().lower() in _TRUE


def _alert_id(app_id: str, provider: str, model: str, kind: str) -> str:
    return "|".join((app_id, provider, model, kind))


class RuntimeProviderAlertLedger:
    """Open provider refusal alerts, one per app, provider, model and kind."""

    def __init__(self, *, database: Any | None = None) -> None:
        self._database = database
        self._indexes_ready = False
        # (app_id, provider, model) with an alert this process recorded, so a
        # success writes to Mongo only when there is something to close.
        self._open: set[tuple[str, str, str]] = set()

    async def _coll(self) -> Any:
        db = self._database if self._database is not None else get_mongo_client()[SYSTEM_DATABASE]
        coll = db[ALERTS_COLLECTION]
        if not self._indexes_ready:
            try:
                await coll.create_index([("app_id", 1), ("last_seen", -1)], name="provider_alert_app_time")
            except Exception as exc:
                logger.debug("provider alert index ensure skipped: %s", exc)
            self._indexes_ready = True
        return coll

    async def record(
        self,
        refusal: ModelProviderRefused,
        *,
        app_id: str | None = None,
        agent_name: str | None = None,
        workflow_name: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Record one refused call; return whether the operator is due a notification.

        At most one caller an hour, across processes, is told it is due.
        """
        now = now or datetime.now(UTC)
        app = str(app_id or "")
        provider = _provider_key(refusal.provider)
        model = str(refusal.model or "")
        alert_id = _alert_id(app, provider, model, refusal.kind)
        coll = await self._coll()
        await coll.update_one(
            {"_id": alert_id},
            {
                "$set": {
                    "app_id": app,
                    "provider": provider,
                    "model": model,
                    "kind": refusal.kind,
                    "status": refusal.status,
                    "agent_name": agent_name or None,
                    "workflow_name": workflow_name or None,
                    "last_seen": now,
                },
                "$inc": {"count": 1},
                "$setOnInsert": {"first_seen": now, "notified_at": None},
            },
            upsert=True,
        )
        self._open.add((app, provider, model))
        claimed = await coll.update_one(
            {
                "_id": alert_id,
                "$or": [{"notified_at": None}, {"notified_at": {"$lt": now - NOTIFY_INTERVAL}}],
            },
            {"$set": {"notified_at": now}},
        )
        return bool(claimed.modified_count == 1)

    async def resolve(self, *, app_id: str | None, provider: str | None, model: str | None) -> None:
        """Close the alerts a successful call to this provider and model disproves."""
        key = (str(app_id or ""), _provider_key(provider), str(model or ""))
        if key not in self._open:
            return
        coll = await self._coll()
        await coll.delete_many({"app_id": key[0], "provider": key[1], "model": key[2]})
        self._open.discard(key)

    async def active(
        self, *, app_id: str | None = None, limit: int = 20, now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Alerts with a refusal in the last 24 hours, newest first."""
        now = now or datetime.now(UTC)
        query: dict[str, Any] = {"last_seen": {"$gte": now - ACTIVE_WINDOW}}
        if app_id:
            query["app_id"] = str(app_id)
        bounded = max(1, min(int(limit), 100))
        coll = await self._coll()
        docs = await coll.find(query).sort("last_seen", -1).limit(bounded).to_list(length=bounded)
        return [dict(doc) for doc in docs if isinstance(doc, dict)]


_global_ledger: RuntimeProviderAlertLedger | None = None


def get_runtime_provider_alert_ledger() -> RuntimeProviderAlertLedger:
    global _global_ledger
    if _global_ledger is None:
        _global_ledger = RuntimeProviderAlertLedger()
    return _global_ledger


async def _post_webhook(url: str, notice: str, refusal: ModelProviderRefused) -> None:
    text = f"Mozaiks: {notice}"
    payload = {
        # Slack reads ``text``; Discord reads ``content``; each ignores the other.
        "text": text,
        "content": text,
        "event": "model_provider_refused",
        "provider": _provider_key(refusal.provider),
        "model": refusal.model,
        "kind": refusal.kind,
        "status": refusal.status,
    }
    async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()


async def report_provider_refusal(
    refusal: ModelProviderRefused,
    *,
    app_id: str | None = None,
    agent_name: str | None = None,
    workflow_name: str | None = None,
    ledger: RuntimeProviderAlertLedger | None = None,
) -> None:
    """Log, record and (when due) send the operator the refusal's details."""
    notice = operator_notice(refusal, agent_name=agent_name, workflow_name=workflow_name)
    logger.error("MODEL_PROVIDER_REFUSED %s", notice)
    try:
        due = await asyncio.wait_for(
            (ledger or get_runtime_provider_alert_ledger()).record(
                refusal, app_id=app_id, agent_name=agent_name, workflow_name=workflow_name,
            ),
            timeout=LEDGER_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning("Provider refusal alert not recorded: %s", type(exc).__name__)
        return
    url = os.getenv(WEBHOOK_ENV, "").strip()
    if not (due and url):
        return
    try:
        await _post_webhook(url, notice, refusal)
    except Exception as exc:
        # The URL is a credential; name only the failure.
        logger.warning("Operator alert webhook failed: %s", type(exc).__name__)


async def resolve_provider_alerts(
    *,
    app_id: str | None,
    provider: str | None,
    model: str | None,
    ledger: RuntimeProviderAlertLedger | None = None,
) -> None:
    try:
        await asyncio.wait_for(
            (ledger or get_runtime_provider_alert_ledger()).resolve(
                app_id=app_id, provider=provider, model=model,
            ),
            timeout=LEDGER_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.debug("Provider refusal alert not closed: %s", type(exc).__name__)


def _iso(value: Any) -> str | None:
    if not isinstance(value, datetime):
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def admin_provider_alerts(alerts: list[dict[str, Any]], *, details: bool | None = None) -> list[dict[str, Any]]:
    """Project alerts for the admin API; provider details only when enabled."""
    show = provider_alert_details_enabled() if details is None else details
    projected: list[dict[str, Any]] = []
    for alert in alerts:
        item: dict[str, Any] = {
            "kind": alert.get("kind"),
            "count": int(alert.get("count") or 0),
            "first_seen": _iso(alert.get("first_seen")),
            "last_seen": _iso(alert.get("last_seen")),
            "app_id": alert.get("app_id") or None,
            "workflow_name": alert.get("workflow_name"),
            "agent_name": alert.get("agent_name"),
        }
        if show:
            provider, model, kind = alert.get("provider"), alert.get("model") or None, str(alert.get("kind") or "")
            item.update({
                "provider": provider,
                "provider_label": provider_label(provider),
                "model": model,
                "status": alert.get("status"),
                "action": operator_action(provider, model, kind),
                "console_url": console_url(provider, kind),
            })
        projected.append(item)
    return projected


__all__ = [
    "DETAILS_ENV",
    "PROVIDER_CONSOLES",
    "WEBHOOK_ENV",
    "RuntimeProviderAlertLedger",
    "admin_provider_alerts",
    "console_url",
    "get_runtime_provider_alert_ledger",
    "operator_action",
    "operator_notice",
    "provider_alert_details_enabled",
    "report_provider_refusal",
    "resolve_provider_alerts",
]
