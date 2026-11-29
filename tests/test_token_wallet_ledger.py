from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pytest
from pymongo.errors import DuplicateKeyError

from mozaiksai.core.data.persistence.namespaces import RuntimeCollections
from mozaiksai.core.runtime.app.entitlements import ProductPlanSelection
from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig
from mozaiksai.core.tokens.guard import TokenUsageGuard
from mozaiksai.core.tokens.plan_resolution import resolve_v2_wallet_plans
from mozaiksai.core.tokens.wallet import TokenWalletLedger


class _Cursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self.docs = docs
        self.limit_value: int | None = None

    def sort(self, key: str, direction: int):
        reverse = direction < 0
        self.docs.sort(key=lambda item: item.get(key) or datetime.min.replace(tzinfo=UTC), reverse=reverse)
        return self

    def limit(self, value: int):
        self.limit_value = value
        return self

    async def to_list(self, *, length: int):
        limit = self.limit_value or length
        return [deepcopy(item) for item in self.docs[:limit]]


class _Collection:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}

    async def create_index(self, *args, **kwargs):
        return None

    @staticmethod
    def _value(doc: dict[str, Any], key: str) -> Any:
        value: Any = doc
        for part in key.split("."):
            if not isinstance(value, dict):
                return None
            value = value.get(part)
        return value

    def _matches(self, doc: dict[str, Any], query: dict[str, Any]) -> bool:
        for key, expected in query.items():
            actual = self._value(doc, key)
            if isinstance(expected, dict):
                if "$ne" in expected:
                    denied = expected["$ne"]
                    if isinstance(actual, list):
                        if denied in actual:
                            return False
                    elif actual == denied:
                        return False
                if "$gte" in expected and not (actual is not None and actual >= expected["$gte"]):
                    return False
                if "$in" in expected and actual not in expected["$in"]:
                    return False
                continue
            if actual != expected:
                return False
        return True

    def _project(self, doc: dict[str, Any] | None, projection: dict[str, int] | None):
        if doc is None:
            return None
        value = deepcopy(doc)
        if projection and projection.get("_id") == 0:
            value.pop("_id", None)
        return value

    async def find_one(self, query: dict[str, Any], projection: dict[str, int] | None = None):
        for doc in self.docs.values():
            if self._matches(doc, query):
                return self._project(doc, projection)
        return None

    async def insert_one(self, doc: dict[str, Any]):
        key = doc["_id"]
        if key in self.docs:
            raise DuplicateKeyError("duplicate")
        self.docs[key] = deepcopy(doc)
        return None

    def _apply_update(self, doc: dict[str, Any], update: dict[str, Any], *, inserted: bool = False) -> dict[str, Any]:
        if inserted:
            for key, value in (update.get("$setOnInsert") or {}).items():
                doc[key] = deepcopy(value)
        for key, value in (update.get("$set") or {}).items():
            *parents, leaf = key.split(".")
            target = doc
            for parent in parents:
                target = target.setdefault(parent, {})
            target[leaf] = deepcopy(value)
        for key, value in (update.get("$inc") or {}).items():
            doc[key] = int(doc.get(key) or 0) + int(value)
        for key, value in (update.get("$addToSet") or {}).items():
            *parents, leaf = key.split(".")
            target = doc
            for parent in parents:
                target = target.setdefault(parent, {})
            values = target.setdefault(leaf, [])
            if value not in values:
                values.append(value)
        return doc

    async def delete_one(self, query: dict[str, Any]):
        for key, doc in list(self.docs.items()):
            if self._matches(doc, query):
                del self.docs[key]
                return None
        return None

    async def update_one(self, query: dict[str, Any], update: dict[str, Any], **kwargs):
        for doc in self.docs.values():
            if self._matches(doc, query):
                self._apply_update(doc, update)
                return None
        return None

    async def find_one_and_update(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
        *,
        upsert: bool = False,
        return_document=None,
    ):
        for doc in self.docs.values():
            if self._matches(doc, query):
                self._apply_update(doc, update)
                return deepcopy(doc)

        key = query.get("_id")
        if upsert and key and key not in self.docs:
            doc = {"_id": key}
            self._apply_update(doc, update, inserted=True)
            self.docs[key] = doc
            return deepcopy(doc)
        return None

    def find(self, query: dict[str, Any], projection: dict[str, int] | None = None):
        docs = [
            self._project(doc, projection) or {}
            for doc in self.docs.values()
            if self._matches(doc, query)
        ]
        return _Cursor(docs)


class _Database:
    def __init__(self) -> None:
        self.collections: dict[str, _Collection] = {}

    def __getitem__(self, name: str) -> _Collection:
        self.collections.setdefault(name, _Collection())
        return self.collections[name]


def _ledger() -> TokenWalletLedger:
    return TokenWalletLedger(database=_Database())


def _subscriptions_config() -> SubscriptionsConfig:
    return SubscriptionsConfig.model_validate(
        {
            "schema_version": "mozaiks.subscriptions.v1",
            "label": "SaaS",
            "default_plan_id": "pro",
            "token_wallets": [
                {
                    "wallet_id": "ai_tokens",
                    "label": "AI tokens",
                    "unit": "tokens",
                    "usage_meter_id": "ai_tokens",
                    "scope": "user",
                    "auto_debit_usage": True,
                }
            ],
            "plans": [
                {
                    "plan_id": "pro",
                    "label": "Pro",
                    "capabilities": ["ai.chat"],
                    "usage_limits": [
                        {
                            "meter_id": "ai_tokens",
                            "label": "AI tokens",
                            "unit": "tokens",
                            "monthly_limit": 1000,
                        }
                    ],
                    "token_allowances": [
                        {
                            "wallet_id": "ai_tokens",
                            "amount": 1000,
                            "cadence": "monthly",
                        }
                    ],
                }
            ],
        }
    )


def _v2_subscriptions_config(
    *, shared_wallet: bool = False, default_allowance: bool = False,
    nested_wallet: bool = False,
) -> SubscriptionsConfig:
    products = [
        {
            "product_id": "platform", "label": "Platform", "default_plan_id": "builder",
            "plans": [{"plan_id": "builder", "label": "Builder"}],
        },
        {
            "product_id": "ai", "label": "AI", "default_plan_id": "ai_starter",
            "plans": [
                {"plan_id": "ai_starter", "label": "Starter", "token_allowances": (
                    [{"wallet_id": "ai_tokens", "amount": 100, "cadence": "monthly"}]
                    if default_allowance else []
                )},
                {"plan_id": "ai_pro", "label": "AI Pro", "token_allowances": [
                    {"wallet_id": "ai_tokens", "amount": 500, "cadence": "monthly"}
                ]},
            ],
        },
    ]
    if shared_wallet:
        products.append({
            "product_id": "other", "label": "Other", "default_plan_id": "other_free",
            "plans": [
                {"plan_id": "other_free", "label": "Free"},
                {"plan_id": "other_paid", "label": "Paid", "token_allowances": [
                    {"wallet_id": "ai_tokens", "amount": 200, "cadence": "monthly"}
                ]},
            ],
        })
    wallet = {"wallet_id": "ai_tokens", "scope": "user"}
    if nested_wallet:
        products[1]["token_wallets"] = [wallet]
    return SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Multi-product SaaS",
        "default_product_id": "platform",
        "token_wallets": [] if nested_wallet else [wallet],
        "products": products,
    })


