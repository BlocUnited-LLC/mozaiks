"""The MozaiksPay pack's profile billing page: the signed-in customer's own plan only."""

from __future__ import annotations

from pathlib import Path
from shutil import copytree
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml
from jsonschema import validate

from mozaiksai.core.runtime.app import live_catalog
from mozaiksai.core.runtime.app.module_loader import ModuleLoader, ModuleProfileManifest
from mozaiksai.core.runtime.app.page_schema import PageSchemaValidationError, validate_page_schema
from tests.test_build_context_mozaikspay_pack import TEMPLATES

APP_ID = "app-1"
SUBSCRIPTIONS = {
    "schema_version": "mozaiks.subscriptions.v1",
    "label": "Reports",
    "default_plan_id": "free",
    "assignment_store": {"data_alias": "billing.subscriptions", "user_id_field": "user_id"},
    "token_wallets": [{"wallet_id": "ai_tokens", "label": "AI usage", "unit": "tokens"}],
    "plans": [
        {"plan_id": "free", "label": "Free", "capabilities": []},
        {
            "plan_id": "pro", "label": "Pro", "capabilities": [],
            "price": {"amount_cents": 1900, "currency": "usd", "interval": "month"},
            "token_allowances": [{"wallet_id": "ai_tokens", "amount": 500000, "cadence": "monthly", "label": "AI usage"}],
        },
        {
            "plan_id": "starter", "label": "Starter", "capabilities": [],
            "price": {"amount_cents": 900, "currency": "usd", "interval": "month"},
        },
    ],
}


class _Assignments:
    """Mongo find_one semantics: a None query value matches a missing or null field."""

    def __init__(self, *rows: dict[str, Any], broken: bool = False) -> None:
        self.rows, self.broken, self.queries = list(rows), broken, []

    async def find_one(self, query: dict[str, Any], projection: Any = None) -> dict[str, Any] | None:
        self.queries.append(query)
        if self.broken:
            raise ConnectionError("store down")
        for row in self.rows:
            if all(row.get(key) == value for key, value in query.items()):
                return dict(row)
        return None


def _row(user: str, plan: str, status: str = "active", **extra: Any) -> dict[str, Any]:
    return {"app_id": APP_ID, "tenant_id": None, "user_id": user, "plan_id": plan, "status": status,
            "expires_at": "2099-01-31T12:00:00+00:00", **extra}


def _ctx(user: str | None, *, principal_user: str | None = None, source: str = "authenticated") -> Any:
    principal = SimpleNamespace(source=source, user_id=principal_user or user, tenant_id=None, workspace_id=None)
    return SimpleNamespace(app_id=APP_ID, user_id=user, tenant_id=None, workspace_id=None,
                           persistence=SimpleNamespace(principal=principal))


@pytest.fixture
def billing(tmp_path, monkeypatch):
    app = copytree(TEMPLATES, tmp_path / "app")
    (app / "config").mkdir()
    (app / "config" / "subscriptions.yaml").write_text(yaml.safe_dump(SUBSCRIPTIONS), encoding="utf-8")
    monkeypatch.setenv("PLATFORM_PATH", str(app))
    monkeypatch.chdir(app)
    monkeypatch.syspath_prepend(str(app))
    monkeypatch.setattr(live_catalog, "_collection", lambda: SimpleNamespace(find_one=AsyncMock(return_value=None)))
    module = ModuleLoader(str(app)).load("billing_portal")
    client = module.handler._service._client.__globals__["MozaiksPayClient"]
    monkeypatch.setattr(client, "subscription_catalog", AsyncMock(return_value=None))
    return module


def _bind(module: Any, store: _Assignments) -> None:
    module.handler._service._assignment_collection = store


async def test_each_customer_reads_only_their_own_plan(billing):
    store = _Assignments(
        _row("alice", "pro", plan_snapshot={"price": SUBSCRIPTIONS["plans"][1]["price"]},
             billing_fulfillment={"metadata": {"cancel_at_period_end": True}}),
        _row("bob", "pro", status="past_due"),
    )
    _bind(billing, store)
    alice = await billing.handler.get_my_subscription(_ctx("alice"))
    assert alice == {
        "success": True, "on_free_plan": False, "plan_id": "pro", "name": "Pro", "price_display": "USD 19.00/month",
        "status": "active", "current_period_end": "2099-01-31T12:00:00+00:00", "cancel_at_period_end": True,
        "scheduled_change": None,
        "allowances": [{"wallet_id": "ai_tokens", "label": "AI usage", "unit": "tokens", "amount": 500000, "cadence": "monthly"}],
    }
    bob = await billing.handler.get_my_subscription(_ctx("bob"))
    assert (bob["status"], bob["cancel_at_period_end"]) == ("past_due", None)
    # Every store query is bound to the caller; no query reaches another user's row.
    assert {query.get("user_id") for query in store.queries} <= {"alice", "bob", None}
    carol = await billing.handler.get_my_subscription(_ctx("carol"))
    assert (carol["on_free_plan"], carol["status"], carol["plan_id"], carol["name"]) == (True, "free", "free", "Free")


