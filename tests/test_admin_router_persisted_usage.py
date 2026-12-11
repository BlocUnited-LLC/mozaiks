from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from mozaiksai.core.auth.dependencies import UserPrincipal

admin_router = importlib.import_module("mozaiksai.core.admin.router")


class _FakeAsyncCursor:
    def __init__(self, docs):
        self._docs = list(docs)
        self._iter = iter(())

    def sort(self, field: str, direction: int):
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        self._docs.sort(key=lambda doc: doc.get(field) or epoch, reverse=direction < 0)
        return self

    def limit(self, count: int):
        self._docs = self._docs[:count]
        return self

    def __aiter__(self):
        self._iter = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class _FakeChatSessionsCollection:
    def __init__(self, *, aggregate_docs=None, find_docs=None):
        self.aggregate_docs = list(aggregate_docs or [])
        self.find_docs = list(find_docs or [])
        self.aggregate_calls = []
        self.find_calls = []

    def aggregate(self, pipeline):
        self.aggregate_calls.append(pipeline)
        return _FakeAsyncCursor(self.aggregate_docs)

    def find(self, query, projection):
        self.find_calls.append((dict(query), dict(projection)))
        docs = []
        for doc in self.find_docs:
            include = True
            for key, value in query.items():
                if doc.get(key) != value:
                    include = False
                    break
            if include:
                docs.append(doc)
        return _FakeAsyncCursor(docs)


class _FakeAppRegistryCollection:
    def __init__(self, docs):
        self.docs = list(docs)

    def find(self, _query, _projection):
        return _FakeAsyncCursor(self.docs)


@pytest.mark.asyncio
async def test_build_persisted_admin_stats_reads_chat_session_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    collection = _FakeChatSessionsCollection(
        aggregate_docs=[
            {
                "tracked_chats": 4,
                "active_chats": 1,
                "completed_chats": 2,
                "failed_chats": 1,
            }
        ]
    )
    monkeypatch.setattr(admin_router, "_get_chat_sessions_collection", lambda: collection)

    stats = await admin_router._build_persisted_admin_stats()

    assert stats == {
        "active_chats": 1,
        "tracked_chats": 4,
        "completed_chats": 2,
        "failed_chats": 1,
        "telemetry_source": "ag2_opentelemetry",
    }
    assert len(collection.aggregate_calls) == 1
    project_stage = collection.aggregate_calls[0][0]["$project"]
    assert "usage_" + "prompt_tokens_final" not in project_stage
    assert "tool_calls" + "_final" not in project_stage
    # Each lifecycle count is its own status match, so a session with an
    # unknown status is counted as tracked and as nothing else.
    group_stage = collection.aggregate_calls[0][1]["$group"]
    assert {
        name: group_stage[name]["$sum"]["$cond"][0]["$eq"][1]
        for name in ("active_chats", "completed_chats", "failed_chats")
    } == {"active_chats": 0, "completed_chats": 1, "failed_chats": 2}


