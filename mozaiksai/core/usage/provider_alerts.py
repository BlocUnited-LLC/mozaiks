"""Tell the operator, not the customer, that the model provider refused the account.

A :class:`~mozaiksai.core.adapters.provider_refusal.ModelProviderRefused`
reaches a user as a provider-neutral message. The operator who has to act on
it — add credits, replace a key, grant access — needs the opposite: which
provider refused which model, and where to fix it. This module routes those
details to the operator only:

- the server log, always, at ERROR level;
- :class:`RuntimeProviderAlertLedger`, one alert per app, provider, model and
  kind of refusal, which ``GET /api/admin/usage`` serves to the admin Overview
  page; the provider, model and console link are included only when
  ``MOZAIKS_PROVIDER_ALERT_DETAILS`` is on, so a deployment whose app admins
  are its customers keeps the provider to itself;
- an optional webhook, ``MOZAIKS_OPERATOR_ALERT_WEBHOOK_URL`` (a Slack or
  Discord incoming webhook, or any endpoint accepting JSON), at most once an
  hour per alert, however often it closes and reopens.

A later successful call to the same provider and model closes the alert. An
alert this process cannot close (another process recorded it, or the server
restarted) stops showing 24 hours after its last refusal.

The log line is written before the refusal is raised. Recording the alert,
posting the webhook and closing an alert run as background tasks with total
deadlines, so neither a refused nor a successful model call waits on the
database or the webhook, and reporting a refusal never replaces the refusal.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Coroutine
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
# Total deadlines, not inactivity timeouts: a slow database or webhook ends
# its background task, and never reaches a model call.
LEDGER_DEADLINE_SECONDS = 5.0
WEBHOOK_DEADLINE_SECONDS = 10.0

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


_AlertScope = tuple[str, str, str]  # (app_id, provider, model)


def _scope(app_id: str | None, provider: str | None, model: str | None) -> _AlertScope:
    return (str(app_id or ""), _provider_key(provider), str(model or ""))


class RuntimeProviderAlertLedger:
    """Provider refusal alerts, one document per app, provider, model and kind.

    A closed alert keeps its document (``resolved_at`` set), so the hourly
    notification limit survives a close and reopen.
    """

    def __init__(self, *, database: Any | None = None) -> None:
        self._database = database
        self._indexes_ready = False
        # Scopes with an alert this process recorded and has not closed, so a
        # success touches the database only when there is something to close.
        self._open: set[_AlertScope] = set()
        # Bumped on every record; a close that raced a record leaves the scope open.
        self._generation: dict[_AlertScope, int] = {}
        self._closing: set[_AlertScope] = set()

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
        scope = _scope(app_id, refusal.provider, refusal.model)
        alert_id = "|".join((*scope, refusal.kind))
        coll = await self._coll()
        # A closed alert that refuses again starts a new count.
        await coll.update_one(
            {"_id": alert_id, "resolved_at": {"$ne": None}},
            {"$set": {"first_seen": now, "count": 0, "resolved_at": None}},
        )
        await coll.update_one(
            {"_id": alert_id},
            {
                "$set": {
                    "app_id": scope[0],
                    "provider": scope[1],
                    "model": scope[2],
                    "kind": refusal.kind,
                    "status": refusal.status,
                    "agent_name": agent_name or None,
                    "workflow_name": workflow_name or None,
                    "last_seen": now,
                    "resolved_at": None,
                },
                "$inc": {"count": 1},
                "$setOnInsert": {"first_seen": now, "notified_at": None},
            },
            upsert=True,
        )
        self._open.add(scope)
        self._generation[scope] = self._generation.get(scope, 0) + 1
        claimed = await coll.update_one(
            {
                "_id": alert_id,
                "$or": [{"notified_at": None}, {"notified_at": {"$lt": now - NOTIFY_INTERVAL}}],
            },
            {"$set": {"notified_at": now}},
        )
        return bool(claimed.modified_count == 1)

    def begin_close(self, *, app_id: str | None, provider: str | None, model: str | None) -> bool:
        """Whether a success should close alerts for this scope; claims the close if so."""
        scope = _scope(app_id, provider, model)
        if scope not in self._open or scope in self._closing:
            return False
        self._closing.add(scope)
        return True

    async def close(
        self, *, app_id: str | None, provider: str | None, model: str | None, now: datetime | None = None,
    ) -> None:
        """Close the alerts a successful call to this provider and model disproves."""
        scope = _scope(app_id, provider, model)
        generation = self._generation.get(scope, 0)
        try:
            coll = await self._coll()
            await coll.update_many(
                {"app_id": scope[0], "provider": scope[1], "model": scope[2], "resolved_at": None},
                {"$set": {"resolved_at": now or datetime.now(UTC)}},
            )
            if self._generation.get(scope, 0) == generation:
                self._open.discard(scope)
        finally:
            self._closing.discard(scope)

    async def active(
        self, *, app_id: str | None = None, limit: int = 20, now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Open alerts with a refusal in the last 24 hours, newest first."""
        now = now or datetime.now(UTC)
        query: dict[str, Any] = {"resolved_at": None, "last_seen": {"$gte": now - ACTIVE_WINDOW}}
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