class _ProductPlans:
    def __init__(
        self, ai_plan_id: str | None = "ai_pro", snapshot_amount: int | None = None,
    ) -> None:
        self.ai_plan_id = ai_plan_id
        self.snapshot_amount = snapshot_amount
        self.requested_products: list[str | None] = []

    async def current_product_plan(self, **kwargs) -> ProductPlanSelection:
        product_id = kwargs.get("product_id")
        self.requested_products.append(product_id)
        if product_id != "ai":
            return ProductPlanSelection("platform", "builder", "default_plan")
        if self.ai_plan_id is None:
            return ProductPlanSelection("ai", None, "unavailable")
        if self.ai_plan_id == "ai_starter":
            return ProductPlanSelection("ai", "ai_starter", "default_plan")
        snapshot = (
            [{"wallet_id": "ai_tokens", "amount": self.snapshot_amount,
              "cadence": "monthly"}]
            if self.snapshot_amount is not None else None
        )
        return ProductPlanSelection(
            "ai", self.ai_plan_id, "active_assignment", snapshot
        )


@pytest.mark.asyncio
async def test_credit_is_idempotent_and_updates_balance_once() -> None:
    ledger = _ledger()

    first = await ledger.credit(
        app_id="app_1",
        user_id="user_1",
        amount=100,
        idempotency_key="payment:1",
    )
    second = await ledger.credit(
        app_id="app_1",
        user_id="user_1",
        amount=100,
        idempotency_key="payment:1",
    )

    assert first.status == "applied"
    assert second.status == "applied"
    assert second.balance["balance"] == 100
    assert second.balance["entry_count"] == 1


@pytest.mark.asyncio
async def test_idempotency_key_reuse_with_different_amount_is_rejected() -> None:
    ledger = _ledger()
    await ledger.credit(
        app_id="app_1",
        user_id="user_1",
        amount=100,
        idempotency_key="payment:1",
    )

    with pytest.raises(ValueError, match="idempotency_key was reused"):
        await ledger.credit(
            app_id="app_1",
            user_id="user_1",
            amount=200,
            idempotency_key="payment:1",
        )


@pytest.mark.asyncio
async def test_debit_rejects_when_balance_is_insufficient() -> None:
    ledger = _ledger()

    result = await ledger.debit(
        app_id="app_1",
        user_id="user_1",
        amount=50,
        idempotency_key="usage:1",
    )

    assert result.status == "rejected"
    assert result.entry["rejection_reason"] == "insufficient_balance"
    assert result.balance["balance"] == 0


@pytest.mark.asyncio
async def test_debit_spends_existing_balance_and_is_idempotent() -> None:
    ledger = _ledger()
    await ledger.credit(
        app_id="app_1",
        user_id="user_1",
        amount=100,
        idempotency_key="payment:1",
    )

    first = await ledger.debit(
        app_id="app_1",
        user_id="user_1",
        amount=40,
        idempotency_key="usage:1",
    )
    second = await ledger.debit(
        app_id="app_1",
        user_id="user_1",
        amount=40,
        idempotency_key="usage:1",
    )

    assert first.status == "applied"
    assert second.status == "applied"
    assert second.balance["balance"] == 60
    assert second.balance["total_spent"] == 40


@pytest.mark.asyncio
async def test_subscription_allowances_are_monthly_and_idempotent() -> None:
    ledger = _ledger()
    config = _subscriptions_config()

    await ledger.ensure_plan_allowances(
        config=config,
        app_id="app_1",
        user_id="user_1",
        period_start=datetime(2026, 6, 14, tzinfo=UTC),
    )
    await ledger.ensure_plan_allowances(
        config=config,
        app_id="app_1",
        user_id="user_1",
        period_start=datetime(2026, 6, 20, tzinfo=UTC),
    )

    balance = await ledger.query_balance(app_id="app_1", user_id="user_1")
    assert balance["balance"] == 1000
    assert balance["total_allocated"] == 1000
    assert balance["entry_count"] == 1


@pytest.mark.asyncio
async def test_subscription_allowances_can_use_assignment_snapshot() -> None:
    ledger = _ledger()
    config = _subscriptions_config()

    await ledger.ensure_plan_allowances(
        config=config,
        app_id="app_1",
        plan_id="operator_plus",
        plan_label="Operator Plus",
        token_allowances=[
            {
                "wallet_id": "ai_tokens",
                "amount": 2500,
                "cadence": "monthly",
                "label": "Operator catalog monthly AI tokens",
            }
        ],
        user_id="user_1",
        period_start=datetime(2026, 6, 14, tzinfo=UTC),
    )
    await ledger.ensure_plan_allowances(
        config=config,
        app_id="app_1",
        plan_id="operator_plus",
        plan_label="Operator Plus",
        token_allowances=[
            {
                "wallet_id": "ai_tokens",
                "amount": 2500,
                "cadence": "monthly",
                "label": "Operator catalog monthly AI tokens",
            }
        ],
        user_id="user_1",
        period_start=datetime(2026, 6, 20, tzinfo=UTC),
    )

    balance = await ledger.query_balance(app_id="app_1", user_id="user_1")
    assert balance["balance"] == 2500
    assert balance["total_allocated"] == 2500
    assert balance["entry_count"] == 1

    entries = await ledger.list_entries(app_id="app_1", user_id="user_1")
    assert entries[0]["reason"] == "Operator catalog monthly AI tokens"
    assert entries[0]["metadata"]["plan_id"] == "operator_plus"