@pytest.mark.asyncio
async def test_failed_session_has_an_end_time_in_runs_and_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed session records ``failed_at``, never ``completed_at``.

    Reading only ``completed_at`` left every failed run with no end time, so
    the portal listed it as still running.

    The stored datetimes are naive, as the Mongo client returns them (they are
    UTC). Sent without an offset, a browser would read them as local time.
    """
    now = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)
    stored_now = now.replace(tzinfo=None)
    failed_at = stored_now - timedelta(minutes=4)
    collection = _FakeChatSessionsCollection(
        find_docs=[
            {
                "_id": "chat-failed",
                "app_id": "app-1",
                "workflow_name": "PlanBuilder",
                "user_id": "user-1",
                "status": 2,
                "created_at": stored_now - timedelta(minutes=5),
                "failed_at": failed_at,
                # No stored duration: the runtime can only come from failed_at.
                "messages": [{"role": "assistant", "content": "Draft"}],
            },
            {
                "_id": "chat-running",
                "app_id": "app-1",
                "workflow_name": "PlanBuilder",
                "user_id": "user-2",
                "status": 0,
                "created_at": stored_now - timedelta(minutes=1),
                "duration_sec": 0.0,
                "messages": [],
            },
        ]
    )
    monkeypatch.setattr(admin_router, "_get_chat_sessions_collection", lambda: collection)
    monkeypatch.setattr(admin_router, "_utc_now", lambda: now)

    runs = (await admin_router._build_persisted_admin_runs(app_id="app-1", active_only=False, limit=10))["runs"]

    by_id = {run["chat_id"]: run for run in runs}
    assert by_id["chat-failed"]["status"] == 2
    assert by_id["chat-failed"]["started_at"] == "2026-05-08T11:55:00+00:00"
    assert by_id["chat-failed"]["ended_at"] == "2026-05-08T11:56:00+00:00"
    # One minute from start to failure, not the five minutes since it started.
    assert by_id["chat-failed"]["runtime_sec"] == 60.0
    assert by_id["chat-running"]["ended_at"] is None
    assert by_id["chat-running"]["runtime_sec"] == 60.0
    assert collection.find_calls[0][1]["failed_at"] == 1

    class _Client(dict):
        pass

    client = _Client(mozaiksai={"ChatSessions": collection})
    monkeypatch.setattr("mozaiksai.core.core_config.get_mongo_client", lambda: client)
    principal = type("Principal", (), {"user_id": "admin"})()

    response = await admin_router.get_admin_sessions(app_id="app-1", workflow=None, limit=10, user=principal)

    sessions = {session["id"]: session for session in response["sessions"]}
    assert sessions["chat-failed"]["ended_at"] == "2026-05-08T11:56:00+00:00"
    assert sessions["chat-failed"]["failed_at"] == "2026-05-08T11:56:00+00:00"
    assert sessions["chat-failed"]["created_at"] == "2026-05-08T11:55:00+00:00"
    assert sessions["chat-running"]["ended_at"] is None
    assert sessions["chat-running"]["created_at"] == "2026-05-08T11:59:00+00:00"
    # The projection asks for the fields a session really stores.
    projection = collection.find_calls[-1][1]
    assert projection.get("completed_at") == 1 and projection.get("failed_at") == 1
    assert "ended_at" not in projection


@pytest.mark.asyncio
async def test_build_persisted_admin_runs_maps_sessions_to_existing_ui_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)
    collection = _FakeChatSessionsCollection(
        find_docs=[
            {
                "_id": "chat-running",
                "app_id": "app-1",
                "workflow_name": "ValueEngine",
                "user_id": "user-1",
                "status": 0,
                "created_at": now - timedelta(seconds=90),
                "completed_at": None,
                "duration_sec": 0.0,
                "messages": [
                    {"role": "user", "content": "Hi"},
                    {"role": "assistant", "content": "Hello"},
                ],
            },
            {
                "_id": "chat-complete",
                "app_id": "app-1",
                "workflow_name": "PlanBuilder",
                "user_id": "user-2",
                "status": 1,
                "created_at": now - timedelta(minutes=10),
                "completed_at": now - timedelta(minutes=9, seconds=40),
                "duration_sec": 15.0,
                "messages": [
                    {"role": "assistant", "content": "Draft 1"},
                    {"role": "assistant", "content": "Draft 2"},
                ],
            },
            {
                "_id": "chat-other-app",
                "app_id": "app-2",
                "workflow_name": "OtherWorkflow",
                "user_id": "user-3",
                "status": 1,
                "created_at": now - timedelta(minutes=20),
                "completed_at": now - timedelta(minutes=19, seconds=50),
                "duration_sec": 10.0,
                "messages": [],
            },
        ]
    )
    monkeypatch.setattr(admin_router, "_get_chat_sessions_collection", lambda: collection)
    monkeypatch.setattr(admin_router, "_utc_now", lambda: now)

    response = await admin_router._build_persisted_admin_runs(app_id="app-1", active_only=False, limit=10)

    assert response["total"] == 2
    assert [run["chat_id"] for run in response["runs"]] == ["chat-running", "chat-complete"]
    assert response["runs"][0]["ended_at"] is None
    assert response["runs"][0]["runtime_sec"] == 90.0
    assert response["runs"][0]["agent_turns"] == 1
    assert response["runs"][0]["telemetry_source"] == "ag2_opentelemetry"
    assert "tool_calls" not in response["runs"][0]
    assert "prompt_tokens" not in response["runs"][0]
    assert response["runs"][1]["ended_at"] == (now - timedelta(minutes=9, seconds=40)).isoformat()
    assert response["runs"][1]["runtime_sec"] == 20.0
    assert response["runs"][1]["agent_turns"] == 2


@pytest.mark.asyncio
async def test_build_persisted_admin_runs_respects_active_only_and_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)
    collection = _FakeChatSessionsCollection(
        find_docs=[
            {
                "_id": "chat-1",
                "app_id": "app-1",
                "workflow_name": "A",
                "user_id": "u1",
                "status": 0,
                "created_at": now - timedelta(minutes=1),
                "completed_at": None,
                "duration_sec": 0.0,
                "messages": [],
            },
            {
                "_id": "chat-2",
                "app_id": "app-1",
                "workflow_name": "B",
                "user_id": "u2",
                "status": 0,
                "created_at": now - timedelta(minutes=2),
                "completed_at": None,
                "duration_sec": 0.0,
                "messages": [],
            },
            {
                "_id": "chat-3",
                "app_id": "app-1",
                "workflow_name": "C",
                "user_id": "u3",
                "status": 1,
                "created_at": now - timedelta(minutes=3),
                "completed_at": now - timedelta(minutes=2, seconds=30),
                "duration_sec": 30.0,
                "messages": [],
            },
        ]
    )
    monkeypatch.setattr(admin_router, "_get_chat_sessions_collection", lambda: collection)
    monkeypatch.setattr(admin_router, "_utc_now", lambda: now)

    response = await admin_router._build_persisted_admin_runs(app_id="app-1", active_only=True, limit=1)

    assert response["total"] == 1
    assert [run["chat_id"] for run in response["runs"]] == ["chat-1"]


@pytest.mark.asyncio
async def test_admin_usage_endpoint_delegates_to_runtime_usage_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeLedger:
        async def query_usage(self, *, app_id=None, user_id=None, limit=200):
            return {
                "app_id": app_id,
                "user_id": user_id,
                "limit": limit,
                "totals": {"total_tokens": 123},
            }

    class _FakeAlertLedger:
        async def query_alerts(self, *, app_id=None, user_id=None, limit=100):
            return [{"app_id": app_id, "user_id": user_id, "limit": limit}]

    monkeypatch.setattr(
        "mozaiksai.core.usage.get_runtime_usage_ledger",
        lambda: _FakeLedger(),
    )
    monkeypatch.setattr(
        "mozaiksai.core.usage.get_runtime_token_budget_alert_ledger",
        lambda: _FakeAlertLedger(),
    )
    _no_provider_alerts(monkeypatch)
    async def passthrough_usage(usage):
        return usage

    monkeypatch.setattr(admin_router, "_enrich_usage_with_app_registry", passthrough_usage)

    response = await admin_router.get_admin_usage(
        app_id="app-1",
        user_id="user-1",
        limit=50,
        user=object(),
    )

    assert response == {
        "app_id": "app-1",
        "user_id": "user-1",
        "limit": 50,
        "totals": {"total_tokens": 123},
        "token_budget_alerts": [{"app_id": "app-1", "user_id": "user-1", "limit": 50}],
        "provider_alerts": [],
        "wallet_totals": [],
    }


class _FakeProviderAlertLedger:
    def __init__(self, alerts=None, error=None):
        self.alerts, self.error, self.calls = list(alerts or []), error, []

    async def active(self, *, app_id=None, limit=20, now=None):
        self.calls.append(app_id)
        if self.error:
            raise self.error
        return self.alerts


def _no_provider_alerts(monkeypatch, ledger=None):
    ledger = ledger or _FakeProviderAlertLedger()
    monkeypatch.setattr("mozaiksai.core.usage.provider_alerts._global_ledger", ledger)
    return ledger


async def _usage_with_provider_alerts(monkeypatch, ledger, *, app_id="app-1", user=None):
    class _FakeLedger:
        async def query_usage(self, *, app_id=None, user_id=None, limit=200):
            return {"totals": {}}

    class _FakeAlertLedger:
        async def query_alerts(self, *, app_id=None, user_id=None, limit=100):
            return []

    async def passthrough_usage(usage):
        return usage

    monkeypatch.setattr("mozaiksai.core.usage.get_runtime_usage_ledger", lambda: _FakeLedger())
    monkeypatch.setattr("mozaiksai.core.usage.get_runtime_token_budget_alert_ledger", lambda: _FakeAlertLedger())
    monkeypatch.setattr(admin_router, "_enrich_usage_with_app_registry", passthrough_usage)
    _no_provider_alerts(monkeypatch, ledger)
    return await admin_router.get_admin_usage(
        app_id=app_id, user_id=None, limit=50, user=user if user is not None else object(),
    )


_REFUSED = {
    "app_id": "app-1", "provider": "google", "model": "gemini-3.8-flash", "kind": "billing", "status": 402,
    "count": 4, "first_seen": datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
    "last_seen": datetime(2026, 12, 7, 12, 5, tzinfo=UTC), "workflow_name": "AppGenerator", "agent_name": "ModuleAgent",
}


@pytest.mark.asyncio
async def test_admin_usage_tells_admins_the_model_provider_refused_without_naming_it(monkeypatch) -> None:
    monkeypatch.delenv("MOZAIKS_PROVIDER_ALERT_DETAILS", raising=False)
    ledger = _FakeProviderAlertLedger([_REFUSED])

    response = await _usage_with_provider_alerts(monkeypatch, ledger)

    assert ledger.calls == ["app-1"]
    [alert] = response["provider_alerts"]
    assert (alert["kind"], alert["count"], alert["last_seen"]) == ("billing", 4, "2026-12-07T12:05:00+00:00")
    assert not {"provider", "provider_label", "model", "status", "action", "console_url"} & set(alert)


@pytest.mark.asyncio
async def test_admin_usage_names_the_provider_and_its_console_when_the_deployment_opts_in(monkeypatch) -> None:
    monkeypatch.setenv("MOZAIKS_PROVIDER_ALERT_DETAILS", "true")

    response = await _usage_with_provider_alerts(monkeypatch, _FakeProviderAlertLedger([_REFUSED]))

    [alert] = response["provider_alerts"]
    assert (alert["provider_label"], alert["model"], alert["console_url"]) == (
        "Google AI Studio", "gemini-3.8-flash", "https://ai.studio/projects",
    )


@pytest.mark.asyncio
async def test_an_admin_bound_to_one_app_sees_only_that_apps_provider_alerts(monkeypatch) -> None:
    from types import SimpleNamespace

    bound = SimpleNamespace(app_id="app-1")

    other = _FakeProviderAlertLedger([_REFUSED])
    with pytest.raises(HTTPException) as refused:
        await _usage_with_provider_alerts(monkeypatch, other, app_id="app-2", user=bound)
    every = _FakeProviderAlertLedger([_REFUSED])
    asked_for_all = await _usage_with_provider_alerts(monkeypatch, every, app_id=None, user=bound)
    unbound = _FakeProviderAlertLedger([_REFUSED])
    await _usage_with_provider_alerts(monkeypatch, unbound, app_id=None)

    assert (refused.value.status_code, other.calls) == (403, [])
    assert every.calls == ["app-1"] and len(asked_for_all["provider_alerts"]) == 1
    # The deployment's operator, bound to no app, sees every app's alerts.
    assert unbound.calls == [None]


class _ScopeRecorder:
    """Records the app scope each admin read reaches its data source with."""

    def __init__(self):
        self.app_ids: list[str | None] = []

    def chat_sessions(self):
        recorder = self

        class _Collection(_FakeChatSessionsCollection):
            def aggregate(self, pipeline):
                match = pipeline[0].get("$match", {}) if pipeline else {}
                recorder.app_ids.append(match.get("app_id"))
                return super().aggregate(pipeline)

            def find(self, query, projection):
                recorder.app_ids.append(query.get("app_id"))
                return super().find(query, projection)

        return _Collection()


async def _read_every_admin_endpoint(monkeypatch, *, user, app_id):
    """Call stats, runs, sessions and usage as ``user`` asking for ``app_id``.

    Returns, per endpoint, the app scope its data source saw, or the HTTP
    status it refused with.
    """
    recorder = _ScopeRecorder()
    collection = recorder.chat_sessions()
    monkeypatch.setattr(admin_router, "_get_chat_sessions_collection", lambda: collection)

    class _Client(dict):
        pass

    monkeypatch.setattr(
        "mozaiksai.core.core_config.get_mongo_client",
        lambda: _Client(mozaiksai={"ChatSessions": collection}),
    )

    class _UsageLedger:
        async def query_usage(self, *, app_id=None, user_id=None, limit=200):
            recorder.app_ids.append(app_id)
            return {"totals": {}}

    class _BudgetAlertLedger:
        async def query_alerts(self, *, app_id=None, user_id=None, limit=100):
            recorder.app_ids.append(app_id)
            return []

    class _WalletBalances:
        def aggregate(self, pipeline):
            match = pipeline[0].get("$match", {})
            recorder.app_ids.append(match.get("app_id"))

            class _Result:
                async def to_list(self, length=None):
                    return []

            return _Result()

    class _WalletLedger:
        async def _collections(self):
            return _WalletBalances(), None

    async def passthrough_usage(usage):
        return usage

    monkeypatch.setattr("mozaiksai.core.usage.get_runtime_usage_ledger", lambda: _UsageLedger())
    monkeypatch.setattr("mozaiksai.core.usage.get_runtime_token_budget_alert_ledger", lambda: _BudgetAlertLedger())
    monkeypatch.setattr("mozaiksai.core.tokens.wallet.get_token_wallet_ledger", lambda: _WalletLedger())
    monkeypatch.setattr(admin_router, "_enrich_usage_with_app_registry", passthrough_usage)
    provider_alerts = _no_provider_alerts(monkeypatch)

    calls = {
        "stats": lambda: admin_router.get_admin_stats(app_id=app_id, user=user),
        "runs": lambda: admin_router.get_admin_runs(app_id=app_id, active_only=False, limit=10, user=user),
        "sessions": lambda: admin_router.get_admin_sessions(app_id=app_id, workflow=None, limit=10, user=user),
        "usage": lambda: admin_router.get_admin_usage(app_id=app_id, user_id=None, limit=50, user=user),
    }
    seen: dict[str, object] = {}
    for name, call in calls.items():
        recorder.app_ids.clear()
        provider_alerts.calls.clear()
        try:
            await call()
        except HTTPException as exc:
            seen[name] = exc.status_code
            continue
        scopes = set(recorder.app_ids) | set(provider_alerts.calls)
        assert len(scopes) == 1, (name, scopes)
        seen[name] = scopes.pop()
    return seen


def _admin(app_id: str | None = None) -> UserPrincipal:
    return UserPrincipal(
        user_id="admin", email=None, name=None, roles=["admin"], scopes=[], raw_claims={}, app_id=app_id,
    )


@pytest.mark.asyncio
async def test_an_admin_bound_to_one_app_reads_only_that_app(monkeypatch) -> None:
    # The token carries an app claim (AUTH_APP_ID_CLAIM / KEYCLOAK_APP_ID_CLAIM).
    bound = _admin(app_id="app-1")
    every = ("stats", "runs", "sessions", "usage")

    asked_for_other = await _read_every_admin_endpoint(monkeypatch, user=bound, app_id="app-2")
    asked_for_none = await _read_every_admin_endpoint(monkeypatch, user=bound, app_id=None)
    asked_for_own = await _read_every_admin_endpoint(monkeypatch, user=bound, app_id="app-1")

    # Naming another app is refused before any data is read, not turned into
    # an error payload or a 500.
    assert asked_for_other == dict.fromkeys(every, 403)
    # Naming no app means the admin's own app, never every app.
    assert asked_for_none == dict.fromkeys(every, "app-1")
    assert asked_for_own == dict.fromkeys(every, "app-1")


@pytest.mark.asyncio
async def test_an_admin_bound_to_no_app_reads_any_app_or_all(monkeypatch) -> None:
    every = ("stats", "runs", "sessions", "usage")

    # The deployment's operator: no app claim on its token.
    operator = _admin()

    assert await _read_every_admin_endpoint(monkeypatch, user=operator, app_id="app-2") == dict.fromkeys(every, "app-2")
    assert await _read_every_admin_endpoint(monkeypatch, user=operator, app_id=None) == dict.fromkeys(every, None)


@pytest.mark.asyncio
async def test_admin_usage_still_loads_when_provider_alerts_cannot(monkeypatch) -> None:
    response = await _usage_with_provider_alerts(monkeypatch, _FakeProviderAlertLedger(error=RuntimeError("down")))

    assert response["provider_alerts"] == []
    assert response["totals"] == {}


@pytest.mark.asyncio
async def test_admin_usage_enrichment_infers_app_from_active_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _FakeAppRegistryCollection(
        [
            {
                "_id": "appreg_1",
                "app_id": "registry-app",
                "name": "Client Intake",
                "name_status": "named",
                "name_source": "value_engine_concept",
                "lifecycle_state": "building",
                "active_chat_id": "chat-1",
            }
        ]
    )
    monkeypatch.setattr(admin_router, "_get_app_registry_collection", lambda: registry)

    usage = await admin_router._enrich_usage_with_app_registry(
        {
            "by_run": [{"chat_id": "chat-1", "prompt_tokens": 10}],
            "events": [{"chat_id": "chat-1", "completion_tokens": 3}],
        }
    )

    assert usage["by_run"][0]["app_id"] == "registry-app"
    assert usage["by_run"][0]["app_name"] == "Client Intake"
    assert usage["events"][0]["app_id"] == "registry-app"
    assert usage["events"][0]["lifecycle_state"] == "building"
