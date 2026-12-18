"""Offline acceptance using the real module router, signed test identity and plan facade."""

from __future__ import annotations

from copy import deepcopy
from shutil import copytree
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from mozaiksai.core.billing import fulfillment
from mozaiksai.core.runtime.app import live_catalog as catalog
from mozaiksai.core.runtime.app.entitlements import ConfiguredEntitlementAdapter
from mozaiksai.core.runtime.app.live_catalog import CustomerPlans, live_catalog_snapshot
from mozaiksai.core.runtime.app.module_loader import ModuleLoader
from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig
from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor
from mozaiksai.hosts.routers import billing
from tests import test_billing_fulfillment as receipts
from tests import test_entitlement_verified_identity_http as http
from tests import test_studio_settings_refinement as studio_settings
from tests import test_subscription_revision_inputs as revisions
from tests.test_build_context_mozaikspay_pack import TEMPLATES

runtime = http.runtime
dashboard_portal = studio_settings.dashboard_portal
saved_billing_build = studio_settings.saved_billing_build
settings_build = studio_settings.settings_build
selected = revisions.selected
FEATURE = "feature.module.reports.export_report"


class _Memory:
    def __init__(self):
        self.rows = {}

    async def insert_one(self, row):
        self.rows[row["_id"]] = deepcopy(row)

    async def find_one(self, query, projection=None):
        row = self.rows.get(query["_id"])
        if not row or any(row.get(key) != value for key, value in query.items()):
            return None
        return deepcopy({k: v for k, v in row.items() if not projection or projection.get(k)})

    async def replace_one(self, query, row):
        matches = await self.find_one(query)
        if matches:
            await self.insert_one(row)
        return SimpleNamespace(matched_count=int(bool(matches)))


@pytest.fixture
def terms(monkeypatch):
    store = _Memory()
    monkeypatch.setattr(catalog, "_collection", lambda: store)
    seed = SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v1", "label": "Reports", "default_plan_id": "free",
        "plans": [
            {"plan_id": "free", "label": "Free", "capabilities": [FEATURE]},
            {"plan_id": "team", "label": "Team", "price": {"amount_cents": 900}, "capabilities": [FEATURE]},
        ],
    })
    return dict(app_id=http.APP_ID, owner_user_id="owner", workspace_id="billing", build_id="accepted", seed=seed)


async def _request(editor, action, **values):
    state = await editor.read()
    return await editor.apply("owner", {"action": action, "version": state["version"], **values})


async def _publish(editor):
    state = await _request(editor, "preview")
    return await _request(editor, "publish", preview_id=state["preview"]["preview_id"])


def test_studio_owner_portal_requires_selected_accepted_build_and_local_authority(terms, settings_build, monkeypatch):
    from mozaiksai.hosts import studio

    portal = settings_build.portal
    url = "/api/studio/apps/notes/billing/catalog"
    assert portal.client.get("/api/studio/apps/hosted-notes/billing/catalog").status_code == 403
    monkeypatch.setattr(studio.app.state, "list_studio_app_bindings", None)
    monkeypatch.setattr(studio.app.state, "resolve_studio_dashboard_app_id", None, raising=False)
    assert portal.client.get(url).status_code == 409
    settings_build.bundle.lifecycle_status = studio.ArtifactLifecycleStatus.CURRENT
    monkeypatch.setattr(studio, "_settings_refinement_inputs", AsyncMock(return_value=({}, {"catalog": terms["seed"].model_dump()})))
    monkeypatch.setattr(studio, "get_connector", AsyncMock(return_value=None))
    data = portal.client.get(url).json()
    plans = data["live"]
    plans[0]["capabilities"] = []
    body = {"action": "save", "version": data["version"], "plans": plans}
    assert portal.client.post(url, json={**body, "build_id": "other"}).status_code == 409
    saved = portal.client.post(url, json={**body, "build_id": data["build_id"]})
    assert saved.status_code == 200 and saved.json()["revision"] == 0
    assert portal.client.get(url).json()["draft"] == plans
    monkeypatch.setattr(studio, "get_connector", AsyncMock(return_value={"service": "mozaikspay"}))
    assert portal.client.get(url).status_code == 403
    portal.state["user"] = "bob"
    assert portal.client.get(url).status_code == 404
    assert portal.client.post(url, json=body).status_code == 404