@pytest.mark.asyncio
@pytest.mark.parametrize("billing_first", [True, False])
async def test_v2_paid_wallet_displays_ai_plan_without_runtime_grant(
    billing_first: bool,
) -> None:
    config = _v2_subscriptions_config()
    entitlements = _ProductPlans(snapshot_amount=350)
    selected = await resolve_v2_wallet_plans(
        config=config, entitlements=entitlements, app_id="app_1", user_id="user_1"
    )
    assert entitlements.requested_products == ["ai"]
    assert selected["ai_tokens"].product_id == "ai"
    assert selected["ai_tokens"].plan_id == "ai_pro"
    assert selected["ai_tokens"].grant_authority == "billing_fulfillment"
    assert selected["ai_tokens"].allowance_source == "assignment_snapshot"

    ledger = _ledger()

    async def billing_grant() -> None:
        await ledger.ensure_plan_allowances(
            config=config,
            app_id="app_1",
            plan_id="ai_pro",
            plan_label="AI Pro",
            token_allowances=[
                {"wallet_id": "ai_tokens", "amount": 350, "cadence": "monthly"}
            ],
            user_id="user_1",
        )

    if billing_first:
        await billing_grant()
    summary = await ledger.wallet_summaries_for_config(
        config=config,
        app_id="app_1",
        user_id="user_1",
        plan_id="builder",
        wallet_plans=selected,
        ensure_allowances=True,
    )
    if not billing_first:
        await billing_grant()

    wallet = summary["wallets"][0]
    assert summary["plan_id"] == "builder"  # Existing primary-plan field.
    assert wallet["product_id"] == "ai"
    assert wallet["plan_id"] == "ai_pro"
    assert wallet["plan_resolution"] == "resolved"
    assert wallet["plan_allowances"][0]["amount"] == 350
    assert wallet["grant_authority"] == "billing_fulfillment"
    assert wallet["allowance_source"] == "assignment_snapshot"
    assert wallet["balance"]["balance"] == (350 if billing_first else 0)
    balance = await ledger.query_balance(
        app_id="app_1", wallet_id="ai_tokens", user_id="user_1"
    )
    assert balance["balance"] == 350
    assert balance["entry_count"] == 1
    entries = await ledger.list_entries(
        app_id="app_1", wallet_id="ai_tokens", user_id="user_1"
    )
    assert entries[0]["metadata"]["plan_id"] == "ai_pro"
    assert "product_id" not in entries[0]["metadata"]  # Existing billing grant.


@pytest.mark.asyncio
@pytest.mark.parametrize("nested_wallet", [True, False])
async def test_v2_default_plan_allowance_sync_is_idempotent_and_has_product_provenance(
    nested_wallet: bool,
) -> None:
    config = _v2_subscriptions_config(
        default_allowance=True, nested_wallet=nested_wallet
    )
    assert config.token_wallet_by_id("ai_tokens") is not None
    selected = await resolve_v2_wallet_plans(
        config=config, entitlements=_ProductPlans("ai_starter"),
        app_id="app_1", user_id="user_1",
    )
    assert selected["ai_tokens"].grant_authority == "runtime_default"
    ledger = _ledger()
    for _ in range(2):
        await ledger.wallet_summaries_for_config(
            config=config, app_id="app_1", user_id="user_1",
            plan_id="builder", wallet_plans=selected, ensure_allowances=True,
        )
    balance = await ledger.query_balance(
        app_id="app_1", wallet_id="ai_tokens", user_id="user_1"
    )
    assert balance["balance"] == 100
    assert balance["entry_count"] == 1
    entries = await ledger.list_entries(
        app_id="app_1", wallet_id="ai_tokens", user_id="user_1"
    )
    assert entries[0]["metadata"]["product_id"] == "ai"
    assert entries[0]["idempotency_key"].startswith(
        "subscription_allowance:ai_starter:ai_tokens:monthly:"
    )  # Existing single-owner key stays stable across the upgrade.


@pytest.mark.asyncio
async def test_v2_active_assignment_without_snapshot_does_not_imply_catalog_grant() -> None:
    config = _v2_subscriptions_config()
    selected = await resolve_v2_wallet_plans(
        config=config,
        entitlements=_ProductPlans("ai_pro"),
        app_id="app_1",
        user_id="user_1",
    )
    assert selected["ai_tokens"].status == "missing_snapshot"
    assert selected["ai_tokens"].plan_id == "ai_pro"

    summary = await _ledger().wallet_summaries_for_config(
        config=config,
        app_id="app_1",
        user_id="user_1",
        plan_id="builder",
        wallet_plans=selected,
        ensure_allowances=True,
    )
    wallet = summary["wallets"][0]
    assert wallet["plan_resolution"] == "missing_snapshot"
    assert wallet["grant_authority"] == "billing_fulfillment"
    assert wallet["plan_allowances"] == []
    assert wallet["balance"]["balance"] == 0


@pytest.mark.asyncio
async def test_v2_shared_wallet_paid_grants_require_product_identity_and_do_not_collide() -> None:
    config = SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Shared paid wallet",
        "default_product_id": "a",
        "token_wallets": [{"wallet_id": "shared", "scope": "user"}],
        "products": [
            {
                "product_id": product_id,
                "label": product_id,
                "default_plan_id": "free",
                "plans": [
                    {"plan_id": "free", "label": "Free"},
                    {"plan_id": "pro", "label": "Pro", "token_allowances": [
                        {"wallet_id": "shared", "amount": 100, "cadence": "monthly"}
                    ]},
                ],
            }
            for product_id in ("a", "b")
        ],
    })
    ledger = _ledger()

    with pytest.raises(ValueError, match="product_id is required"):
        await ledger.ensure_plan_allowances(
            config=config, app_id="app_1", plan_id="pro",
            token_allowances=[{"wallet_id": "shared", "amount": 100}],
            user_id="user_1",
        )

    for product_id in ("a", "b", "a", "b"):
        await ledger.ensure_plan_allowances(
            config=config, app_id="app_1", product_id=product_id,
            plan_id="pro", token_allowances=[
                {"wallet_id": "shared", "amount": 100, "cadence": "monthly"}
            ], user_id="user_1",
        )
    balance = await ledger.query_balance(
        app_id="app_1", wallet_id="shared", user_id="user_1"
    )
    assert balance["balance"] == 200
    assert balance["entry_count"] == 2
    entries = await ledger.list_entries(
        app_id="app_1", wallet_id="shared", user_id="user_1"
    )
    assert {entry["metadata"]["product_id"] for entry in entries} == {"a", "b"}
    assert {
        entry["idempotency_key"].split(":")[1] for entry in entries
    } == {"a", "b"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shared_wallet", "ai_plan_id", "expected_status"),
    [
        (True, "ai_pro", "ambiguous_product"),
        (False, "operator_ai_plan", "unknown_plan"),
        (False, None, "plan_unavailable"),
    ],
)
async def test_v2_ambiguous_or_unknown_wallet_plan_never_auto_grants(
    shared_wallet: bool, ai_plan_id: str | None, expected_status: str,
) -> None:
    config = _v2_subscriptions_config(shared_wallet=shared_wallet)
    selected = await resolve_v2_wallet_plans(
        config=config,
        entitlements=_ProductPlans(ai_plan_id),
        app_id="app_1",
        user_id="user_1",
    )
    assert selected["ai_tokens"].status == expected_status

    ledger = _ledger()
    summary = await ledger.wallet_summaries_for_config(
        config=config,
        app_id="app_1",
        user_id="user_1",
        plan_id="builder",
        wallet_plans=selected,
        ensure_allowances=True,
    )
    wallet = summary["wallets"][0]
    assert wallet["plan_resolution"] == expected_status
    assert wallet["plan_allowances"] == []
    assert wallet["balance"]["balance"] == 0
    assert wallet["balance"]["entry_count"] == 0


