"""The operator, not the user, hears which provider refused and how to fix it.

Live batch run 56 (mozaiks#1198) stopped on spent Gemini credits. The user's
message names no provider; the operator needs the provider, the model and the
console to fix it, and needs to hear about it before users do.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError

from mozaiksai.core.adapters.provider_refusal import ModelProviderRefused
from mozaiksai.core.usage import provider_alerts as alerts
from mozaiksai.core.usage.provider_alerts import (
    RuntimeProviderAlertLedger,
    admin_provider_alerts,
    operator_notice,
    report_provider_refusal,
)

_HOOK = "https://hooks.example.test/services/T000/B000/secret-path"


def _refusal(kind: str = "billing", status: int = 402, *, provider: str | None = "google",
             model: str | None = "gemini-3.8-flash") -> ModelProviderRefused:
    return ModelProviderRefused(kind, status, provider=provider, model=model)  # type: ignore[arg-type]


def test_the_operator_notice_names_the_provider_the_model_and_the_fix() -> None:
    notice = operator_notice(_refusal(), agent_name="ModuleAgent", workflow_name="AppGenerator")

    assert notice == (
        "Google AI Studio refused gemini-3.8-flash (HTTP 402, billing) for AppGenerator/ModuleAgent. "
        "Add credits or restore billing on the Google AI Studio account. https://ai.studio/projects"
    )


@pytest.mark.parametrize(
    ("kind", "status", "provider", "fix", "url"),
    [
        ("credentials", 401, "openai", "Replace the OpenAI API key", "https://platform.openai.com/api-keys"),
        ("billing", 429, "openai", "Add credits or restore billing on the OpenAI account",
         "https://platform.openai.com/settings/organization/billing/overview"),
        ("permission", 403, "anthropic", "Grant the Anthropic account access to m-1",
         "https://console.anthropic.com/settings/limits"),
        ("model_unavailable", 404, "google", "m-1 is not available to the Google AI Studio account",
         "https://ai.studio/projects"),
    ],
)
def test_each_kind_points_at_its_own_fix(kind: str, status: int, provider: str, fix: str, url: str) -> None:
    notice = operator_notice(_refusal(kind, status, provider=provider, model="m-1"))

    assert fix in notice
    assert notice.endswith(url)


def test_a_provider_without_a_known_console_is_named_and_given_no_link() -> None:
    notice = operator_notice(_refusal("credentials", 401, provider="ollama", model=None))

    assert notice == "ollama refused the configured model (HTTP 401, credentials). Replace the ollama API key this deployment uses."


# --- what the admin API shows ------------------------------------------------

_SEEN = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
_STORED = {
    "_id": "app-1|google|gemini-3.8-flash|billing", "app_id": "app-1", "provider": "google",
    "model": "gemini-3.8-flash", "kind": "billing", "status": 402, "count": 3,
    "first_seen": _SEEN, "last_seen": _SEEN, "notified_at": _SEEN,
    "workflow_name": "AppGenerator", "agent_name": "ModuleAgent",
}


def test_admins_see_that_the_provider_refused_but_not_which_provider_by_default(monkeypatch) -> None:
    monkeypatch.delenv(alerts.DETAILS_ENV, raising=False)

    [shown] = admin_provider_alerts([_STORED])

    assert shown == {
        "kind": "billing", "count": 3, "first_seen": _SEEN.isoformat(), "last_seen": _SEEN.isoformat(),
        "app_id": "app-1", "workflow_name": "AppGenerator", "agent_name": "ModuleAgent",
    }
    for leak in ("google", "Google", "gemini", "ai.studio", "402"):
        assert leak not in json.dumps(shown)


def test_a_deployment_that_opts_in_shows_its_admins_the_provider_and_the_fix(monkeypatch) -> None:
    monkeypatch.setenv(alerts.DETAILS_ENV, "true")

    [shown] = admin_provider_alerts([_STORED])

    assert shown["provider_label"] == "Google AI Studio"
    assert (shown["provider"], shown["model"], shown["status"]) == ("google", "gemini-3.8-flash", 402)
    assert shown["action"] == "Add credits or restore billing on the Google AI Studio account."
    assert shown["console_url"] == "https://ai.studio/projects"


# --- the ledger, against a real MongoDB ---------------------------------------


@pytest.fixture
async def database():
    uri = os.getenv("MONGO_URI")
    required = os.getenv("MOZAIKS_REQUIRE_REAL_MONGO") == "1"
    if not uri:
        if required:
            pytest.fail("MOZAIKS_REQUIRE_REAL_MONGO=1 requires MONGO_URI")
        pytest.skip("requires a reachable MongoDB via MONGO_URI")
    client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=2000)
    try:
        await client.admin.command("ping")
    except Exception:
        client.close()
        if required:
            pytest.fail("MOZAIKS_REQUIRE_REAL_MONGO=1 requires reachable MongoDB")
        pytest.skip("requires a reachable MongoDB via MONGO_URI")
    db = client["provider_alerts_test_" + uuid4().hex]
    try:
        yield db
    finally:
        await client.drop_database(db.name)
        client.close()


GOOGLE = {"provider": "google", "model": "gemini-3.8-flash"}
T0 = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


async def _refused(ledger: RuntimeProviderAlertLedger, minutes: float, *, app_id: str = "app-1", **refusal: Any) -> bool:
    """A refusal as the middleware reports one: noted as it happens, then recorded."""
    stamp = ledger.note_refusal(app_id=app_id, provider=refusal.get("provider", "google"),
                                model=refusal.get("model", "gemini-3.8-flash"), now=_at(minutes))
    return await ledger.record(_refusal(**refusal), app_id=app_id, now=_at(minutes), stamp=stamp)


async def _succeeded(ledger: RuntimeProviderAlertLedger, minutes: float, *, app_id: str = "app-1") -> None:
    claim = ledger.begin_close(app_id=app_id, **GOOGLE, now=_at(minutes))
    if claim is not None:
        await ledger.close(claim)


@pytest.mark.asyncio
async def test_repeated_refusals_are_one_alert_that_notifies_at_most_hourly(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)

    due = [await _refused(ledger, 0), await _refused(ledger, 59), await _refused(ledger, 61)]

    assert due == [True, False, True]
    [alert] = await ledger.active(now=_at(61))
    assert (alert["count"], alert["app_id"], alert["kind"]) == (3, "app-1", "billing")
    assert alert["first_seen"].replace(tzinfo=UTC) == T0


@pytest.mark.asyncio
async def test_closing_and_reopening_an_alert_keeps_the_hourly_limit(database: Any) -> None:
    """A deployment that refuses on and off must not notify on every refusal."""
    ledger = RuntimeProviderAlertLedger(database=database)

    first = await _refused(ledger, 0)
    await _succeeded(ledger, 1)
    closed = await ledger.active(now=_at(1))
    again = await _refused(ledger, 2)
    [reopened] = await ledger.active(now=_at(2))
    later = await _refused(ledger, 61)

    assert (first, closed, again, later) == (True, [], False, True)
    # A reopened alert counts from its reopening.
    assert reopened["count"] == 1
    assert reopened["first_seen"].replace(tzinfo=UTC) == _at(2)


@pytest.mark.asyncio
async def test_processes_refusing_at_once_record_every_call_and_notify_once(database: Any) -> None:
    processes = [RuntimeProviderAlertLedger(database=database) for _ in range(8)]

    due = await asyncio.gather(*(process.record(_refusal(), app_id="app-1", now=_at(0)) for process in processes))

    assert sum(due) == 1
    [alert] = await processes[0].active(now=_at(0))
    assert alert["count"] == 8


@pytest.mark.asyncio
async def test_a_success_closes_only_the_alerts_it_disproves(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await _refused(ledger, 0)
    await _refused(ledger, 0, kind="model_unavailable", status=404, model="gemini-old")
    await _refused(ledger, 0, app_id="app-2")

    await _succeeded(ledger, 1)

    remaining = {(a["app_id"], a["model"]) for a in await ledger.active(now=_at(1))}
    assert remaining == {("app-1", "gemini-old"), ("app-2", "gemini-3.8-flash")}
    assert [a["app_id"] for a in await ledger.active(app_id="app-2", now=_at(1))] == ["app-2"]
    # Nothing left open for that scope: a success within the minute does not touch the database.
    assert ledger.begin_close(app_id="app-1", **GOOGLE, now=_at(1.5)) is None


@pytest.mark.asyncio
async def test_a_success_after_a_restart_closes_the_alert_recorded_before_it(database: Any) -> None:
    """Recovery is seen whichever process, or which run of the server, serves the success."""
    before_restart = RuntimeProviderAlertLedger(database=database)
    await _refused(before_restart, 0)

    after_restart = RuntimeProviderAlertLedger(database=database)  # or another worker or replica
    await _succeeded(after_restart, 1)

    assert await after_restart.active(now=_at(1)) == []


@pytest.mark.asyncio
async def test_a_process_looks_again_for_alerts_recorded_elsewhere_once_a_minute(database: Any) -> None:
    worker_a, worker_b = (RuntimeProviderAlertLedger(database=database) for _ in range(2))
    await _succeeded(worker_b, 0)    # B looks, and finds nothing to close
    await _refused(worker_a, 0.2)    # then A records a refusal

    await _succeeded(worker_b, 0.5)  # within the minute, B does not look again
    assert len(await worker_b.active(now=_at(0.5))) == 1
    await _succeeded(worker_b, 1.1)  # its next look closes it
    assert await worker_b.active(now=_at(1.1)) == []


@pytest.mark.asyncio
async def test_a_late_look_from_another_process_spares_a_newer_refusal(database: Any) -> None:
    recorder, other = (RuntimeProviderAlertLedger(database=database) for _ in range(2))
    success = _at(1)
    claim = other.begin_close(app_id="app-1", **GOOGLE, now=success)  # a success elsewhere, closing later;
    assert claim is not None
    await _refused(recorder, 1 + 0.5 / 60)                              # a refusal after it
    await other.close(claim)                                            # before that close landed.

    assert len(await recorder.active(now=_at(2))) == 1


class _GatedCollection:
    """Holds the reply to one method until released."""

    def __init__(self, collection: Any, method: str) -> None:
        self._collection, self._method = collection, method
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        if name != self._method:
            return getattr(self._collection, name)

        async def gated(*args: Any, **kwargs: Any) -> Any:
            self.reached.set()
            await self.release.wait()
            return await getattr(self._collection, name)(*args, **kwargs)

        return gated


class _GatedDatabase:
    def __init__(self, database: Any, method: str) -> None:
        self.collection = _GatedCollection(database[alerts.ALERTS_COLLECTION], method)

    def __getitem__(self, name: str) -> _GatedCollection:
        return self.collection


@pytest.mark.asyncio
async def test_a_success_while_the_refusal_is_still_being_recorded_closes_it(database: Any) -> None:
    gated = _GatedDatabase(database, "find_one_and_update")
    ledger = RuntimeProviderAlertLedger(database=gated)

    ledger.note_refusal(app_id="app-1", **GOOGLE)                        # refused at 0,
    recording = asyncio.create_task(ledger.record(_refusal(), app_id="app-1", now=_at(0)))
    await asyncio.wait_for(gated.collection.reached.wait(), timeout=5)  # its record still in flight,
    claim = ledger.begin_close(app_id="app-1", **GOOGLE, now=_at(1))      # then a success at 1.
    assert claim is not None
    closing = asyncio.create_task(ledger.close(claim))
    await asyncio.sleep(0.3)
    assert not closing.done(), "the close must wait for the refusal recorded before it"
    gated.collection.release.set()
    await asyncio.gather(recording, closing)

    assert await ledger.active(now=_at(1)) == []
    assert ledger.begin_close(app_id="app-1", **GOOGLE, now=_at(1.5)) is None


class _InsertedFirstElsewhere:
    """Another process inserts the alert between this process's match and its insert."""

    def __init__(self, database: Any) -> None:
        self._database = database
        self._collection = database[alerts.ALERTS_COLLECTION]
        self.collisions = 0

    def __getitem__(self, name: str) -> Any:
        return self

    def __getattr__(self, name: str) -> Any:
        return getattr(self._collection, name)

    async def find_one_and_update(self, *args: Any, **kwargs: Any) -> Any:
        if not self.collisions:
            self.collisions += 1
            await RuntimeProviderAlertLedger(database=self._database).record(_refusal(), app_id="app-1", now=_at(0))
            raise DuplicateKeyError("E11000 duplicate key error collection: RuntimeProviderAlerts")
        return await self._collection.find_one_and_update(*args, **kwargs)