@pytest.mark.asyncio
async def test_same_bundle_module_http_before_and_after_publish_and_rollback(terms, runtime):
    editor = CustomerPlans(**terms)
    checker = ConfiguredEntitlementAdapter(config=terms["seed"], live=True)
    executor = ModuleExecutor(entitlement_checker=checker)
    executor.register("reports", runtime.handler, action_method_map={"export_report": "export_report"})
    client = runtime.client()
    client.app.state.executor_registry.module_executor = executor

    def direct():
        return http._export(client, runtime.token("customer"))

    assert direct().status_code == 200
    plans = (await editor.read())["live"]
    plans[0]["capabilities"] = []
    saved = await _request(editor, "save", plans=plans)
    assert saved["revision"] == 0 and direct().status_code == 200
    assert (await CustomerPlans(**terms).read())["draft"] == plans
    with pytest.raises(RuntimeError, match="changed"):
        await editor.apply("owner", {"action": "discard", "version": 0})
    with pytest.raises(PermissionError):
        await editor.apply("other", {"action": "discard", "version": saved["version"]})
    assert (await _publish(editor))["revision"] == 1
    denial = direct()
    assert http._refused(denial)
    assert denial.json()["detail"]["capability_id"] == FEATURE
    assert runtime.handler.calls == 2
    with pytest.raises(PermissionError):
        await CustomerPlans(**{**terms, "workspace_id": "another"}).read()
    assert (await CustomerPlans(**{**terms, "app_id": "another"}).read())["revision"] == 0
    regenerated = CustomerPlans(**{**terms, "build_id": "regenerated"})
    assert (await regenerated.read())["live"] == plans
    with pytest.raises(RuntimeError, match="no longer current"):
        await editor.read()
    await _request(regenerated, "rollback", revision=0)
    assert http._refused(direct())
    assert (await _publish(regenerated))["revision"] == 2
    assert direct().status_code == 200
    assert terms["seed"].plans[0].capabilities == [FEATURE]