# Strong references: the event loop keeps only weak ones to its tasks.
_tasks: set[asyncio.Task[None]] = set()


def _spawn(work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    task = asyncio.get_running_loop().create_task(work)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def drain_provider_alerts() -> None:
    """Wait for this event loop's pending alert work (tests, graceful shutdown)."""
    loop = asyncio.get_running_loop()
    pending = [task for task in _tasks if task.get_loop() is loop and not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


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
    async with httpx.AsyncClient(timeout=WEBHOOK_DEADLINE_SECONDS) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()


async def _record_and_notify(
    ledger: RuntimeProviderAlertLedger,
    refusal: ModelProviderRefused,
    notice: str,
    *,
    app_id: str | None,
    agent_name: str | None,
    workflow_name: str | None,
) -> None:
    try:
        due = await asyncio.wait_for(
            ledger.record(refusal, app_id=app_id, agent_name=agent_name, workflow_name=workflow_name),
            timeout=LEDGER_DEADLINE_SECONDS,
        )
    except Exception as exc:
        logger.warning("Provider refusal alert not recorded: %s", type(exc).__name__)
        return
    url = os.getenv(WEBHOOK_ENV, "").strip()
    if not (due and url):
        return
    try:
        await asyncio.wait_for(_post_webhook(url, notice, refusal), timeout=WEBHOOK_DEADLINE_SECONDS)
    except Exception as exc:
        # The URL is a credential; name only the failure.
        logger.warning("Operator alert webhook failed: %s", type(exc).__name__)


def report_provider_refusal(
    refusal: ModelProviderRefused,
    *,
    app_id: str | None = None,
    agent_name: str | None = None,
    workflow_name: str | None = None,
    ledger: RuntimeProviderAlertLedger | None = None,
) -> asyncio.Task[None]:
    """Log the refusal's details now; record and notify in the background."""
    notice = operator_notice(refusal, agent_name=agent_name, workflow_name=workflow_name)
    logger.error("MODEL_PROVIDER_REFUSED %s", notice)
    return _spawn(_record_and_notify(
        ledger or get_runtime_provider_alert_ledger(), refusal, notice,
        app_id=app_id, agent_name=agent_name, workflow_name=workflow_name,
    ))


async def _close(
    ledger: RuntimeProviderAlertLedger, *, app_id: str | None, provider: str | None, model: str | None,
) -> None:
    try:
        await asyncio.wait_for(
            ledger.close(app_id=app_id, provider=provider, model=model), timeout=LEDGER_DEADLINE_SECONDS,
        )
    except Exception as exc:
        logger.debug("Provider refusal alert not closed: %s", type(exc).__name__)


def close_provider_alerts(
    *,
    app_id: str | None,
    provider: str | None,
    model: str | None,
    ledger: RuntimeProviderAlertLedger | None = None,
) -> asyncio.Task[None] | None:
    """After a successful call: close this scope's alerts in the background, if any are open."""
    try:
        ledger = ledger or get_runtime_provider_alert_ledger()
        if not ledger.begin_close(app_id=app_id, provider=provider, model=model):
            return None
        return _spawn(_close(ledger, app_id=app_id, provider=provider, model=model))
    except Exception as exc:
        logger.debug("Provider refusal alert close not scheduled: %s", type(exc).__name__)
        return None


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
    "close_provider_alerts",
    "console_url",
    "drain_provider_alerts",
    "get_runtime_provider_alert_ledger",
    "operator_action",
    "operator_notice",
    "provider_alert_details_enabled",
    "report_provider_refusal",
]