@pytest.mark.asyncio
async def test_a_refusal_whose_insert_loses_to_another_process_is_added_to_its_alert(database: Any) -> None:
    collection = _InsertedFirstElsewhere(database)
    ledger = RuntimeProviderAlertLedger(database=collection)

    due = await _refused(ledger, 0)

    # The other process inserted first and was told to notify; this one adds its call.
    assert (collection.collisions, due) == (1, False)
    [alert] = await ledger.active(now=_at(0))
    assert alert["count"] == 2


@pytest.mark.asyncio
async def test_a_refusal_after_a_success_survives_that_success_s_late_close(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await _refused(ledger, 0)
    claim = ledger.begin_close(app_id="app-1", **GOOGLE, now=_at(1))   # a success at 1, closing later;
    assert claim is not None
    await _refused(RuntimeProviderAlertLedger(database=database), 2)  # another process refused at 2
    await ledger.close(claim)                                         # before that close landed.

    [alert] = await ledger.active(now=_at(2))
    assert (alert["count"], alert["last_seen"].replace(tzinfo=UTC)) == (2, _at(2))


@pytest.mark.asyncio
async def test_a_refusal_recorded_after_a_later_success_does_not_reopen_the_alert(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await _refused(ledger, 0)
    await _succeeded(ledger, 2)

    # Another process's refusal from minute 1 reaches the database after the close.
    due = await RuntimeProviderAlertLedger(database=database).record(_refusal(), app_id="app-1", now=_at(1))

    assert due is False
    assert await ledger.active(now=_at(2)) == []


@pytest.mark.asyncio
async def test_a_late_record_of_an_older_refusal_keeps_the_newest_time(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await _refused(ledger, 5)

    await RuntimeProviderAlertLedger(database=database).record(_refusal(), app_id="app-1", now=_at(3))

    [alert] = await ledger.active(now=_at(5))
    assert (alert["count"], alert["last_seen"].replace(tzinfo=UTC)) == (2, _at(5))


@pytest.mark.asyncio
async def test_a_refusal_noted_while_a_close_is_queued_keeps_the_scope_closable(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await _refused(ledger, 0)
    first = ledger.begin_close(app_id="app-1", **GOOGLE, now=_at(1))
    assert first is not None
    assert ledger.begin_close(app_id="app-1", **GOOGLE, now=_at(1)) is None  # one close per refusal noted

    await _refused(ledger, 2)  # refused again before that close ran
    await ledger.close(first)

    assert len(await ledger.active(now=_at(2))) == 1
    await _succeeded(ledger, 3)
    assert await ledger.active(now=_at(3)) == []


@pytest.mark.asyncio
async def test_a_refusal_in_the_same_millisecond_after_a_success_reopens_the_alert(database: Any) -> None:
    """BSON dates hold milliseconds; events within one are still ordered."""
    ledger = RuntimeProviderAlertLedger(database=database)
    await _refused(ledger, 0)
    same_millisecond = _at(1) + timedelta(microseconds=100)

    claim = ledger.begin_close(app_id="app-1", **GOOGLE, now=same_millisecond)
    assert claim is not None
    await ledger.close(claim)
    stamp = ledger.note_refusal(app_id="app-1", **GOOGLE, now=same_millisecond + timedelta(microseconds=800))
    await ledger.record(_refusal(), app_id="app-1", now=same_millisecond + timedelta(microseconds=800), stamp=stamp)

    assert len(await ledger.active(now=_at(2))) == 1


@pytest.mark.asyncio
async def test_a_success_in_the_same_millisecond_after_a_refusal_closes_it(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    same_millisecond = _at(1) + timedelta(microseconds=100)
    stamp = ledger.note_refusal(app_id="app-1", **GOOGLE, now=same_millisecond)
    await ledger.record(_refusal(), app_id="app-1", now=same_millisecond, stamp=stamp)

    claim = ledger.begin_close(app_id="app-1", **GOOGLE, now=same_millisecond + timedelta(microseconds=800))
    assert claim is not None
    await ledger.close(claim)

    assert await ledger.active(now=_at(2)) == []


@pytest.mark.asyncio
async def test_a_late_close_spares_a_refusal_from_later_in_its_millisecond(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await _refused(ledger, 0)
    success = _at(1) + timedelta(microseconds=100)
    claim = ledger.begin_close(app_id="app-1", **GOOGLE, now=success)  # a success, closing later;
    assert claim is not None
    other = RuntimeProviderAlertLedger(database=database)              # another process refused
    await other.record(_refusal(), app_id="app-1", now=success + timedelta(microseconds=300))
    await ledger.close(claim)                                          # before that close landed.

    assert len(await ledger.active(now=_at(2))) == 1


@pytest.mark.asyncio
async def test_a_late_record_of_an_older_refusal_cannot_expose_the_newest_to_an_older_success(database: Any) -> None:
    closer, newest, late = (RuntimeProviderAlertLedger(database=database) for _ in range(3))
    await _refused(closer, 2)
    await _refused(newest, 5)
    await late.record(_refusal(), app_id="app-1", now=_at(3))  # refused at 3, recorded only now

    await _succeeded(closer, 4)  # a success at 4 says nothing about the refusal at 5

    [alert] = await closer.active(now=_at(5))
    assert alert["last_seen"].replace(tzinfo=UTC) == _at(5)


@pytest.mark.asyncio
async def test_a_closed_scope_leaves_no_bookkeeping_behind(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    for app in ("app-1", "app-2", "app-3"):
        await _refused(ledger, 0, app_id=app)
        await _succeeded(ledger, 1, app_id=app)

    assert (ledger._open, ledger._generation, ledger._closing) == (set(), {}, {})
    assert ledger._locks.get(asyncio.get_running_loop(), {}) == {}


@pytest.mark.asyncio
async def test_an_alert_nobody_closes_stops_showing_a_day_after_its_last_refusal(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await _refused(ledger, 0)

    assert len(await ledger.active(now=T0 + timedelta(hours=23))) == 1
    assert await ledger.active(now=T0 + timedelta(hours=25)) == []


class _CountingDatabase:
    def __init__(self) -> None:
        self.reads = 0

    def __getitem__(self, name: str) -> Any:
        self.reads += 1
        raise RuntimeError("database unavailable")


@pytest.mark.asyncio
async def test_successes_with_no_alert_here_look_in_the_database_at_most_once_a_minute() -> None:
    database = _CountingDatabase()
    ledger = RuntimeProviderAlertLedger(database=database)

    tasks = [alerts.close_provider_alerts(app_id="app-1", **GOOGLE, ledger=ledger) for _ in range(5)]
    await alerts.drain_provider_alerts()
    later = alerts.close_provider_alerts(app_id="app-1", **GOOGLE, ledger=ledger)

    # The first success looks (and its failure stays in the background); the rest wait for the minute.
    assert [task is not None for task in tasks] == [True, False, False, False, False]
    assert (later, database.reads) == (None, 1)
    assert ledger._closing == {}


def test_remembered_looks_are_bounded_even_in_a_burst_of_scopes(monkeypatch) -> None:
    monkeypatch.setattr(alerts, "_CHECKED_LIMIT", 3)
    ledger = RuntimeProviderAlertLedger(database=_CountingDatabase())
    apps = [f"app-{n}" for n in range(1, 6)]

    # Five scopes look within the same second; at most three are remembered,
    # and the oldest look is the one forgotten.
    claims = [ledger.begin_close(app_id=app, **GOOGLE, now=_at(n / 60)) for n, app in enumerate(apps)]

    assert all(claim is not None for claim in claims)
    assert [scope[0] for scope in ledger._checked] == ["app-3", "app-4", "app-5"]
    ledger._closing.clear()  # as if those looks had finished
    # A scope looked at again moves to the newest end.
    assert ledger.begin_close(app_id="app-3", **GOOGLE, now=_at(2)) is not None
    assert [scope[0] for scope in ledger._checked] == ["app-4", "app-5", "app-3"]


# --- reporting -------------------------------------------------------------------


class _FakeLedger:
    def __init__(self, *, due: bool = True, error: Exception | None = None, hold: asyncio.Event | None = None) -> None:
        self.due, self.error, self.hold = due, error, hold
        self.records: list[dict[str, Any]] = []
        self.noted: list[dict[str, Any]] = []

    def note_refusal(self, *, now, **kwargs):
        self.noted.append(kwargs)
        return 1

    async def record(self, refusal, *, now, stamp, **kwargs):
        if self.hold is not None:
            await self.hold.wait()
        if self.error:
            raise self.error
        self.records.append({"kind": refusal.kind, **kwargs})
        return self.due


@pytest.fixture
def webhook(monkeypatch):
    posts: list[dict[str, Any]] = []
    behaviour: dict[str, Any] = {"code": 200, "hang": None}

    async def handler(request: httpx.Request) -> httpx.Response:
        posts.append({"url": str(request.url), "body": json.loads(request.content)})
        if behaviour["hang"] is not None:
            await behaviour["hang"].wait()
        return httpx.Response(behaviour["code"])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        alerts.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setenv(alerts.WEBHOOK_ENV, _HOOK)
    return posts, behaviour


@pytest.mark.asyncio
async def test_a_due_refusal_is_logged_recorded_and_sent_to_the_webhook(webhook, caplog) -> None:
    posts, _ = webhook
    ledger = _FakeLedger(due=True)

    with caplog.at_level(logging.ERROR, logger=alerts.logger.name):
        task = report_provider_refusal(
            _refusal(), app_id="app-1", agent_name="ModuleAgent", workflow_name="AppGenerator", ledger=ledger,  # type: ignore[arg-type]
        )
    await task

    notice = operator_notice(_refusal(), agent_name="ModuleAgent", workflow_name="AppGenerator")
    assert f"MODEL_PROVIDER_REFUSED {notice}" in caplog.messages
    assert ledger.records == [
        {"kind": "billing", "app_id": "app-1", "agent_name": "ModuleAgent", "workflow_name": "AppGenerator"},
    ]
    [post] = posts
    assert post["url"] == _HOOK
    assert post["body"] == {
        "text": f"Mozaiks: {notice}", "content": f"Mozaiks: {notice}", "event": "model_provider_refused",
        "provider": "google", "model": "gemini-3.8-flash", "kind": "billing", "status": 402,
    }


@pytest.mark.asyncio
async def test_a_refusal_already_notified_this_hour_is_not_sent_again(webhook) -> None:
    posts, _ = webhook

    await report_provider_refusal(_refusal(), ledger=_FakeLedger(due=False))  # type: ignore[arg-type]

    assert posts == []


@pytest.mark.asyncio
async def test_a_failing_webhook_is_logged_without_its_url(webhook, caplog) -> None:
    posts, behaviour = webhook
    behaviour["code"] = 500

    with caplog.at_level(logging.WARNING, logger=alerts.logger.name):
        await report_provider_refusal(_refusal(), ledger=_FakeLedger())  # type: ignore[arg-type]

    assert len(posts) == 1
    assert "Operator alert webhook failed: HTTPStatusError" in caplog.messages
    assert "secret-path" not in caplog.text


@pytest.mark.asyncio
async def test_a_webhook_that_never_finishes_is_abandoned_at_its_deadline(webhook, monkeypatch, caplog) -> None:
    posts, behaviour = webhook
    behaviour["hang"] = asyncio.Event()  # never set
    monkeypatch.setattr(alerts, "WEBHOOK_DEADLINE_SECONDS", 0.05)

    with caplog.at_level(logging.WARNING, logger=alerts.logger.name):
        await asyncio.wait_for(report_provider_refusal(_refusal(), ledger=_FakeLedger()), timeout=2)  # type: ignore[arg-type]

    assert len(posts) == 1
    assert "Operator alert webhook failed: TimeoutError" in caplog.messages


@pytest.mark.asyncio
async def test_an_unrecorded_refusal_sends_nothing(webhook) -> None:
    posts, _ = webhook

    await report_provider_refusal(_refusal(), ledger=_FakeLedger(error=RuntimeError("mongo down")))  # type: ignore[arg-type]

    assert posts == []


@pytest.mark.asyncio
async def test_reporting_returns_before_the_database_answers() -> None:
    ledger = _FakeLedger(hold=asyncio.Event())

    task = report_provider_refusal(_refusal(), ledger=ledger)  # type: ignore[arg-type]

    assert not task.done()
    # Noted at once, so a success that follows can close it before the record lands.
    assert ledger.noted == [{"app_id": None, "provider": "google", "model": "gemini-3.8-flash"}]
    await asyncio.sleep(0.2)
    assert ledger.records == [] and not task.done()  # a slow database is waited for, not abandoned,
    assert ledger.hold is not None
    ledger.hold.set()
    await asyncio.wait_for(task, timeout=2)
    assert len(ledger.records) == 1                # so its write is never overtaken by the next one.


def test_the_operator_notice_names_a_spent_quota_its_limit_and_its_reset() -> None:
    from mozaiksai.core.adapters.provider_refusal import ModelProviderRefused, ProviderQuota
    from mozaiksai.core.usage.provider_alerts import operator_notice

    spent = ModelProviderRefused(
        "billing", 429, provider="google", model="gemini-3.8-flash",
        quota=ProviderQuota("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "20", 57918.0),
    )
    notice = operator_notice(spent, agent_name="ValueInterviewAgent", workflow_name="ValueEngine")

    assert notice.startswith(
        "Google AI Studio refused gemini-3.8-flash (HTTP 429, billing) for ValueEngine/ValueInterviewAgent. "
        "Quota GenerateRequestsPerDayPerProjectPerModel-FreeTier (limit 20) is spent; it resets in about 16 h. "
    )
    assert notice.endswith("https://ai.studio/projects")
    # Without a name, limit or delay the sentence says only what is known.
    assert "The provider's quota is spent. " in operator_notice(
        ModelProviderRefused("billing", 429, provider="google", model="m", quota=ProviderQuota()),
    )
    # A refusal without a quota keeps the notice it always had.
    assert "is spent" not in operator_notice(ModelProviderRefused("billing", 402, provider="google", model="m"))