def _purchase_runtime(terms, runtime, monkeypatch, *, initial_access):
    seed = terms["seed"].model_dump()
    seed["assignment_store"] = {"data_alias": "billing.subscriptions", "user_id_field": "user_id"}
    seed["plans"][1]["capabilities"] = [FEATURE] if initial_access else []
    terms["seed"] = SubscriptionsConfig.model_validate(seed)
    publisher = SimpleNamespace(
        preview=AsyncMock(return_value={"affected": 1}), sync=AsyncMock(return_value={"status": "synced"}),
    )
    editor = CustomerPlans(**terms, seller_id="seller", adapter=publisher)
    db = receipts._Database()
    monkeypatch.setattr(fulfillment, "get_mongo_client", lambda: {fulfillment._default_database_name(): db})
    monkeypatch.setattr(fulfillment, "collection_name_for_alias", lambda alias: alias)
    monkeypatch.setattr(billing, "_emit_billing_event", AsyncMock())
    monkeypatch.setattr(billing, "_audit_fulfillment", AsyncMock())
    monkeypatch.setenv("INTERNAL_API_KEY", "test")
    client = runtime.client()
    client.app.include_router(billing.router)
    client.app.state.subscriptions_config = terms["seed"]
    client.app.state.billing_fulfillment_command_store = fulfillment.BillingFulfillmentCommandStore(database=db)
    checker = ConfiguredEntitlementAdapter(
        config=terms["seed"], live=True, collection_resolver=lambda alias: db[alias],
    )
    executor = ModuleExecutor(entitlement_checker=checker)
    executor.register("reports", runtime.handler, action_method_map={"export_report": "export_report"})
    client.app.state.executor_registry.module_executor = executor

    def deliver(user, *, headers=None, **changes):
        payload = {
            "command_id": f"purchase-{user}", "app_id": http.APP_ID, "user_id": user, "plan_id": "team",
            "subject_revision": 1, "event_type": "subscription_activated", "source": "mozaikspay", **changes,
        }
        response = client.post("/api/billing/fulfillment/apply", json=payload,
                               headers=headers or {"x-internal-" + "api-key": "test"})
        if response.status_code == 409:
            return "conflict"
        assert response.status_code == 200, response.text
        result = response.json()
        if not result["success"]:
            assert result["applied"] == 0 and result["effects"][0]["status"] == "rejected"
            return result["effects"][0]["reason"]
        return result["status"]

    def access(user):
        response = http._export(client, runtime.token(user))
        assert response.status_code == 200 or http._refused(response)
        return response.status_code == 200

    return editor, deliver, access


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_access", [False, True])
async def test_paid_revision_pins_the_purchased_features_for_a_reused_plan_id(
    terms, runtime, monkeypatch, initial_access,
):
    editor, deliver, access = _purchase_runtime(terms, runtime, monkeypatch, initial_access=initial_access)
    plans = (await editor.read())["live"]
    original = plans[1]["capabilities"]
    assert deliver("prior", granted_capabilities=original) == "applied"
    plans[1]["capabilities"] = purchased = [] if initial_access else [FEATURE]
    await _request(editor, "save", plans=plans)
    assert (await _publish(editor))["revision"] == 1
    assert deliver("new", granted_capabilities=purchased) == "applied"
    assert deliver("new", granted_capabilities=purchased) == "replayed"
    assert access("new") is not initial_access
    assert access("prior") is initial_access
    assert deliver("omitted-grants") == "applied"
    assert deliver("omitted-grants", granted_capabilities=[]) == "conflict"
    assert access("omitted-grants") is initial_access
    assert deliver("admin-issued", headers=runtime.token("operator", roles=["admin"]),
                   granted_capabilities=purchased) == "applied"
    assert access("admin-issued") is initial_access
    assert deliver("invalid", granted_capabilities=["feature.module.reports.missing"]) == "invalid_subscription_features"
    assert deliver("protected", granted_capabilities=["admin.manage"]) == "invalid_subscription_features"
    assert deliver("other", app_id="other", granted_capabilities=purchased) == "wrong_subscription_app"
    assert deliver("other-default", app_id="other", event_type="subscription_updated") == "wrong_subscription_app"
    assert deliver("other-cancel", app_id="other", event_type="subscription_cancelled") == "wrong_subscription_app"
    assert terms["seed"].plans[1].capabilities == original


@pytest.mark.asyncio
async def test_added_plan_receipts_require_a_verified_purchase_and_only_editable_features(
    terms, runtime, monkeypatch,
):
    editor, deliver, access = _purchase_runtime(terms, runtime, monkeypatch, initial_access=True)
    plans = (await editor.read())["live"]
    plans[0]["capabilities"] = []
    plans.append({**plans[1], "plan_id": "annual", "label": "Annual",
                  "price": {"amount_cents": 6000, "interval": "year"}})
    await _request(editor, "save", plans=plans)
    assert (await _publish(editor))["revision"] == 1
    purchase = {"plan_id": "annual", "granted_capabilities": [FEATURE]}
    assert deliver("buyer", **purchase) == "applied"
    assert access("buyer")
    assert deliver("buyer", **purchase) == "replayed"
    assert deliver("no-features", plan_id="annual", granted_capabilities=[]) == "applied"
    assert not access("no-features")
    assert deliver("missing", plan_id="annual", plan_label="Annual") == "unknown_plan"
    admin = runtime.token("operator", roles=["admin"])
    assert deliver("admin-issued", headers=admin, **purchase) == "unknown_plan"
    assert deliver("manual", headers=admin, source="manual", **purchase) == "unknown_plan"
    assert deliver("unversioned", subject_revision=None, **purchase) == "unknown_plan"
    assert deliver("other", app_id="other", **purchase) == "wrong_subscription_app"
    assert deliver("protected", plan_id="annual", granted_capabilities=["admin.manage"]) == "invalid_subscription_features"
    assert deliver("tokens", token_allowances=[{"amount": 1}], **purchase) == "invalid_subscription_features"
    assert deliver("limits", usage_limits=[{"meter_id": "reports"}], **purchase) == "invalid_subscription_features"
    assert deliver("bad-id", plan_id="!", granted_capabilities=[FEATURE]) == "invalid_subscription_features"
    assert deliver("active-cancel", headers=admin, event_type="subscription_cancelled",
                   status="active", **purchase) == "invalid_subscription_status"
    assert deliver("cancel", plan_id="annual", event_type="subscription_cancelled") == "applied"
    for user in ("missing", "admin-issued", "manual", "unversioned", "other", "protected", "tokens", "limits"):
        assert not access(user)


