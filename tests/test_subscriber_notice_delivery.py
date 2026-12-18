"""Signed read and private delivery against a disposable app, using no SMTP or payment API."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest_asyncio
import yaml

from mozaiksai.core import core_config
from mozaiksai.core.auth import UserPrincipal
from mozaiksai.core.billing import subscriber_notices as notices
from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE
from mozaiksai.core.profile.identity import account_profile_id
from mozaiksai.core.runtime.app.module_loader import ModuleNotificationsManifest
from mozaiksai.core.runtime.composition.module_event_router import ModuleEventRouter
from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
from mozaiksai.hosts.routers import notifications
from tests.test_studio_app_registry_ownership_mongo import registry_host  # noqa: F401

POST = "/api/billing/fulfillment/notice"
INBOX = "/api/notifications?kind=subscription"
APP = "generated-app"
KEY = "offline-generated-app-delivery"
HEADERS = {"x-internal-api-key": KEY}
COMMAND = {
    "app_id": APP, "user_id": "alice", "subscription_id": "private-subscription",
    "revision": 2, "review_id": "e" * 64, "stage": "price_change",
    "subject": "Notes annual plan", "body": "Annual billing changes from USD 50 to USD 60 on June 10.",
}


@pytest_asyncio.fixture
async def delivery(registry_host, monkeypatch):  # noqa: F811
    from mozaiksai.hosts import studio

    host = registry_host
    db = host.collection.database
    monkeypatch.setattr(core_config, "get_mongo_client", lambda: {SYSTEM_DATABASE: db, "mozaiks": db})
    monkeypatch.setenv("INTERNAL_API_KEY", KEY)
    monkeypatch.setenv("MOZAIKS_APP_URL", "https://customer.example")
    monkeypatch.setattr(studio.app.state, "loaded_app_id", APP, raising=False)
    monkeypatch.setattr(studio.app.state, "subscriptions_config", {}, raising=False)
    root = Path(__file__).resolve().parents[1] / "factory_app/build_context/mozaikspay/templates"
    declaration = root / "modules/billing_portal/contracts/notifications.yaml"
    rules = ModuleNotificationsManifest.model_validate(yaml.safe_load(declaration.read_text(encoding="utf-8")))
    module = SimpleNamespace(name="billing_portal", handler=None, manifests=SimpleNamespace(notifications=rules))
    router = ModuleEventRouter([module])
    host.router = router
    monkeypatch.setattr(studio.app.state, "module_event_router", router, raising=False)
    host.db = db
    host.mail = AsyncMock(return_value=True)
    monkeypatch.setattr(notices, "_email_adapter", lambda _: host.mail)
    await db["UserProfiles"].insert_one({
        "_id": account_profile_id(APP, "alice"), "app_id": APP, "user_id": "alice", "email": "alice@example.test",
        "email_verified": True, "verified_workspace": {"tenant_id": "tenant", "workspace_id": "team"},
    })
    return host


async def test_private_ingress_authorizes_app_and_exact_recipient(delivery):
    http = delivery.http
    for headers in ({}, delivery.headers("alice"), {"x-internal-api-key": "foreign"}):
        assert (await http.post(POST, headers=headers, json=COMMAND)).status_code == 401
    for changes, status in [
        ({"app_id": "other-app"}, 403), ({"user_id": "another"}, 409),
        ({"workspace_id": "foreign", "tenant_id": "tenant"}, 409),
        ({"review_id": "https://elsewhere.example"}, 422), ({"revision": True}, 422),
        ({"email": "other@example.test"}, 422), ({"stage": "remind"}, 422),
    ]:
        assert (await http.post(POST, headers=HEADERS, json={**COMMAND, **changes})).status_code == status
    assert await delivery.db["platform_notifications"].count_documents({}) == 0
    delivery.mail.assert_not_awaited()


async def test_duplicate_notice_targets_one_customer_and_email_then_retires_review(delivery):
    http = delivery.http
    owner = delivery.headers("alice")

    async def send(**changes):
        return await http.post(POST, headers=HEADERS, json={**COMMAND, **changes})

    first, second = await asyncio.gather(send(), send())
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.json()["notice_id"] == second.json()["notice_id"]
    assert first.json()["replayed"] != second.json()["replayed"]
    assert (await send()).json()["email"] == "delivered"
    delivery.mail.assert_awaited_once()
    email = delivery.mail.await_args.kwargs
    assert email["to"] == "alice@example.test"
    assert "https://customer.example/billing?review_id=" + COMMAND["review_id"] in email["body"]
    assert (await http.get(INBOX, headers=delivery.headers("bob"))).json()["notifications"] == []
    response = await http.get(INBOX, headers=owner)
    [alert] = response.json()["notifications"]
    assert alert["context"]["review_id"] == COMMAND["review_id"]
    assert alert["title"] == COMMAND["subject"] and alert["body"] == COMMAND["body"]
    assert COMMAND["subscription_id"] not in response.text and "alice@example.test" not in response.text
    assert (await send(body="Edited without a revision")).status_code == 409
    assert (await send(revision=1)).status_code == 409
    assert (await send(stage="cancel_confirmed", body="No renewal.")).status_code == 200
    assert (await send(stage="switch_confirmed")).status_code == 409
    assert (await send()).status_code == 409
    results = (await http.get(INBOX, headers=owner)).json()["notifications"]
    assert len(results) == 2
    assert all("review_id" not in row["context"] for row in results)
    assert next(r for r in results if r["context"]["stage"] == "price_change")["context"]["superseded"]
    assert (await http.delete("/api/notifications", headers=owner)).json()["cleared_count"] == 2
    assert (await send(stage="cancel_confirmed", body="No renewal.")).json()["replayed"]
    assert (await http.get(INBOX, headers=owner)).json()["notifications"] == []
    assert delivery.mail.await_count == 2


async def test_verified_workspace_is_required_and_uncertain_email_never_resends(delivery, monkeypatch):
    command = {**COMMAND, "tenant_id": "tenant", "workspace_id": "team", "email_required": True}
    delivery.mail.side_effect = [False, TimeoutError("ambiguous SMTP delivery")]
    for expected in ("failed", "pending", "pending"):
        response = await delivery.http.post(POST, headers=HEADERS, json=command)
        assert response.status_code == 200, response.text
        assert response.json()["email"] == expected
    assert delivery.mail.await_count == 2
    hooks = PlatformHookRegistry()
    membership = {"tenant_id": "tenant", "workspace_id": "other"}
    hooks.register_bundle({"notification_scope_resolver": lambda **kw: {
        "app_id": APP, "user_id": kw["principal"].user_id, **membership, "permissions": [], "roles": [],
    }}, source="test")
    monkeypatch.setattr(notifications, "get_platform_hooks", lambda: hooks)
    assert (await delivery.http.get(INBOX, headers=delivery.headers("alice"))).json()["count"] == 0
    membership["workspace_id"] = "team"
    assert (await delivery.http.get(INBOX, headers=delivery.headers("alice"))).json()["count"] == 1


async def test_unverified_email_keeps_in_app_delivery_and_new_revision_retires_old_link(delivery):
    await delivery.db["UserProfiles"].update_one({"user_id": "alice"}, {"$set": {"email_verified": False}})
    for revision in (2, 3):
        response = await delivery.http.post(POST, headers=HEADERS, json={
            **COMMAND, "revision": revision, "review_id": str(revision) * 64,
        })
        assert response.json()["email"] == "unavailable" and response.json()["in_app"] == "delivered"
    results = (await delivery.http.get(INBOX, headers=delivery.headers("alice"))).json()["notifications"]
    assert [row["context"]["review_id"] for row in results if "review_id" in row["context"]] == ["3" * 64]
    delivery.mail.assert_not_awaited()


async def test_broadened_delivery_contract_fails_closed_and_recovers_on_exact_replay(delivery):
    rule = delivery.router._notifications_by_key[("billing_portal", "subscriber_notice")]
    rule["audience"]["roles"] = ["admin"]
    assert (await delivery.http.post(POST, headers=HEADERS, json=COMMAND)).status_code == 503
    assert await delivery.db["platform_notifications"].count_documents({}) == 0
    delivery.mail.assert_not_awaited()
    del rule["audience"]["roles"]
    stale = {**COMMAND, "review_id": "a" * 64}
    assert (await delivery.http.post(POST, headers=HEADERS, json=stale)).status_code == 409
    assert (await delivery.http.post(POST, headers=HEADERS, json=COMMAND)).status_code == 200
    delivery.mail.assert_awaited_once()


async def test_cancel_before_renewal_supersedes_a_scheduled_switch(delivery):
    async def stage(name):
        return await delivery.http.post(POST, headers=HEADERS, json={**COMMAND, "stage": name})

    for name in ("price_change", "consent_confirmed", "switch_confirmed", "cancel_confirmed"):
        assert (await stage(name)).status_code == 200
    assert (await stage("cancel_confirmed")).json()["replayed"]
    assert (await stage("switch_confirmed")).status_code == 409
    response = await delivery.http.get(INBOX + "&status=unread", headers=delivery.headers("alice"))
    assert [row["context"]["stage"] for row in response.json()["notifications"]] == ["cancel_confirmed"]
    assert (await stage("superseded")).status_code == 200
    assert (await stage("cancel_confirmed")).status_code == 409
    assert delivery.mail.await_count == 5


async def test_same_rule_id_on_another_module_keeps_its_audience(delivery):
    alerts = delivery.db["platform_notifications"]
    await alerts.insert_many([
        {"notification_id": module, "app_id": APP, "module_id": module, "rule_id": "subscriber_notice",
         "audience": {"user_ids": ["alice"]}}
        for module in ("newsletters", "billing_portal")
    ])
    principal = UserPrincipal(
        user_id="alice", email=None, name=None, roles=[], scopes=[], raw_claims={}, auth_provenance="token_validated",
        app_id=APP,
    )
    query = notifications._notification_query_for_principal(principal, APP, None)
    assert await alerts.distinct("module_id", query) == ["newsletters"]


async def test_generated_workspace_profile_only_grants_its_direct_billing_alert(delivery, monkeypatch):
    command = {**COMMAND, "tenant_id": "tenant", "workspace_id": "team"}
    assert (await delivery.http.post(POST, headers=HEADERS, json=command)).status_code == 200
    alerts = delivery.db["platform_notifications"]
    await alerts.insert_one({
        "notification_id": "other", "app_id": APP, "workspace_id": "team", "tenant_id": "tenant",
        "module_id": "workspace_support", "rule_id": "other", "audience": {"user_ids": ["alice"]},
    })
    hooks = PlatformHookRegistry()
    monkeypatch.setattr(notifications, "get_platform_hooks", lambda: hooks)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(subscriptions_config={})))
    principal = UserPrincipal(
        user_id="alice", email=None, name=None, roles=[], scopes=[], raw_claims={}, auth_provenance="token_validated",
        app_id=APP, tenant_id="tenant", workspace_id="team",
    )

    async def visible():
        scope = await notifications._verified_notification_scope(request, principal, APP)
        return await alerts.distinct("rule_id", notifications._notification_query_for_principal(principal, APP, scope))

    assert await visible() == ["subscriber_notice"]
    principal.workspace_id = "other"
    assert await visible() == []
    principal.workspace_id = "team"
    hooks.register_bundle({"module_scope_resolver": lambda **kw: {}}, source="test")
    assert await visible() == []
    monkeypatch.setattr(notifications, "get_platform_hooks", PlatformHookRegistry)
    await delivery.db["UserProfiles"].update_one({"user_id": "alice"}, {"$unset": {"verified_workspace": ""}})
    assert await visible() == []