@pytest.mark.asyncio
async def test_usage_debit_uses_event_id_for_idempotency() -> None:
    ledger = _ledger()
    config = _subscriptions_config()
    wallet = config.token_wallets[0]
    await ledger.credit(
        app_id="app_1",
        user_id="user_1",
        amount=100,
        idempotency_key="payment:1",
    )

    await ledger.record_usage_debit(
        {
            "event_id": "usage_evt_1",
            "app_id": "app_1",
            "user_id": "user_1",
            "chat_id": "chat_1",
            "workflow_name": "Chat",
            "prompt_tokens": 10,
            "completion_tokens": 15,
            "total_tokens": 25,
        },
        wallet=wallet,
    )
    await ledger.record_usage_debit(
        {
            "event_id": "usage_evt_1",
            "app_id": "app_1",
            "user_id": "user_1",
            "total_tokens": 25,
        },
        wallet=wallet,
    )

    balance = await ledger.query_balance(app_id="app_1", user_id="user_1")
    assert balance["balance"] == 75
    assert balance["total_spent"] == 25


def _usage(event_id: str, total_tokens: int, **extra: Any) -> dict[str, Any]:
    return {"event_id": event_id, "app_id": "app_1", "user_id": "user_1", "total_tokens": total_tokens, **extra}


def _without_allowance(**wallet: Any) -> SubscriptionsConfig:
    data = _subscriptions_config().model_dump(mode="json")
    data["plans"][0].update(token_allowances=[], usage_limits=[])
    data["token_wallets"][0].update(wallet)
    return SubscriptionsConfig.model_validate(data)


@pytest.mark.asyncio
async def test_usage_larger_than_the_balance_takes_the_rest_and_stops_further_calls() -> None:
    """A refused post-call charge would leave the balance to admit calls forever."""
    ledger = _ledger()
    config = _without_allowance()
    wallet = config.token_wallets[0]
    guard = TokenUsageGuard(config=config, ledger=ledger)
    await ledger.credit(app_id="app_1", user_id="user_1", amount=500, idempotency_key="payment:1")

    async def admitted() -> bool:
        return (await guard.check(app_id="app_1", user_id="user_1", required_tokens=1)).allowed

    assert await admitted()
    for _replay in range(2):
        result = await ledger.record_usage_debit(_usage("call_1", 20_000), wallet=wallet)
        assert result is not None and result.status == "applied"
        assert (result.entry["amount"], result.entry["settled_amount"]) == (20_000, 500)
        assert "partial_settlements" not in result.balance
        assert (result.balance["balance"], result.balance["total_spent"]) == (0, 500)
    assert not await admitted()

    late = await ledger.record_usage_debit(_usage("call_2", 20_000), wallet=wallet)
    assert late is not None and late.status == "rejected"

    # No debt: a later purchase is whole, and an unused one can be taken back.
    await ledger.credit(app_id="app_1", user_id="user_1", amount=1_000, idempotency_key="payment:2")
    assert await admitted()
    refund = await ledger.debit(app_id="app_1", user_id="user_1", amount=1_000, idempotency_key="refund:2")
    assert (refund.status, refund.balance["balance"]) == ("applied", 0)


@pytest.mark.asyncio
async def test_calls_already_running_when_the_balance_runs_out_share_what_is_left() -> None:
    ledger = _ledger()
    wallet = _without_allowance().token_wallets[0]
    await ledger.credit(app_id="app_1", user_id="user_1", amount=500, idempotency_key="payment:1")
    results = await asyncio.gather(*(
        ledger.record_usage_debit(_usage(f"running_{index}", 400), wallet=wallet) for index in range(3)
    ))
    assert sorted(result.status for result in results) == ["applied", "applied", "rejected"]
    balance = await ledger.query_balance(app_id="app_1", user_id="user_1")
    assert (balance["balance"], balance["total_spent"]) == (0, 500)


@pytest.mark.asyncio
async def test_an_oversized_charge_keeps_trying_while_other_charges_land() -> None:
    """Losing the swap to other writers is not a reason to leave the call uncharged."""
    database = _Database()
    ledger = TokenWalletLedger(database=database)
    wallet = _without_allowance().token_wallets[0]
    await ledger.credit(app_id="app_1", user_id="user_1", amount=500, idempotency_key="payment:1")
    balances = database[RuntimeCollections.RUNTIME_TOKEN_WALLET_BALANCES]
    original_find_one = balances.find_one
    interruptions = {"left": 10}

    async def find_one_then_another_writer_lands(query, projection=None):
        found = await original_find_one(query, projection)
        if found is not None and interruptions["left"] and "balance" in found:
            interruptions["left"] -= 1
            stored = next(iter(balances.docs.values()))
            stored["balance"] -= 5
            stored["total_spent"] = int(stored.get("total_spent") or 0) + 5
        return found

    balances.find_one = find_one_then_another_writer_lands
    result = await ledger.record_usage_debit(_usage("big", 20_000), wallet=wallet)
    assert interruptions["left"] == 0
    assert result is not None and result.status == "applied"
    assert result.balance["balance"] == 0
    assert result.entry["settled_amount"] == 500 - 5 * 10


@pytest.mark.asyncio
async def test_a_replayed_partial_charge_into_a_funded_wallet_is_not_retaken(monkeypatch) -> None:
    ledger = _ledger()
    wallet = _without_allowance().token_wallets[0]
    await ledger.credit(app_id="app_1", user_id="user_1", amount=500, idempotency_key="payment:1")
    await ledger.record_usage_debit(_usage("big", 20_000), wallet=wallet)
    await ledger.credit(app_id="app_1", user_id="user_1", amount=9_000, idempotency_key="payment:2")
    errors: list[str] = []
    monkeypatch.setattr(
        "mozaiksai.core.tokens.wallet.logger.error",
        lambda message, *args, **kwargs: errors.append(message % args),
    )
    # A replay that reaches settlement before reading its finished entry.
    entries = ledger._database[RuntimeCollections.RUNTIME_TOKEN_WALLET_ENTRIES]  # type: ignore[index]
    entry = next(doc for doc in entries.docs.values() if doc.get("usage_event_id") == "big")
    entry["status"] = "pending"
    result = await ledger.record_usage_debit(_usage("big", 20_000), wallet=wallet)
    assert result is not None and result.status == "applied" and result.entry["settled_amount"] == 500
    assert (await ledger.query_balance(app_id="app_1", user_id="user_1"))["balance"] == 9_000
    assert errors == []


@pytest.mark.asyncio
async def test_a_charge_interrupted_after_the_balance_moved_is_finalized_with_what_moved(monkeypatch) -> None:
    ledger = _ledger()
    wallet = _without_allowance().token_wallets[0]
    await ledger.credit(app_id="app_1", user_id="user_1", amount=500, idempotency_key="payment:1")

    async def interrupted(*_args, **_kwargs):
        raise RuntimeError("process stopped")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "_mark_entry_applied", interrupted)
        with pytest.raises(RuntimeError):
            await ledger.record_usage_debit(_usage("call_1", 20_000), wallet=wallet)
    await ledger.credit(app_id="app_1", user_id="user_1", amount=9_000, idempotency_key="payment:2")
    result = await ledger.record_usage_debit(_usage("call_1", 20_000), wallet=wallet)
    assert result is not None and result.entry["settled_amount"] == 500
    assert (await ledger.query_balance(app_id="app_1", user_id="user_1"))["balance"] == 9_000