@pytest.mark.asyncio
async def test_pending_sync_preserves_active_terms_and_references_until_retry(terms):
    impact = {"affected": 2, "recipients": [{"label": "A"}, {"label": "B"}]}
    publisher = SimpleNamespace(preview=AsyncMock(return_value=impact), sync=AsyncMock(side_effect=[
        {"status": "pending", "references": {"item": "provisioned"}},
        {"status": "synced", "references": {"item": "current"}},
    ]))
    editor = CustomerPlans(**terms, seller_id="seller", adapter=publisher)
    plans = (await editor.read())["live"]
    plans[1]["price"]["amount_cents"] = 1499
    await _request(editor, "save", plans=plans)
    preview = (await _request(editor, "preview", transition=True))["preview"]
    with pytest.raises(ValueError, match="confirm"):
        await _request(editor, "publish", preview_id=preview["preview_id"])
    pending = await _request(editor, "publish", preview_id=preview["preview_id"], confirm_transition=True)
    assert pending["sync"]["status"] == "pending" and "references" not in pending
    assert pending["live"][1]["price"]["amount_cents"] == 900
    row = await catalog.active_catalog_row(http.APP_ID)
    assert row["references"] == {} and "draft" not in row
    with pytest.raises(RuntimeError, match="Reconcile"):
        await _request(editor, "discard")
    with pytest.raises(RuntimeError, match="Reconcile"):
        await _request(editor, "preview")
    published = await _request(editor, "publish", preview_id=preview["preview_id"], confirm_transition=True)
    assert published["revision"] == 1 and published["live"] == plans
    first, retry = publisher.sync.await_args_list
    assert first.kwargs["idempotency_key"] == retry.kwargs["idempotency_key"]
    assert retry.kwargs["scope"]["references"] == {"item": "provisioned"}
    assert (await catalog.active_catalog_row(http.APP_ID))["references"] == {"item": "current"}
    with pytest.raises(RuntimeError):
        await editor.apply("owner", {"action": "publish", "version": pending["version"], "preview_id": preview["preview_id"]})
    assert publisher.sync.await_count == 2


@pytest.mark.asyncio
async def test_failed_publish_repreview_drops_staged_references_and_requires_new_approval(terms):
    publisher = SimpleNamespace(preview=AsyncMock(return_value={"affected": 1}), sync=AsyncMock(side_effect=[
        {"status": "synced", "references": {"catalog_version": "first"}},
        {"status": "failed", "references": {"catalog_version": "unused"}},
        {"status": "synced", "references": {"catalog_version": "second"}},
    ]))
    editor = CustomerPlans(**terms, seller_id="seller", adapter=publisher)
    plans = (await editor.read())["live"]
    plans[1]["price"]["amount_cents"] = 1000
    await _request(editor, "save", plans=plans)
    assert (await _publish(editor))["revision"] == 1
    previous = await catalog.active_catalog_row(http.APP_ID)
    plans[1]["price"]["amount_cents"] = 2000
    await _request(editor, "save", plans=plans)
    failed = await _publish(editor)
    old = failed["preview"]["preview_id"]
    assert failed["sync"]["status"] == "failed"
    assert await catalog.active_catalog_row(http.APP_ID) == previous
    with pytest.raises(RuntimeError, match="Reconcile"):
        await _request(editor, "save", plans=plans)
    publisher.preview.return_value = {"affected": 2}
    refreshed = await _request(editor, "preview")
    assert publisher.preview.await_args.kwargs["scope"]["references"] == {"catalog_version": "first"}
    assert refreshed["sync"]["status"] == "ready" and refreshed["draft"] == plans
    assert refreshed["preview"]["affected"] == 2 and refreshed["preview"]["preview_id"] != old
    assert await catalog.active_catalog_row(http.APP_ID) == previous
    with pytest.raises(RuntimeError, match="changed"):
        await editor.apply("owner", {"action": "discard", "version": failed["version"]})
    with pytest.raises(RuntimeError, match="Review"):
        await _request(editor, "publish", preview_id=old)
    result = await _request(editor, "publish", preview_id=refreshed["preview"]["preview_id"])
    assert result["revision"] == 2 and result["live"] == plans and publisher.sync.await_count == 3
    assert (await catalog.active_catalog_row(http.APP_ID))["references"] == {"catalog_version": "second"}


