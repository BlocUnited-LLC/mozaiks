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

A later successful call to the same provider and model closes the alert, in
whichever process it runs. A process closes the alerts it recorded at its next
success. It looks for alerts recorded elsewhere (by another worker or replica,
or by itself before a restart) at its first success for that app, provider and
model, then at a success at most once a minute; a success in between does not
look (it remembers that for up to 4,096 scopes, forgetting the oldest first).
An alert whose record lands after the last look, with no success after
it, is not closed, and stops showing 24 hours after its last refusal.

The log line is written before the refusal is raised. Recording the alert,
posting the webhook and closing an alert run as background tasks, so neither
a refused nor a successful model call waits on the database or the webhook,
and reporting a refusal never replaces the refusal. The webhook has a total
deadline; database writes are left to finish, or fail, on the database
client's own timeouts, because abandoning one would let the next write for
its scope overtake it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import weakref
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from mozaiksai.core.core_config import get_mongo_client
from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE, RuntimeCollections

if TYPE_CHECKING:
    from mozaiksai.core.adapters.provider_refusal import ModelProviderRefused, ProviderQuota

logger = logging.getLogger(__name__)

ALERTS_COLLECTION = RuntimeCollections.RUNTIME_PROVIDER_ALERTS

DETAILS_ENV = "MOZAIKS_PROVIDER_ALERT_DETAILS"
WEBHOOK_ENV = "MOZAIKS_OPERATOR_ALERT_WEBHOOK_URL"

NOTIFY_INTERVAL = timedelta(hours=1)
ACTIVE_WINDOW = timedelta(hours=24)
# How often a success looks for alerts this process did not record.
CLOSE_CHECK_INTERVAL = timedelta(minutes=1)
# How many scopes' last looks one process remembers; the oldest is forgotten first.
_CHECKED_LIMIT = 4096
# A total deadline, not an inactivity timeout, for one webhook post.
WEBHOOK_DEADLINE_SECONDS = 10.0
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)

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
    ]
    quota = getattr(refusal, "quota", None)
    if quota is not None:
        parts.append(_spent_quota_sentence(quota))
    parts.append(operator_action(refusal.provider, refusal.model, refusal.kind))
    url = console_url(refusal.provider, refusal.kind)
    if url:
        parts.append(url)
    return " ".join(parts)


def _spent_quota_sentence(quota: ProviderQuota) -> str:
    """Which provider quota is spent and when it resets, as the provider reported it."""
    name = f"Quota {quota.quota_id}" if quota.quota_id else "The provider's quota"
    limit = f" (limit {quota.limit})" if quota.limit else ""
    sentence = f"{name}{limit} is spent"
    if quota.retry_after_seconds is not None:
        # The classifier reports only quotas that reset an hour or more away.
        sentence += f"; it resets in about {max(1, round(quota.retry_after_seconds / 3600))} h"
    return sentence + "."


def provider_alert_details_enabled() -> bool:
    return os.getenv(DETAILS_ENV, "").strip().lower() in _TRUE


_AlertScope = tuple[str, str, str]  # (app_id, provider, model)


def _scope(app_id: str | None, provider: str | None, model: str | None) -> _AlertScope:
    return (str(app_id or ""), _provider_key(provider), str(model or ""))


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class CloseClaim:
    """A success's claim to close its scope's alerts: when it happened, and after which refusal."""

    scope: _AlertScope
    at: datetime
    stamp: int
    generation: int


class _ScopeLock:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