@pytest.mark.asyncio
async def test_a_requested_debit_still_cannot_overdraw() -> None:
    ledger = _ledger()
    await ledger.credit(app_id="app_1", user_id="user_1", amount=10, idempotency_key="payment:1")
    result = await ledger.debit(app_id="app_1", user_id="user_1", amount=11, idempotency_key="spend:1")
    assert (result.status, result.balance["balance"]) == ("rejected", 10)


@pytest.mark.asyncio
async def test_usage_is_owed_on_a_wallet_that_may_go_negative_and_was_never_credited() -> None:
    database = _Database()
    ledger = TokenWalletLedger(database=database)
    wallet = _without_allowance(allow_negative_balance=True).token_wallets[0]
    for index in range(2):
        result = await ledger.record_usage_debit(_usage(f"call_{index}", 20_000), wallet=wallet)
        assert result is not None and result.status == "applied"
    stored = await database[RuntimeCollections.RUNTIME_TOKEN_WALLET_BALANCES].find_one({})
    assert (stored["balance"], stored["total_spent"]) == (-40_000, 40_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["agent_name", "workflow_name", "workspace_id", "chat_id"])
async def test_a_name_that_looks_like_a_secret_does_not_make_usage_free(field: str) -> None:
    ledger = _ledger()
    wallet = _without_allowance().token_wallets[0]
    await ledger.credit(app_id="app_1", user_id="user_1", amount=500, idempotency_key="payment:1")
    result = await ledger.record_usage_debit(_usage("call_1", 100, **{field: "task-planner"}), wallet=wallet)
    assert result is not None and result.balance["balance"] == 400
    assert result.entry["metadata"][field] == "[redacted]"


@pytest.mark.parametrize(("meters", "expected"), [
    (["ai_tokens", "image_credits"], ["w0"]),
    (["image_credits", "ai_tokens"], ["w1"]),
    (["custom_tokens"], ["w0"]),
])
def test_v1_llm_usage_uses_the_ai_tokens_wallet_when_there_is_one(meters, expected) -> None:
    data = _without_allowance().model_dump(mode="json")
    data["token_wallets"] = [
        {"wallet_id": f"w{index}", "usage_meter_id": meter, "auto_debit_usage": True}
        for index, meter in enumerate(meters)
    ]
    config = SubscriptionsConfig.model_validate(data)
    assert [wallet.wallet_id for wallet in config.llm_usage_wallets] == expected


@pytest.mark.asyncio
async def test_an_empty_unrelated_wallet_does_not_block_a_funded_user() -> None:
    data = _without_allowance().model_dump(mode="json")
    data["token_wallets"].append(
        {"wallet_id": "image_credits", "unit": "credits", "usage_meter_id": "image_credits", "auto_debit_usage": True}
    )
    config = SubscriptionsConfig.model_validate(data)
    ledger = _ledger()
    await ledger.credit(app_id="app_1", user_id="user_1", amount=500, idempotency_key="payment:1")
    assert (await TokenUsageGuard(config=config, ledger=ledger).check(app_id="app_1", user_id="user_1")).allowed


@pytest.mark.asyncio
async def test_metadata_rejects_secret_shaped_values() -> None:
    ledger = _ledger()

    with pytest.raises(ValueError, match="secret-shaped"):
        await ledger.credit(
            app_id="app_1",
            user_id="user_1",
            amount=100,
            idempotency_key="payment:1",
            metadata={"api_key": "env://SAFE_HANDLE"},
        )


@pytest.mark.asyncio
async def test_list_entries_returns_public_entries() -> None:
    ledger = _ledger()
    await ledger.credit(
        app_id="app_1",
        user_id="user_1",
        amount=100,
        idempotency_key="payment:1",
    )

    entries = await ledger.list_entries(app_id="app_1", user_id="user_1")

    assert len(entries) == 1
    assert entries[0]["entry_id"].startswith("token_wallet_entry:")
    assert "_id" not in entries[0]


def test_runtime_collections_include_token_wallet_collections() -> None:
    assert RuntimeCollections.RUNTIME_TOKEN_WALLET_BALANCES == "RuntimeTokenWalletBalances"
    assert RuntimeCollections.RUNTIME_TOKEN_WALLET_ENTRIES == "RuntimeTokenWalletEntries"


# ── reservation acquisition never yields without ownership ───────────────────


def _reservation_entry(entry_id: str) -> dict:
    return {
        "_id": entry_id,
        "entry_id": entry_id,
        "balance_id": "app:ai_tokens:user:u1",
        "operation": "allocation",
        "direction": "credit",
        "amount": 100,
        "signed_amount": 100,
        "status": "pending",
        "reservation_owner": "rsv_original",
        "reservation_generation": 0,
    }


class _ContendedEntries:
    """Every compare-and-swap loses to a competitor that never settles."""

    def __init__(self, entry_id: str) -> None:
        self.entry_id = entry_id
        self.generation = 0
        self.swaps = 0

    async def find_one(self, _filter, _projection=None):
        document = _reservation_entry(self.entry_id)
        document["reservation_generation"] = self.generation
        return document

    async def find_one_and_update(self, *_args, **_kwargs):
        self.swaps += 1
        self.generation += 1
        return None

    async def insert_one(self, _document):  # pragma: no cover - not reached
        raise AssertionError("a pending reservation exists; insert must not run")


@pytest.mark.asyncio
async def test_unresolvable_contention_refuses_instead_of_writing() -> None:
    """Bounded attempts, then an operational refusal. Spinning forever is not
    an option and neither is moving the balance without the reservation that
    explains the movement."""
    from mozaiksai.core.tokens.wallet import (
        TokenWalletLedger,
        TokenWalletReservationUnavailable,
        _now,
    )

    entry_id = "token_wallet_entry:contended"
    entries = _ContendedEntries(entry_id)
    ledger = TokenWalletLedger(database=object())

    with pytest.raises(TokenWalletReservationUnavailable):
        await ledger._acquire_entry_reservation(
            entries,
            entry_id=entry_id,
            entry=_reservation_entry(entry_id),
            reservation_owner="rsv_mine",
            now=_now(),
        )
    assert entries.swaps > 1, "the attempt must be retried, not abandoned at once"


class _VanishingEntries:
    """The observed reservation is deleted before the swap can take it."""

    def __init__(self, entry_id: str) -> None:
        self.entry_id = entry_id
        self.present = True
        self.inserted: dict | None = None

    async def find_one(self, _filter, _projection=None):
        if not self.present:
            return None
        return _reservation_entry(self.entry_id)

    async def find_one_and_update(self, *_args, **_kwargs):
        self.present = False
        return None

    async def insert_one(self, document):
        self.inserted = dict(document)