async def test_the_action_takes_no_subject_and_refuses_unbound_callers(billing):
    store = _Assignments(_row("alice", "pro"))
    _bind(billing, store)
    schemas = billing.action_schemas_map["get_my_subscription"]
    schema = schemas.get("input_schema") or schemas.get("input")
    assert schema == {"type": "object", "additionalProperties": False, "properties": {}}
    # A context claiming alice whose authenticated principal is bob, or an unauthenticated one, is refused.
    for ctx in (_ctx("alice", principal_user="bob"), _ctx("alice", source="anonymous"), _ctx(None)):
        assert await billing.handler.get_my_subscription(ctx) == {"success": False, "error_code": "SIGN_IN_REQUIRED"}
    assert store.queries == []


async def test_scheduled_changes_expiry_and_store_failures_are_honest(billing):
    _bind(billing, _Assignments(_row("alice", "pro", billing_fulfillment={"metadata": {
        "scheduled_plan_id": "starter", "scheduled_change_at": "2099-01-31T12:00:00Z"}})))
    scheduled = await billing.handler.get_my_subscription(_ctx("alice"))
    assert scheduled["scheduled_change"] == {"plan_id": "starter", "name": "Starter", "effective_at": "2099-01-31T12:00:00Z"}
    assert scheduled["cancel_at_period_end"] is None  # Unknown, never claimed as renewing.

    _bind(billing, _Assignments(_row("alice", "pro", expires_at="2001-01-01T00:00:00+00:00")))
    assert (await billing.handler.get_my_subscription(_ctx("alice")))["status"] == "free"

    _bind(billing, _Assignments(broken=True))
    assert await billing.handler.get_my_subscription(_ctx("alice")) == {"success": False, "error_code": "SUBSCRIPTION_UNAVAILABLE"}


async def test_a_retired_offer_shows_the_subscriber_their_own_recorded_terms(billing):
    snapshot = {
        "plan_id": "retired_pro", "label": "Retired Pro", "granted_capabilities": [],
        "token_allowances": [{"wallet_id": "ai_tokens", "amount": 750000, "cadence": "monthly", "label": "AI usage"}],
        "usage_limits": [], "source": "mozaikspay", "captured_at": "2026-01-01T00:00:00+00:00",
    }
    _bind(billing, _Assignments(
        _row("alice", "retired_pro", plan_snapshot=snapshot),
        # Still offered, but this subscriber's recorded name and allowance win over today's offer.
        _row("bob", "pro", plan_snapshot={**snapshot, "plan_id": "pro", "label": "Pro (2026 terms)"}),
    ))
    alice = await billing.handler.get_my_subscription(_ctx("alice"))
    assert (alice["on_free_plan"], alice["plan_id"], alice["name"], alice["price_display"]) == (
        False, "retired_pro", "Retired Pro", None,
    )
    assert alice["allowances"] == [
        {"wallet_id": "ai_tokens", "label": "AI usage", "unit": "tokens", "amount": 750000, "cadence": "monthly"},
    ]
    bob = await billing.handler.get_my_subscription(_ctx("bob"))
    assert (bob["name"], bob["price_display"], bob["allowances"][0]["amount"]) == (
        "Pro (2026 terms)", None, 750000,
    )


async def test_repricing_does_not_change_or_invent_a_subscribers_rate(billing):
    original_price = SUBSCRIPTIONS["plans"][1]["price"]
    _bind(billing, _Assignments(
        _row("alice", "pro", plan_snapshot={"plan_id": "pro", "price": original_price}),
        _row("bob", "pro"),
    ))
    path = Path("config/subscriptions.yaml")
    catalog = yaml.safe_load(path.read_text(encoding="utf-8"))
    catalog["plans"][1]["price"]["amount_cents"] = 2900
    path.write_text(yaml.safe_dump(catalog), encoding="utf-8")
    offered = await billing.handler.list_plans(_ctx("alice"))
    assert offered["plans"][1]["price_display"] == "USD 29.00/month"
    assert (await billing.handler.get_my_subscription(_ctx("alice")))["price_display"] == "USD 19.00/month"
    assert (await billing.handler.get_my_subscription(_ctx("bob")))["price_display"] is None