@pytest.mark.asyncio
async def test_failed_publish_discard_after_compatible_regeneration_never_activates_staged_terms(terms):
    publisher = SimpleNamespace(preview=AsyncMock(return_value={"affected": 0}),
                                sync=AsyncMock(side_effect=RuntimeError("provider failure")))
    editor = CustomerPlans(**terms, seller_id="seller", adapter=publisher)
    plans = (await editor.read())["live"]
    plans[1]["price"]["amount_cents"] = 1300
    await _request(editor, "save", plans=plans)
    failed = await _publish(editor)
    assert failed["sync"]["status"] == "failed"
    rebuilt = CustomerPlans(**{**terms, "build_id": "next"}, seller_id="seller", adapter=publisher)
    saved = await rebuilt.read()
    assert saved["draft"] == plans and saved["preview"] is None
    with pytest.raises(RuntimeError, match="no longer current"):
        await editor.read()
    result = await _request(rebuilt, "discard")
    assert result["revision"] == 0 and result["sync"]["status"] == "ready"
    assert not result["draft"] and not result["history"] and result["live"][1]["price"]["amount_cents"] == 900
    assert publisher.sync.await_count == 1


@pytest.mark.asyncio
async def test_add_retire_invalid_features_orphan_and_draft_discard(terms):
    editor = CustomerPlans(**terms)
    plans = (await editor.read())["live"]
    with pytest.raises(ValueError, match="default"):
        await _request(editor, "save", plans=plans[1:])
    with pytest.raises(ValueError, match="feature"):
        await _request(editor, "save", plans=[{**plans[0], "capabilities": []}])
    with pytest.raises(ValueError, match="feature"):
        await _request(editor, "save", plans=[*plans, {**plans[1], "plan_id": "invented", "capabilities": ["billing.manage"]}])
    replacement = {**plans[1], "plan_id": "annual", "label": "Annual", "price": {"amount_cents": 6000, "interval": "year"}}
    await _request(editor, "save", plans=[plans[0], replacement], replacements={"team": "annual"})
    assert (await _request(editor, "discard"))["live"] == plans
    await _request(editor, "save", plans=[plans[0], replacement], replacements={"team": "annual"})
    published = await _publish(editor)
    assert [item["plan_id"] for item in published["live"]] == ["free", "annual"]
    with pytest.raises(ValueError, match="Retired"):
        await _request(editor, "save", plans=plans)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["capabilities", "usage_limits", "token_allowances"])
async def test_replacement_build_cannot_move_protected_terms_to_a_different_plan(terms, field):
    seed = terms["seed"].model_dump(mode="json")
    value = {"capabilities": "reports.admin", "usage_limits": {"meter_id": "reports", "monthly_limit": 10},
             "token_allowances": {"amount": 10}}[field]
    seed["plans"][1][field].append(value)
    if field == "capabilities":
        # Retiring Team would still leave the grant on Free. Its union
        # alone must not make the protected assignment editable.
        seed["plans"][0][field].append(value)
    terms["seed"] = SubscriptionsConfig.model_validate(seed)
    editor = CustomerPlans(**terms)
    plans = (await editor.read())["live"]
    with pytest.raises(ValueError, match="protected"):
        await _request(editor, "save", plans=plans[:1])
    removed = seed["plans"][1][field].pop()
    if field != "capabilities":
        seed["plans"][0][field].append(removed)
    replacement = SubscriptionsConfig.model_validate(seed)
    with pytest.raises(RuntimeError, match="inventory"):
        await CustomerPlans(**{**terms, "seed": replacement, "build_id": "new"}).read()
    with pytest.raises(RuntimeError, match="inventory"):
        await live_catalog_snapshot(terms["app_id"], replacement)
    assert (await editor.read())["live"] == plans