@pytest.mark.asyncio
async def test_a_lost_swap_is_followed_by_a_fresh_reservation() -> None:
    """A swap that matches nothing means the world moved. The next attempt
    re-reads, finds the reservation gone, and makes one it owns."""
    from mozaiksai.core.tokens.wallet import TokenWalletLedger, _now

    entry_id = "token_wallet_entry:vanishing"
    entries = _VanishingEntries(entry_id)
    ledger = TokenWalletLedger(database=object())

    acquired = await ledger._acquire_entry_reservation(
        entries,
        entry_id=entry_id,
        entry=_reservation_entry(entry_id) | {"reservation_owner": "rsv_mine"},
        reservation_owner="rsv_mine",
        now=_now(),
    )

    assert acquired is None, "ownership, not a terminal outcome"
    assert entries.inserted is not None
    assert entries.inserted["reservation_owner"] == "rsv_mine"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["applied", "rejected"])
async def test_a_settled_entry_is_returned_rather_than_reserved(status) -> None:
    from mozaiksai.core.tokens.wallet import TokenWalletLedger, _now

    entry_id = "token_wallet_entry:settled"

    class _Settled:
        async def find_one(self, _filter, _projection=None):
            return _reservation_entry(entry_id) | {"status": status}

        async def insert_one(self, _document):  # pragma: no cover
            raise AssertionError("a settled entry must not be re-reserved")

    ledger = TokenWalletLedger(database=object())
    acquired = await ledger._acquire_entry_reservation(
        _Settled(),
        entry_id=entry_id,
        entry=_reservation_entry(entry_id),
        reservation_owner="rsv_mine",
        now=_now(),
    )
    assert acquired is not None
    assert acquired["status"] == status


# ── Plan changes inside one period ───────────────────────────────────────────


def _ladder_config(*, shared_wallet: bool = False) -> SubscriptionsConfig:
    products = [
        {
            "product_id": "cloud", "label": "Cloud", "default_plan_id": "free",
            "plans": [
                {"plan_id": "free", "label": "Free"},
                {"plan_id": "launch", "label": "Launch", "token_allowances": [
                    {"wallet_id": "ai_tokens", "amount": 500, "cadence": "monthly"}
                ]},
                {"plan_id": "pro", "label": "Pro", "token_allowances": [
                    {"wallet_id": "ai_tokens", "amount": 2000, "cadence": "monthly"}
                ]},
                {"plan_id": "business", "label": "Business", "token_allowances": [
                    {"wallet_id": "ai_tokens", "amount": 5000, "cadence": "monthly"}
                ]},
            ],
        },
    ]
    if shared_wallet:
        products.append({
            "product_id": "ai", "label": "AI", "default_plan_id": "ai_starter",
            "plans": [
                {"plan_id": "ai_starter", "label": "Starter"},
                {"plan_id": "ai_pro", "label": "AI Pro", "token_allowances": [
                    {"wallet_id": "ai_tokens", "amount": 300, "cadence": "monthly"}
                ]},
            ],
        })
    return SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Ladder",
        "default_product_id": "cloud",
        "token_wallets": [{"wallet_id": "ai_tokens", "scope": "user"}],
        "products": products,
    })


async def _grant(ledger, config, plan_id, *, month=6, day=14, product_id="cloud", amount=None):
    # Billing fulfillment passes the purchased plan's allowances explicitly.
    allowances = (
        None if amount is None
        else [{"wallet_id": "ai_tokens", "amount": amount, "cadence": "monthly"}]
    )
    return await ledger.ensure_plan_allowances(
        config=config,
        app_id="app_1",
        product_id=product_id,
        plan_id=plan_id,
        token_allowances=allowances,
        user_id="user_1",
        period_start=datetime(2026, month, day, tzinfo=UTC),
    )


async def _balance(ledger) -> dict[str, Any]:
    return await ledger.query_balance(app_id="app_1", user_id="user_1")


async def _entries(ledger) -> list[dict[str, Any]]:
    return await ledger.list_entries(app_id="app_1", user_id="user_1", limit=20)


@pytest.mark.asyncio
async def test_upgrading_in_the_same_month_tops_up_to_the_new_plan() -> None:
    ledger = _ledger()
    config = _ladder_config()

    await _grant(ledger, config, "launch")
    assert (await _balance(ledger))["balance"] == 500
    await _grant(ledger, config, "pro", day=15)
    assert (await _balance(ledger))["balance"] == 2000
    await _grant(ledger, config, "business", day=16)

    balance = await _balance(ledger)
    assert balance["balance"] == 5000
    assert balance["total_allocated"] == 5000
    assert sorted(entry["amount"] for entry in await _entries(ledger)) == [500, 1500, 3000]


@pytest.mark.asyncio
async def test_moving_between_plans_in_one_month_never_grants_again() -> None:
    ledger = _ledger()
    config = _ladder_config()

    for plan_id in ("business", "launch", "pro", "business", "launch", "business"):
        await _grant(ledger, config, plan_id)
    assert (await _balance(ledger))["balance"] == 5000

    # A replay of an earlier, smaller grant is not a reason to credit either.
    assert await _grant(ledger, config, "pro") == []
    assert (await _balance(ledger))["total_allocated"] == 5000


@pytest.mark.asyncio
async def test_a_new_month_grants_the_current_plan_in_full() -> None:
    ledger = _ledger()
    config = _ladder_config()

    await _grant(ledger, config, "business")
    await _grant(ledger, config, "launch", day=20)
    await _grant(ledger, config, "launch", month=7, day=14)

    assert (await _balance(ledger))["total_allocated"] == 5500


@pytest.mark.asyncio
async def test_the_first_grant_of_a_month_keeps_its_historical_key() -> None:
    ledger = _ledger()
    config = _ladder_config()

    await _grant(ledger, config, "launch")
    await _grant(ledger, config, "pro")

    keys = {entry["amount"]: entry["idempotency_key"] for entry in await _entries(ledger)}
    assert keys[500] == "subscription_allowance:launch:ai_tokens:monthly:2026-06"
    assert keys[1500] == "subscription_allowance:pro:ai_tokens:monthly:2026-06:from:500"


@pytest.mark.asyncio
async def test_a_month_granted_before_levels_existed_is_not_granted_again() -> None:
    ledger = _ledger()
    config = _ladder_config()
    # Exactly what a ledger without allowance levels recorded for Launch.
    await ledger.record_entry(
        app_id="app_1",
        amount=500,
        operation="allocation",
        idempotency_key="subscription_allowance:launch:ai_tokens:monthly:2026-06",
        user_id="user_1",
        preferred_scope="user",
        source="subscription_allowance",
        metadata={"plan_id": "launch", "cadence": "monthly", "period_key": "2026-06",
                  "product_id": "cloud"},
    )

    assert await _grant(ledger, config, "launch") == []
    await _grant(ledger, config, "pro")

    assert (await _balance(ledger))["total_allocated"] == 2000