class RuntimeProviderAlertLedger:
    """Provider refusal alerts, one document per app, provider, model and kind.

    Ordering. A refusal is noted, and a success claims its close, at the moment
    each happens, and each gets a stamp: microseconds since the epoch, kept
    strictly increasing within the process (BSON dates hold only
    milliseconds). Their database writes then run one at a time per scope, in
    that order, each to completion. A close resolves only alerts last refused
    before its stamp, and a refusal stamped before an alert's close does not
    reopen it, so a write that reaches the database late, even from another
    process, never hides a newer refusal or revives an older one.

    A closed alert keeps its document (``resolved_at`` set), so the hourly
    notification limit survives a close and reopen.
    """

    def __init__(self, *, database: Any | None = None) -> None:
        self._database = database
        self._indexes_ready = False
        # Scopes with a refusal this process noted and has not closed: a success
        # closes these at once.
        self._open: set[_AlertScope] = set()
        # When this process last claimed a close per scope. A success for any
        # other scope touches the database at most once per CLOSE_CHECK_INTERVAL,
        # to close alerts recorded by another process or before a restart.
        self._checked: dict[_AlertScope, datetime] = {}
        # Bumped by every noted refusal: a close claimed before one keeps its scope open.
        self._generation: dict[_AlertScope, int] = {}
        # The generation each queued close was claimed at; one close per generation.
        self._closing: dict[_AlertScope, int] = {}
        self._last_stamp = 0
        # Per event loop (an asyncio lock belongs to one), held only while in use.
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[_AlertScope, _ScopeLock]] = (
            weakref.WeakKeyDictionary()
        )

    def _stamp(self, at: datetime) -> int:
        self._last_stamp = max((at - _EPOCH) // _MICROSECOND, self._last_stamp + 1)
        return self._last_stamp

    @asynccontextmanager
    async def _serialized(self, scope: _AlertScope) -> AsyncIterator[None]:
        locks = self._locks.setdefault(asyncio.get_running_loop(), {})
        entry = locks.setdefault(scope, _ScopeLock())
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0 and locks.get(scope) is entry:
                del locks[scope]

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

    def note_refusal(
        self, *, app_id: str | None, provider: str | None, model: str | None, now: datetime | None = None,
    ) -> int:
        """Mark a refusal as it happens, before its record is written; return its stamp."""
        scope = _scope(app_id, provider, model)
        self._open.add(scope)
        self._generation[scope] = self._generation.get(scope, 0) + 1
        return self._stamp(now or datetime.now(UTC))

    async def record(
        self,
        refusal: ModelProviderRefused,
        *,
        app_id: str | None = None,
        agent_name: str | None = None,
        workflow_name: str | None = None,
        now: datetime | None = None,
        stamp: int | None = None,
    ) -> bool:
        """Record one refused call at ``now``; return whether the operator is due a notification.

        One atomic write reopens a closed alert with a new count, refreshes it
        and claims the hourly notification: at most one refusal an hour, across
        processes, is told it is due.
        """
        now = now or datetime.now(UTC)
        stamp = self._stamp(now) if stamp is None else stamp
        stale = now - NOTIFY_INTERVAL
        scope = _scope(app_id, refusal.provider, refusal.model)
        alert_id = "|".join((*scope, refusal.kind))
        reopen = {"$or": [
            {"$ne": [{"$ifNull": ["$resolved_at", None]}, None]},
            {"$eq": [{"$ifNull": ["$first_seen", None]}, None]},
        ]}
        notify = {"$or": [
            {"$eq": [{"$ifNull": ["$notified_at", None]}, None]},
            {"$lt": ["$notified_at", {"$literal": stale}]},
        ]}
        update = [
            {"$set": {"_reopen": reopen, "_notify": notify}},
            {"$set": {
                "app_id": {"$literal": scope[0]},
                "provider": {"$literal": scope[1]},
                "model": {"$literal": scope[2]},
                "kind": {"$literal": refusal.kind},
                "status": {"$literal": refusal.status},
                "agent_name": {"$literal": agent_name or None},
                "workflow_name": {"$literal": workflow_name or None},
                "first_seen": {"$cond": ["$_reopen", {"$literal": now}, "$first_seen"]},
                "last_seen": {"$cond": [
                    "$_reopen", {"$literal": now}, {"$max": ["$last_seen", {"$literal": now}]},
                ]},
                "last_stamp": {"$cond": [
                    "$_reopen", {"$literal": stamp}, {"$max": ["$last_stamp", {"$literal": stamp}]},
                ]},
                "count": {"$cond": ["$_reopen", 1, {"$add": ["$count", 1]}]},
                "resolved_at": None,
                "resolved_stamp": None,
                "notified_at": {"$cond": ["$_notify", {"$literal": now}, "$notified_at"]},
            }},
            {"$unset": ["_reopen", "_notify"]},
        ]
        # A refusal stamped before the alert's close is older news: it matches
        # nothing, and its upsert collides with the existing document.
        current = {"_id": alert_id, "$or": [{"resolved_at": None}, {"resolved_stamp": {"$lt": stamp}}]}
        async with self._serialized(scope):
            coll = await self._coll()
            for attempt in range(2):
                try:
                    before = await coll.find_one_and_update(
                        current, update, upsert=True,
                        projection={"notified_at": 1}, return_document=ReturnDocument.BEFORE,
                    )
                    break
                except DuplicateKeyError:
                    # Another process inserted it first (retry once), or it is older news.
                    if attempt:
                        return False
        notified = _utc((before or {}).get("notified_at"))
        return notified is None or notified < stale

    def begin_close(
        self, *, app_id: str | None, provider: str | None, model: str | None, now: datetime | None = None,
    ) -> CloseClaim | None:
        """A success's claim to close its scope's alerts, or ``None`` when there is no close to run.

        A scope this process noted a refusal for is always closed. Any other
        scope is checked at its first success here, then at most once per
        ``CLOSE_CHECK_INTERVAL``, since another process, or this one before a
        restart, may have recorded an alert this process cannot see.
        """
        scope = _scope(app_id, provider, model)
        at = now or datetime.now(UTC)
        if scope not in self._open:
            checked = self._checked.get(scope)
            if checked is not None and at - checked < CLOSE_CHECK_INTERVAL:
                return None
        generation = self._generation.get(scope, 0)
        if self._closing.get(scope) == generation:
            return None  # a close covering every refusal noted so far is already queued
        self._closing[scope] = generation
        self._note_checked(scope, at)
        return CloseClaim(scope, at, self._stamp(at), generation)

    def _note_checked(self, scope: _AlertScope, at: datetime) -> None:
        # Kept in the order of the looks, so the first entry is the oldest.
        self._checked.pop(scope, None)
        while len(self._checked) >= _CHECKED_LIMIT:
            # At worst, a forgotten scope looks again before its minute is up.
            del self._checked[next(iter(self._checked))]
        self._checked[scope] = at

    async def close(self, claim: CloseClaim) -> None:
        """Close the alerts a success disproves: those last refused before it."""
        scope = claim.scope
        try:
            async with self._serialized(scope):
                coll = await self._coll()
                await coll.update_many(
                    {
                        "app_id": scope[0], "provider": scope[1], "model": scope[2],
                        "resolved_at": None, "last_stamp": {"$lt": claim.stamp},
                    },
                    {"$set": {"resolved_at": claim.at, "resolved_stamp": claim.stamp}},
                )
            if self._generation.get(scope, 0) == claim.generation:
                self._open.discard(scope)
                self._generation.pop(scope, None)
        finally:
            if self._closing.get(scope) == claim.generation:
                del self._closing[scope]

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
    now: datetime,
    stamp: int,
) -> None:
    try:
        due = await ledger.record(
            refusal, app_id=app_id, agent_name=agent_name, workflow_name=workflow_name, now=now, stamp=stamp,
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
    """Log the refusal's details and note it now; record and notify in the background."""
    now = datetime.now(UTC)
    notice = operator_notice(refusal, agent_name=agent_name, workflow_name=workflow_name)
    logger.error("MODEL_PROVIDER_REFUSED %s", notice)
    ledger = ledger or get_runtime_provider_alert_ledger()
    stamp = ledger.note_refusal(app_id=app_id, provider=refusal.provider, model=refusal.model, now=now)
    return _spawn(_record_and_notify(
        ledger, refusal, notice,
        app_id=app_id, agent_name=agent_name, workflow_name=workflow_name, now=now, stamp=stamp,
    ))


async def _close(ledger: RuntimeProviderAlertLedger, claim: CloseClaim) -> None:
    try:
        await ledger.close(claim)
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
        claim = ledger.begin_close(app_id=app_id, provider=provider, model=model)
        if claim is None:
            return None
        return _spawn(_close(ledger, claim))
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
    "CloseClaim",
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