@pytest.mark.asyncio
async def test_new_subscription_requires_a_visible_pricing_tab(terms):
    seed = terms["seed"].model_dump(mode="json")
    seed["pricing_catalog"] = {"groups": [{"group_id": "extras", "label": "Extras", "kind": "add_on"}]}
    terms["seed"] = SubscriptionsConfig.model_validate(seed)
    editor = CustomerPlans(**terms)
    plans = (await editor.read())["live"]
    with pytest.raises(ValueError, match="pricing group"):
        await _request(editor, "save", plans=[*plans, {**plans[1], "plan_id": "annual", "label": "Annual"}])
    assert (await editor.read())["draft"] is None


@pytest.mark.asyncio
async def test_new_paid_plan_uses_subscription_tab_when_add_ons_are_the_default(terms):
    seed = terms["seed"].model_dump(mode="json")
    seed["pricing_catalog"] = {"default_group_id": "extras", "groups": [
        {"group_id": "extras", "label": "Extras", "kind": "add_on"},
        {"group_id": "subscriptions", "label": "Subscriptions", "plan_ids": ["free", "team"]},
    ]}
    terms["seed"] = SubscriptionsConfig.model_validate(seed)
    editor = CustomerPlans(**terms)
    plans = (await editor.read())["live"]
    await _request(editor, "save", plans=[*plans, {**plans[1], "plan_id": "annual", "label": "Annual"}])
    await _publish(editor)
    config, revision = await live_catalog_snapshot(terms["app_id"], terms["seed"])
    assert revision == 1
    extras, subscriptions = config.pricing_catalog.groups
    assert extras.plan_ids == []
    assert subscriptions.plan_ids == ["free", "team", "annual"]


def test_subscriber_proof_requires_bound_or_host_verified_membership(runtime, tmp_path, monkeypatch):
    app = copytree(TEMPLATES, tmp_path / "app")
    monkeypatch.setenv("PLATFORM_PATH", str(app))
    monkeypatch.syspath_prepend(str(app))
    billing = ModuleLoader(str(app)).load("billing_portal")
    provider = AsyncMock(return_value={"success": True, "reviews": []})
    monkeypatch.setattr(billing.handler._service, "_mozaikspay_client", SimpleNamespace(subscription_review=provider))
    access = {"permissions": ["billing_portal.read", "billing_portal.manage"]}
    runtime.hooks.register_bundle({"module_scope_resolver": lambda **_: access}, source="test")
    client = runtime.client()
    client.app.state.module_action_surfaces[billing.name] = billing.action_api_surface_map
    client.app.state.executor_registry.module_executor.register(
        billing.name, billing.handler, action_method_map=billing.action_method_map,
        action_permissions=billing.action_permissions_map, action_schemas=billing.action_schemas_map,
    )
    url = "/api/modules/billing_portal/"
    review = url + "review_subscription_change"
    decision = url + "decide_subscription_change"
    choice = {"action": "cancel", "review_id": "a" * 64, "version": 2}
    scope = {"tenant_id": "tenant", "workspace_id": "workspace"}
    unbound = runtime.token("subscriber")
    for requested in ({"tenant_id": "tenant"}, {"workspace_id": "workspace"}, scope):
        for path, params in ((review, {}), (decision, choice)):
            response = client.post(path, headers=unbound, json={"context": requested, "params": params})
            assert response.json() == {"success": False, "reviews": []}
            provider.assert_not_awaited()
    member = runtime.token("subscriber", tenant="tenant", workspace="workspace")
    assert client.post(review, headers=member, json={}).json()["success"]
    provider.assert_awaited_once_with(review_id=None, user_id="subscriber", **scope)
    provider.reset_mock()
    access.update(verified_tenant_id="tenant", verified_workspace_id="workspace")
    assert client.post(review, headers=unbound, params=scope, json={}).json()["success"]
    provider.assert_awaited_once_with(review_id=None, user_id="subscriber", **scope)