@pytest.mark.asyncio
async def test_other_periods_and_products_do_not_count_toward_a_level() -> None:
    ledger = _ledger()
    config = _ladder_config(shared_wallet=True)
    for key, details in (
        ("subscription_allowance:ai:ai_pro:ai_tokens:monthly:2026-06",
         {"plan_id": "ai_pro", "product_id": "ai", "period_key": "2026-06"}),
        ("subscription_allowance:cloud:launch:ai_tokens:monthly:2026-05",
         {"plan_id": "launch", "product_id": "cloud", "period_key": "2026-05"}),
    ):
        await ledger.record_entry(
            app_id="app_1", amount=300, operation="allocation", idempotency_key=key,
            user_id="user_1", preferred_scope="user", source="subscription_allowance",
            metadata={"cadence": "monthly", **details},
        )

    await _grant(ledger, config, "launch")

    assert (await _balance(ledger))["total_allocated"] == 1100


@pytest.mark.asyncio
async def test_a_wallet_that_becomes_shared_does_not_grant_its_month_again() -> None:
    ledger = _ledger()
    # Granted while the cloud product was the wallet's only owner: no product
    # prefix in the key.
    await _grant(ledger, _ladder_config(), "pro")
    # The same month after a second product starts granting the wallet.
    assert await _grant(ledger, _ladder_config(shared_wallet=True), "pro") == []

    assert (await _balance(ledger))["total_allocated"] == 2000


@pytest.mark.asyncio
async def test_products_sharing_a_wallet_keep_separate_levels() -> None:
    ledger = _ledger()
    config = _ladder_config(shared_wallet=True)

    await _grant(ledger, config, "launch")
    await _grant(ledger, config, "ai_pro", product_id="ai")
    await _grant(ledger, config, "launch")
    await _grant(ledger, config, "ai_pro", product_id="ai")

    assert (await _balance(ledger))["total_allocated"] == 800


@pytest.mark.asyncio
async def test_a_grant_whose_level_moved_leaves_no_entry() -> None:
    from mozaiksai.core.tokens.wallet import (
        ALLOWANCE_LEVEL_MOVED_REASON,
        _allowance_level_key,
        _AllowanceLevel,
    )

    ledger = _ledger()
    await _grant(ledger, _ladder_config(), "launch")
    key = _allowance_level_key(
        product_id="cloud", wallet_id="ai_tokens", cadence="monthly", period_key="2026-06"
    )

    # Computed as if no level existed yet, so it lost to the Launch grant.
    result = await ledger.record_entry(
        app_id="app_1",
        amount=2000,
        operation="allocation",
        idempotency_key="subscription_allowance:pro:ai_tokens:monthly:2026-06",
        user_id="user_1",
        preferred_scope="user",
        source="subscription_allowance",
        allowance_level=_AllowanceLevel(key=key, observed=None, target=2000),
    )

    assert result.status == "rejected"
    assert result.entry["rejection_reason"] == ALLOWANCE_LEVEL_MOVED_REASON
    assert (await _balance(ledger))["balance"] == 500
    assert [entry["amount"] for entry in await _entries(ledger)] == [500]


@pytest.mark.asyncio
async def test_allowance_levels_are_not_part_of_the_public_balance() -> None:
    ledger = _ledger()
    await _grant(ledger, _ladder_config(), "launch")

    assert "allowance_levels" not in await _balance(ledger)


@pytest.mark.asyncio
async def test_an_allowance_level_is_refused_on_anything_but_an_allocation() -> None:
    from mozaiksai.core.tokens.wallet import _AllowanceLevel

    with pytest.raises(ValueError, match="only to allocations"):
        await _ledger().record_entry(
            app_id="app_1",
            amount=10,
            operation="credit",
            idempotency_key="credit_1",
            user_id="user_1",
            allowance_level=_AllowanceLevel(key="k", observed=None, target=10),
        )


async def _record_before_levels(ledger, *, amount, plan_id, product_id=None, period_key="2026-06"):
    """An allocation exactly as a ledger without allowance levels wrote it."""
    details = {"plan_id": plan_id, "cadence": "monthly", "period_key": period_key}
    if product_id:
        details["product_id"] = product_id
    prefix = f"{product_id}:" if product_id else ""
    await ledger.record_entry(
        app_id="app_1",
        amount=amount,
        operation="allocation",
        idempotency_key=f"subscription_allowance:{prefix}{plan_id}:ai_tokens:monthly:{period_key}",
        user_id="user_1",
        preferred_scope="user",
        source="subscription_allowance",
        metadata=details,
    )


@pytest.mark.asyncio
async def test_a_grant_without_a_product_counts_for_its_plans_product_once_shared() -> None:
    ledger = _ledger()
    # A runtime grant from before levels, made while cloud owned the wallet
    # alone and so recorded without a product.
    await _record_before_levels(ledger, amount=2000, plan_id="pro")

    assert await _grant(ledger, _ladder_config(shared_wallet=True), "pro") == []
    assert (await _balance(ledger))["total_allocated"] == 2000


@pytest.mark.asyncio
async def test_a_grant_without_a_product_does_not_count_for_another_product() -> None:
    ledger = _ledger()
    await _record_before_levels(ledger, amount=300, plan_id="ai_pro")

    await _grant(ledger, _ladder_config(shared_wallet=True), "launch")

    assert (await _balance(ledger))["total_allocated"] == 800


@pytest.mark.asyncio
async def test_a_grant_whose_plan_is_not_in_the_catalog_is_refused_until_attributed() -> None:
    from mozaiksai.core.tokens.wallet import TokenWalletAllowanceAttributionError

    ledger = _ledger()
    await _record_before_levels(ledger, amount=700, plan_id="retired_plan")

    with pytest.raises(TokenWalletAllowanceAttributionError, match="retired_plan"):
        await _grant(ledger, _ladder_config(shared_wallet=True), "launch")
    assert (await _balance(ledger))["total_allocated"] == 700


def _duplicate_plan_config() -> SubscriptionsConfig:
    """Two products granting one wallet, each with its own plan named the same."""
    return SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Duplicate plan ids",
        "default_product_id": "cloud",
        "token_wallets": [{"wallet_id": "ai_tokens", "scope": "user"}],
        "products": [
            {"product_id": product_id, "label": product_id, "default_plan_id": "free",
             "plans": [
                 {"plan_id": "free", "label": "Free"},
                 {"plan_id": "pro", "label": "Pro", "token_allowances": [
                     {"wallet_id": "ai_tokens", "amount": amount, "cadence": "monthly"}
                 ]},
             ]}
            for product_id, amount in (("cloud", 2000), ("ai", 300))
        ],
    })


