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


@pytest.mark.asyncio
async def test_repeated_refusals_are_one_alert_that_notifies_at_most_hourly(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    t0 = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)

    due = [
        await ledger.record(_refusal(), app_id="app-1", now=t0),
        await ledger.record(_refusal(), app_id="app-1", now=t0 + timedelta(minutes=59)),
        await ledger.record(_refusal(), app_id="app-1", now=t0 + timedelta(minutes=61)),
    ]

    assert due == [True, False, True]
    [alert] = await ledger.active(now=t0 + timedelta(minutes=61))
    assert (alert["count"], alert["app_id"], alert["kind"]) == (3, "app-1", "billing")
    assert alert["first_seen"].replace(tzinfo=UTC) == t0


@pytest.mark.asyncio
async def test_concurrent_refusals_notify_once(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await ledger.record(_refusal(), app_id="app-1")  # the alert exists; the claim is what races
    await database[alerts.ALERTS_COLLECTION].update_many({}, {"$set": {"notified_at": None}})

    due = await asyncio.gather(*(ledger.record(_refusal(), app_id="app-1") for _ in range(8)))

    assert sum(due) == 1


@pytest.mark.asyncio
async def test_a_success_closes_only_the_alerts_it_disproves(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    await ledger.record(_refusal(), app_id="app-1")
    await ledger.record(_refusal("model_unavailable", 404, model="gemini-old"), app_id="app-1")
    await ledger.record(_refusal(), app_id="app-2")

    await ledger.resolve(app_id="app-1", provider="google", model="gemini-3.8-flash")

    remaining = {(a["app_id"], a["model"]) for a in await ledger.active()}
    assert remaining == {("app-1", "gemini-old"), ("app-2", "gemini-3.8-flash")}
    assert [a["app_id"] for a in await ledger.active(app_id="app-2")] == ["app-2"]


@pytest.mark.asyncio
async def test_a_success_in_a_process_that_recorded_nothing_touches_no_database() -> None:
    class _Unreachable:
        def __getitem__(self, name: str) -> Any:
            raise AssertionError("a success with no open alert must not reach the database")

    await RuntimeProviderAlertLedger(database=_Unreachable()).resolve(
        app_id="app-1", provider="google", model="gemini-3.8-flash",
    )


@pytest.mark.asyncio
async def test_an_alert_nobody_closes_stops_showing_a_day_after_its_last_refusal(database: Any) -> None:
    ledger = RuntimeProviderAlertLedger(database=database)
    t0 = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    await ledger.record(_refusal(), app_id="app-1", now=t0)

    assert len(await ledger.active(now=t0 + timedelta(hours=23))) == 1
    assert await ledger.active(now=t0 + timedelta(hours=25)) == []


# --- reporting -------------------------------------------------------------------


class _FakeLedger:
    def __init__(self, *, due: bool = True, error: Exception | None = None, delay: float = 0) -> None:
        self.due, self.error, self.delay = due, error, delay
        self.records: list[dict[str, Any]] = []

    async def record(self, refusal, **kwargs):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        self.records.append({"kind": refusal.kind, **kwargs})
        return self.due


@pytest.fixture
def webhook(monkeypatch):
    posts: list[dict[str, Any]] = []
    status = {"code": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append({"url": str(request.url), "body": json.loads(request.content)})
        return httpx.Response(status["code"])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        alerts.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setenv(alerts.WEBHOOK_ENV, _HOOK)
    return posts, status


@pytest.mark.asyncio
async def test_a_due_refusal_is_logged_recorded_and_sent_to_the_webhook(webhook, caplog) -> None:
    posts, _ = webhook
    ledger = _FakeLedger(due=True)

    with caplog.at_level(logging.ERROR, logger=alerts.logger.name):
        await report_provider_refusal(
            _refusal(), app_id="app-1", agent_name="ModuleAgent", workflow_name="AppGenerator", ledger=ledger,  # type: ignore[arg-type]
        )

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
    posts, status = webhook
    status["code"] = 500

    with caplog.at_level(logging.WARNING, logger=alerts.logger.name):
        await report_provider_refusal(_refusal(), ledger=_FakeLedger())  # type: ignore[arg-type]

    assert len(posts) == 1
    assert "Operator alert webhook failed: HTTPStatusError" in caplog.messages
    assert "secret-path" not in caplog.text


@pytest.mark.asyncio
async def test_an_unrecorded_refusal_sends_nothing_and_raises_nothing(webhook) -> None:
    posts, _ = webhook

    await report_provider_refusal(_refusal(), ledger=_FakeLedger(error=RuntimeError("mongo down")))  # type: ignore[arg-type]

    assert posts == []


@pytest.mark.asyncio
async def test_an_unreachable_ledger_cannot_hold_the_refusal_back(monkeypatch) -> None:
    monkeypatch.setattr(alerts, "LEDGER_TIMEOUT_SECONDS", 0.05)

    await asyncio.wait_for(
        report_provider_refusal(_refusal(), ledger=_FakeLedger(delay=30)),  # type: ignore[arg-type]
        timeout=2,
    )