def test_signed_billing_decisions_require_post_even_with_complete_query(runtime, tmp_path, monkeypatch):
    app = copytree(TEMPLATES, tmp_path / "app")
    monkeypatch.setenv("PLATFORM_PATH", str(app))
    monkeypatch.syspath_prepend(str(app))
    billing = ModuleLoader(str(app)).load("billing_portal")
    decision = AsyncMock(return_value={"success": True, "reviews": []})
    monkeypatch.setattr(billing.handler._service, "decide_subscription_change", decision)
    runtime.hooks.register_bundle({
        "module_scope_resolver": lambda **_: {"permissions": ["billing_portal.manage"]},
    }, source="test")
    client = runtime.client()
    client.app.state.module_action_surfaces[billing.name] = billing.action_api_surface_map
    client.app.state.executor_registry.module_executor.register(
        billing.name, billing.handler, action_method_map=billing.action_method_map,
        action_permissions=billing.action_permissions_map, action_schemas=billing.action_schemas_map,
    )
    headers = runtime.token("subscriber")
    url = "/api/modules/billing_portal/decide_subscription_change"
    for action in ("consent", "switch", "cancel"):
        payload = {"review_id": "a" * 64, "version": 2, "action": action}
        if action == "switch":
            payload["plan_id"] = "team"
        blocked = client.get(url, params=payload, headers=headers)
        assert blocked.status_code == 405 and blocked.headers["allow"] == "POST"
        decision.assert_not_awaited()
        assert client.post(url, json=payload, headers=headers).status_code == 200
        decision.assert_awaited_once()
        assert decision.await_args.kwargs == payload
        decision.reset_mock()


@pytest.mark.asyncio
async def test_generated_billing_portal_runtime_live_pricing_and_checkout_guard(terms, tmp_path, monkeypatch):
    app = copytree(TEMPLATES, tmp_path / "app")
    (app / "config").mkdir()
    (app / "config" / "subscriptions.yaml").write_text(yaml.safe_dump(terms["seed"].model_dump()), encoding="utf-8")
    monkeypatch.setenv("PLATFORM_PATH", str(app))
    monkeypatch.syspath_prepend(str(app))
    billing = ModuleLoader(str(app)).load("billing_portal")
    service = billing.handler._service
    client = service._client.__globals__["MozaiksPayClient"]
    remote = AsyncMock(return_value=None)
    monkeypatch.setattr(client, "subscription_catalog", remote)
    checkout = AsyncMock(return_value={"success": True, "checkout_url": "https://test.invalid/pay"})
    monkeypatch.setattr(client, "create_subscription_checkout_session", checkout)
    ctx = SimpleNamespace(app_id=http.APP_ID, user_id="member")
    args = dict(plan_id="team", success_url="https://test.invalid/ok", cancel_url="https://test.invalid/back")
    assert (await billing.handler.list_plans(ctx))["revision"] == 0
    editor = CustomerPlans(**terms)
    plans = (await editor.read())["live"]
    plans[1]["price"]["amount_cents"] = 1300
    await _request(editor, "save", plans=plans)
    await _publish(editor)
    current = await billing.handler.list_plans(ctx)
    assert current["revision"] == 1 and current["plans"][1]["price"]["amount_cents"] == 1300
    for revision in (None, 0, True):
        assert (await billing.handler.start_subscription_checkout(ctx, revision=revision, **args))["error_code"] == "CATALOG_CHANGED"
    checkout.assert_not_awaited()
    await billing.handler.start_subscription_checkout(ctx, revision=1, **args)
    assert checkout.await_args.kwargs["revision"] == 1
    remote.return_value = dict(success=True, app_id="wrong", revision=1, live=terms["seed"].model_dump())
    with pytest.raises(RuntimeError, match="match this app"):
        await billing.handler.list_plans(ctx)
    remote.return_value["app_id"] = http.APP_ID
    remote.return_value["revision"] = 2
    assert (await billing.handler.list_plans(ctx))["revision"] == 2