@pytest.mark.asyncio
async def test_an_ambiguous_grant_is_refused_and_counts_once_attributed() -> None:
    from mozaiksai.core.tokens.wallet import (
        ENTRIES_COLLECTION,
        TokenWalletAllowanceAttributionError,
    )

    ledger = _ledger()
    config = _duplicate_plan_config()
    # Cloud's Pro, granted while cloud owned the wallet alone.
    await _record_before_levels(ledger, amount=2000, plan_id="pro")

    with pytest.raises(TokenWalletAllowanceAttributionError):
        await _grant(ledger, config, "pro", product_id="ai", amount=300)

    # An operator attributes the historical entry to its product.
    for entry in ledger._database[ENTRIES_COLLECTION].docs.values():
        entry["metadata"]["product_id"] = "cloud"
    await _grant(ledger, config, "pro", product_id="ai", amount=300)
    assert await _grant(ledger, config, "pro", product_id="cloud", amount=2000) == []

    assert (await _balance(ledger))["total_allocated"] == 2300


@pytest.mark.asyncio
async def test_recovering_one_products_grant_never_answers_for_another(monkeypatch) -> None:
    ledger = _ledger()
    config = _duplicate_plan_config()
    original = TokenWalletLedger._mark_entry_applied
    interrupted = {"done": False}

    async def _crash_once(self, *args, **kwargs):
        if not interrupted["done"]:
            interrupted["done"] = True
            raise RuntimeError("process stopped")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(TokenWalletLedger, "_mark_entry_applied", _crash_once)
    with pytest.raises(RuntimeError):
        await _grant(ledger, config, "pro", product_id="cloud", amount=2000)

    ai_results = await _grant(ledger, config, "pro", product_id="ai", amount=300)
    assert [result.entry["amount"] for result in ai_results] == [300]
    assert ai_results[0].entry["metadata"]["allowance_product_id"] == "ai"

    # The AI grant's first look at the period already finished cloud's
    # committed entry, so cloud's retry has nothing left to recover.
    assert await _grant(ledger, config, "pro", product_id="cloud", amount=2000) == []
    assert {entry["status"] for entry in await _entries(ledger)} == {"applied"}
    assert (await _balance(ledger))["total_allocated"] == 2300


@pytest.mark.asyncio
async def test_a_top_up_keeps_trying_while_other_grants_raise_the_level() -> None:
    from mozaiksai.core.tokens.wallet import _ALLOWANCE_LEVEL_ATTEMPTS

    rivals = _ALLOWANCE_LEVEL_ATTEMPTS + 4

    class _Contended(TokenWalletLedger):
        raised = 0

        async def record_entry(self, **kwargs):
            level = kwargs.get("allowance_level")
            if level is not None and level.target == 9000 and self.raised < rivals:
                # Another grant for the period commits first, every time.
                self.raised += 1
                await super().ensure_plan_allowances(
                    config=_ladder_config(),
                    app_id="app_1",
                    product_id="cloud",
                    plan_id=f"rival_{self.raised}",
                    token_allowances=[{"wallet_id": "ai_tokens",
                                       "amount": 100 * self.raised, "cadence": "monthly"}],
                    user_id="user_1",
                    period_start=datetime(2026, 6, 14, tzinfo=UTC),
                )
            return await super().record_entry(**kwargs)

    ledger = _Contended(database=_Database())
    await ledger.ensure_plan_allowances(
        config=_ladder_config(),
        app_id="app_1",
        product_id="cloud",
        plan_id="max",
        token_allowances=[{"wallet_id": "ai_tokens", "amount": 9000, "cadence": "monthly"}],
        user_id="user_1",
        period_start=datetime(2026, 6, 14, tzinfo=UTC),
    )

    assert ledger.raised == rivals
    assert (await _balance(ledger))["total_allocated"] == 9000


@pytest.mark.asyncio
async def test_a_grant_interrupted_after_the_balance_moved_is_finished_on_retry(monkeypatch) -> None:
    ledger = _ledger()
    config = _ladder_config()
    original = TokenWalletLedger._mark_entry_applied
    interrupted = {"done": False}

    async def _crash_once(self, *args, **kwargs):
        if not interrupted["done"]:
            interrupted["done"] = True
            raise RuntimeError("process stopped")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(TokenWalletLedger, "_mark_entry_applied", _crash_once)
    with pytest.raises(RuntimeError):
        await _grant(ledger, config, "pro")
    assert (await _balance(ledger))["balance"] == 2000
    assert [entry["status"] for entry in await _entries(ledger)] == ["pending"]

    results = await _grant(ledger, config, "pro")

    assert [result.status for result in results] == ["applied"]
    assert results[0].entry["amount"] == 2000
    assert [entry["status"] for entry in await _entries(ledger)] == ["applied"]
    assert (await _balance(ledger))["total_allocated"] == 2000


def _watch_history_scans(ledger) -> list[dict[str, Any]]:
    """Record every entries query that walks a wallet's history."""
    from mozaiksai.core.tokens.wallet import ENTRIES_COLLECTION

    entries = ledger._database[ENTRIES_COLLECTION]
    scans: list[dict[str, Any]] = []
    original = entries.find

    def _find(query, projection=None):
        if "scope_id" in query:
            scans.append(query)
        return original(query, projection)

    entries.find = _find
    return scans


@pytest.mark.asyncio
async def test_repeating_a_grant_reads_the_level_without_scanning_history() -> None:
    ledger = _ledger()
    config = _ladder_config()
    await _grant(ledger, config, "pro")
    scans = _watch_history_scans(ledger)

    for _ in range(5):
        assert await _grant(ledger, config, "pro") == []

    assert scans == []


@pytest.mark.asyncio
async def test_a_month_granted_before_levels_is_scanned_once() -> None:
    ledger = _ledger()
    config = _ladder_config()
    await _record_before_levels(ledger, amount=2000, plan_id="pro", product_id="cloud")
    scans = _watch_history_scans(ledger)

    for _ in range(5):
        assert await _grant(ledger, config, "launch") == []

    assert len(scans) == 1
    assert (await _balance(ledger))["total_allocated"] == 2000


@pytest.mark.asyncio
async def test_a_grant_from_before_levels_left_pending_is_finished(monkeypatch) -> None:
    ledger = _ledger()
    original = TokenWalletLedger._mark_entry_applied
    interrupted = {"done": False}

    async def _crash_once(self, *args, **kwargs):
        if not interrupted["done"]:
            interrupted["done"] = True
            raise RuntimeError("process stopped")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(TokenWalletLedger, "_mark_entry_applied", _crash_once)
    with pytest.raises(RuntimeError):
        await _record_before_levels(ledger, amount=500, plan_id="launch", product_id="cloud")
    assert [entry["status"] for entry in await _entries(ledger)] == ["pending"]

    await _grant(ledger, _ladder_config(), "launch")

    assert [entry["status"] for entry in await _entries(ledger)] == ["applied"]
    assert (await _balance(ledger))["total_allocated"] == 500
