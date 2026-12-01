"""Real-MongoDB proofs for subscription allowance levels.

A plan change inside a period tops the wallet up to the new plan's allowance
instead of granting it again. The in-memory double in
``test_token_wallet_ledger.py`` shows the arithmetic; only a real server can
show that the level check rides in the same update as the credit: a first grant
creates the balance through a filtered upsert on a nested path, and grants
racing for one period end at the highest plan's allowance, never the sum.

Gated on MongoDB reachability, like the other ``*_real_mongo`` suites; the CI
shard lane exports ``MONGO_URI`` against a live ``mongo:7`` service.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig
from mozaiksai.core.tokens.wallet import (
    STALE_SUBJECT_REVISION_REASON,
    TokenWalletLedger,
)


def _mongo_uri() -> str | None:
    for name in ("MONGO_URI", "MONGODB_URI", "MONGO_URL"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return None


def _mongo_reachable() -> bool:
    uri = _mongo_uri()
    if not uri:
        return False
    try:
        from pymongo import MongoClient

        MongoClient(uri, serverSelectionTimeoutMS=2000).admin.command("ping")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _mongo_reachable(),
    reason="requires a reachable MongoDB via MONGO_URI (provided by the CI mongo service)",
)

_AMOUNTS = {"launch": 500, "pro": 2000, "business": 5000}


def _config() -> SubscriptionsConfig:
    return SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Ladder",
        "default_product_id": "cloud",
        "token_wallets": [{"wallet_id": "ai_tokens", "scope": "user"}],
        "products": [{
            "product_id": "cloud", "label": "Cloud", "default_plan_id": "free",
            "plans": [{"plan_id": "free", "label": "Free"}] + [
                {"plan_id": plan_id, "label": plan_id.title(), "token_allowances": [
                    {"wallet_id": "ai_tokens", "amount": amount, "cadence": "monthly"}
                ]}
                for plan_id, amount in _AMOUNTS.items()
            ],
        }],
    })


class _Harness:
    def __init__(self, database: Any, suffix: str) -> None:
        self.database = database
        self.app_id = f"app_{suffix}"
        self.ledger = TokenWalletLedger(database=database)
        self.config = _config()

    async def grant(self, plan_id: str, **kwargs: Any):
        return await self.ledger.ensure_plan_allowances(
            config=self.config,
            app_id=self.app_id,
            product_id="cloud",
            plan_id=plan_id,
            user_id="user_1",
            period_start=datetime(2026, 6, 14, tzinfo=UTC),
            **kwargs,
        )

    async def balance(self) -> dict[str, Any]:
        return await self.ledger.query_balance(app_id=self.app_id, user_id="user_1")


@pytest.fixture()
async def harness():
    from mozaiksai.core.core_config import close_mongo_client, get_mongo_client
    from mozaiksai.core.tokens.wallet import BALANCES_COLLECTION, ENTRIES_COLLECTION

    close_mongo_client()
    client = get_mongo_client()
    database = client["mozaiks_allowance_level_proof"]
    subject = _Harness(database, uuid.uuid4().hex[:12])
    subject.entries_collection = database[ENTRIES_COLLECTION]
    subject.balances_collection = database[BALANCES_COLLECTION]
    yield subject
    await subject.entries_collection.delete_many({"app_id": subject.app_id})
    await subject.balances_collection.delete_many({"app_id": subject.app_id})
    close_mongo_client()


async def _settled_entries(harness: _Harness) -> list[dict[str, Any]]:
    return await harness.entries_collection.find({"app_id": harness.app_id}).to_list(length=None)


@pytest.mark.asyncio
async def test_a_first_grant_creates_the_balance_with_its_level(harness) -> None:
    await harness.grant("launch")
    await harness.grant("pro")

    balance = await harness.balance()
    assert balance["balance"] == 2000
    assert "allowance_levels" not in balance
    raw = await harness.balances_collection.find_one({"app_id": harness.app_id})
    assert list(raw["allowance_levels"].values()) == [2000]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [None, "launch"])
async def test_racing_plan_changes_end_at_the_highest_allowance(harness, start) -> None:
    if start:
        await harness.grant(start)

    await asyncio.gather(*(
        harness.grant(plan_id)
        for plan_id in ("launch", "pro", "business", "pro", "business", "launch") * 2
    ))

    balance = await harness.balance()
    assert balance["balance"] == 5000
    assert balance["total_allocated"] == 5000
    entries = await _settled_entries(harness)
    assert {entry["status"] for entry in entries} == {"applied"}
    assert sum(entry["amount"] for entry in entries) == 5000


@pytest.mark.asyncio
async def test_racing_duplicates_of_one_grant_credit_it_once(harness) -> None:
    await asyncio.gather(*(harness.grant("pro") for _ in range(10)))

    assert (await harness.balance())["total_allocated"] == 2000
    assert len(await _settled_entries(harness)) == 1


@pytest.mark.asyncio
async def test_a_stale_revision_cannot_raise_the_level(harness) -> None:
    subject = {"subject_key": "subscription_cloud_user_1"}
    await harness.grant("launch", subject_revision=1, **subject)
    await harness.grant("pro", subject_revision=3, **subject)

    # Revision 2 chose Business, but revision 3 (Pro) already committed.
    results = await harness.grant("business", subject_revision=2, **subject)

    assert [result.entry.get("rejection_reason") for result in results] == [
        STALE_SUBJECT_REVISION_REASON
    ]
    assert (await harness.balance())["total_allocated"] == 2000
    entries = await _settled_entries(harness)
    assert sorted(entry["amount"] for entry in entries) == [500, 1500]


@pytest.mark.asyncio
async def test_a_stale_revision_below_the_level_is_reported_stale(harness) -> None:
    subject = {"subject_key": "subscription_cloud_user_1"}
    await harness.grant("business", subject_revision=4, **subject)

    # Revision 2 chose Pro. Business already covers it, but the answer must
    # still say the revision is stale, so the command is not recorded applied.
    results = await harness.grant("pro", subject_revision=2, **subject)

    assert [result.status for result in results] == ["rejected"]
    assert results[0].entry["rejection_reason"] == STALE_SUBJECT_REVISION_REASON
    # A replay of the newest revision is still a plain no-op.
    assert await harness.grant("business", subject_revision=4, **subject) == []
    assert (await harness.balance())["total_allocated"] == 5000


@pytest.mark.asyncio
async def test_an_interrupted_grant_is_finished_on_a_real_server(harness, monkeypatch) -> None:
    original = TokenWalletLedger._mark_entry_applied
    interrupted = {"done": False}

    async def _crash_once(self, *args, **kwargs):
        if not interrupted["done"]:
            interrupted["done"] = True
            raise RuntimeError("process stopped")
        return await original(self, *args, **kwargs)

    await harness.grant("launch")
    monkeypatch.setattr(TokenWalletLedger, "_mark_entry_applied", _crash_once)
    with pytest.raises(RuntimeError):
        await harness.grant("pro")
    assert (await harness.balance())["balance"] == 2000

    results = await harness.grant("pro")

    assert [result.status for result in results] == ["applied"]
    assert results[0].entry["amount"] == 1500
    entries = await _settled_entries(harness)
    assert sorted((entry["amount"], entry["status"]) for entry in entries) == [
        (500, "applied"), (1500, "applied"),
    ]