@pytest.mark.asyncio
async def test_subscription_designer_saves_same_owner_draft_without_build_or_publish(terms, selected, monkeypatch):
    from factory_app.workflows._shared import customer_plans_chat as chat
    from factory_app.workflows._shared.subscription_revision import subscription_revision_prompt
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as tool,
    )
    from mozaiksai.core.session.build_binding import RunBuildBinding

    selected.bundle.lifecycle_status = chat.ArtifactLifecycleStatus.CURRENT
    seed = SubscriptionsConfig.model_validate(selected.catalog)
    editor = CustomerPlans(app_id="notes", owner_user_id="owner", workspace_id=None, build_id=selected.bundle.id, seed=seed)
    plans = (await editor.read())["live"]
    plans[1]["label"] = "Team"
    await _request(editor, "save", plans=plans)
    registry = AsyncMock()
    baseline = await revisions.capture(selected)
    registry.resolve_build_binding.return_value = RunBuildBinding.model_validate(baseline["app_binding"])
    monkeypatch.setattr(chat, "AppRegistryService", lambda: registry)
    monkeypatch.setattr(chat, "get_artifact_store", lambda: selected.store)
    monkeypatch.setattr(chat, "get_platform_hooks", lambda: SimpleNamespace(call_chat_prereqs=AsyncMock(return_value=(True, ""))))
    launch = AsyncMock()
    monkeypatch.setattr(chat, "create_routed_chat_session", launch)
    result = await chat.open_subscription_chat(
        editor, chat_app_id="factory", build_registry_id="notes-reg", request="Raise Team to $25.", expected_version=1,
        artifact_store=selected.store,
    )
    assert result["workflow_id"] == "SubscriptionContractDesigner" and not launch.await_args.kwargs.get("journey_id")
    assert result["chat_id"] == (await editor.read())["chat_id"]
    context = revisions.context_for(baseline)
    context.set("workflow_sequence", None)
    context.set("chat_id", result["chat_id"])
    context.set("run_build_binding", baseline["app_binding"])
    for key, value in launch.await_args.kwargs["context_variables"].items():
        context.set(key, value)
    prompt = subscription_revision_prompt(context)
    assert '"label": "Team"' in prompt and '"label": "Pro"' in prompt
    proposal = deepcopy(selected.contract.commit_metadata.metadata["summary_payload"])
    plans[1]["price"]["amount_cents"] = 2500
    proposal["subscription_config_file"]["plans"] = plans
    context.set("structured_output", proposal)
    monkeypatch.setattr(tool, "normalize_subscription_contract", lambda output, design: deepcopy(output))
    monkeypatch.setattr(tool, "validate_module_contract_updates", lambda *args: None)
    review = AsyncMock(return_value={"action": "confirm", "approved": True})
    monkeypatch.setattr(tool, "use_ui_tool", review)
    persist = AsyncMock()
    monkeypatch.setattr(tool, "persist_summary_artifact", persist)
    response = await tool.save_subscription_contract(context)
    assert response["success"] is True, response
    assert review.await_args.args[1]["customer_plans_draft"] is True
    persist.assert_not_awaited()
    state = await editor.read()
    assert state["draft"] == plans and state["live"][1]["label"] == "Pro" and not state["chat_id"]
    stale = await tool.save_subscription_contract(context)
    assert not stale["success"] and stale["review_status"] == "blocked"
    assert (await _publish(editor))["revision"] == 1


@pytest.mark.asyncio
async def test_pinned_empty_snapshot_and_unrelated_app_never_inherit_live_grants(terms):
    config = terms["seed"].model_dump()
    config["assignment_store"] = {"data_alias": "billing.subscriptions"}
    assignments = SimpleNamespace(find_one=AsyncMock(return_value={
        "status": "active", "plan_id": "team", "plan_snapshot": {"granted_capabilities": []},
    }))
    adapter = ConfiguredEntitlementAdapter(
        config=SubscriptionsConfig.model_validate(config), live=True, collection_resolver=lambda _: assignments,
    )
    assert not (await adapter.check(FEATURE, app_id=http.APP_ID, user_id="reader")).granted
    source = AsyncMock(return_value={"success": True, "app_id": "other", "revision": 0, "live": None})
    with pytest.raises(RuntimeError):
        await live_catalog_snapshot(http.APP_ID, terms["seed"], source=source)