@pytest.mark.parametrize(("status", "active", "expired", "expected", "reason"), [
    ("pending", None, False, "pro", "activat"),
    ("pending", ["active"], False, "free", "activat"),
    ("pending", None, True, "free", None),
    ("past_due", None, False, "free", "payment"),
    ("past_due", None, True, "free", None),
    ("cancelled", ["cancelled"], False, "pro", None),
    ("cancelled", ["cancelled"], True, "free", None),
    ("approved", ["APPROVED"], False, "pro", None),
    ("approved", ["approved"], True, "free", None),
    ("active", ["approved"], False, "free", None),
])
async def test_pricing_respects_assignment_policy_and_expiry(billing, status, active, expired, expected, reason):
    if active:
        path = Path("config/subscriptions.yaml")
        catalog = yaml.safe_load(path.read_text(encoding="utf-8"))
        catalog["assignment_store"]["active_statuses"] = active
        path.write_text(yaml.safe_dump(catalog), encoding="utf-8")
    row = _row("alice", "pro", status=status)
    if expired:
        row["expires_at"] = "2001-01-01T00:00:00+00:00"
    _bind(billing, _Assignments(row))
    listing = await billing.handler.list_plans(_ctx("alice"))
    validate(listing, billing.action_schemas_map["list_plans"]["output"])
    assert listing["current_plan_id"] == expected
    if expected == "pro":
        assert (await billing.handler.get_my_subscription(_ctx("alice")))["plan_id"] == expected
    pro = next(plan for plan in listing["plans"] if plan["plan_id"] == "pro")
    if reason:
        assert pro["disabled"] is True and reason in pro["disabled_reason"].lower()
    else:
        assert not pro.get("disabled_reason")
    if expired:
        assert (await billing.handler.get_my_subscription(_ctx("alice")))["status"] == "free"
        assert not pro.get("disabled")
    if status == "pending" and not expired:
        assert (await billing.handler.get_my_subscription(_ctx("alice")))["status"] == "pending"
        for ctx in (_ctx("alice", source="anonymous"), _ctx("bob")):
            assert not (await billing.handler.list_plans(ctx))["plans"][1].get("disabled")


async def test_checkout_refuses_the_free_plan_with_its_own_code(billing):
    ctx = _ctx("alice")
    urls = {"success_url": "https://app.test/billing", "cancel_url": "https://app.test/pricing"}
    assert (await billing.handler.start_subscription_checkout(ctx, plan_id="free", revision=0, **urls))["error_code"] == (
        "PLAN_NOT_CHECKOUTABLE"
    )
    assert (await billing.handler.start_subscription_checkout(ctx, plan_id="gold", revision=0, **urls))["error_code"] == (
        "PLAN_UNAVAILABLE"
    )


async def test_list_plans_marks_only_the_signed_in_customers_plan(billing):
    _bind(billing, _Assignments(_row("alice", "pro")))
    assert (await billing.handler.list_plans(_ctx("alice")))["current_plan_id"] == "pro"
    assert (await billing.handler.list_plans(_ctx("dave")))["current_plan_id"] == "free"
    anonymous = await billing.handler.list_plans(_ctx("alice", source="anonymous"))
    assert "current_plan_id" not in anonymous and anonymous["plans"]
    _bind(billing, _Assignments(broken=True))
    assert "current_plan_id" not in await billing.handler.list_plans(_ctx("alice"))


def test_profile_page_is_the_owner_only_plan_and_billing_page():
    manifest = ModuleProfileManifest.model_validate(
        yaml.safe_load((TEMPLATES / "modules/billing_portal/contracts/profile.yaml").read_text(encoding="utf-8"))
    )
    (page,) = manifest.pages
    assert (page.id, page.route, page.label, page.section, page.visibility) == (
        "billing", "billing", "Plan & billing", "settings", "owner_only",
    )
    assert (page.action, page.component) == ("get_my_subscription", "SubscriptionProfileTab")


def test_pricing_page_contract_carries_checkout_and_optional_copy():
    pricing = yaml.safe_load((TEMPLATES / "ui/pages/pricing.yaml").read_text(encoding="utf-8"))
    page = validate_page_schema(pricing, expected_name="Pricing")
    config = page.sections[0].config
    assert config["plan_action"]["href"] == "/api/modules/billing_portal/start_subscription_checkout"
    assert config["current_plan_key"] == "current_plan_id"

    section = pricing["sections"][0]
    section["config"].update(
        entry_line={"text": "Start free.", "action": {"label": "Start free", "href": "/signup"}},
        strip=["Cancel anytime"],
        faq=[{"question": "Can I change plans?", "answer": "Yes."}],
    )
    validate_page_schema(pricing, expected_name="Pricing")

    for bad in (
        {"entry_line": {"text": "x", "action": {"label": "Go", "href": "https://elsewhere.test/"}}},
        {"strip": ["a", "b", "c", "d", "e"]},
        {"compare": {"rows": []}},
        # Plans come from the endpoint here: compare copy belongs on the subscriptions.yaml group.
        {"compare": {"rows": [{"label": "Your own domain", "values": {"pro": True}}]}},
        {"faq": [{"question": "q"}]},
    ):
        broken = yaml.safe_load((TEMPLATES / "ui/pages/pricing.yaml").read_text(encoding="utf-8"))
        broken["sections"][0]["config"].update(bad)
        with pytest.raises(PageSchemaValidationError):
            validate_page_schema(broken, expected_name="Pricing")
