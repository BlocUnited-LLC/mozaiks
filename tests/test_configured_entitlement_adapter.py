from __future__ import annotations

import inspect
from typing import Any

import pytest

from mozaiksai.core.runtime.app.entitlements import ConfiguredEntitlementAdapter
from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig


class FakeCollection:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = records
        self.queries: list[dict[str, Any]] = []

    async def find_one(
        self,
        query: dict[str, Any],
        projection: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        self.queries.append(query)
        for record in self.records:
            if all(record.get(key) == value for key, value in query.items()):
                return dict(record)
        return None


def _config() -> SubscriptionsConfig:
    return SubscriptionsConfig.model_validate(
        {
            "schema_version": "mozaiks.subscriptions.v1",
            "label": "Test SaaS",
            "default_plan_id": "free",
            "assignment_store": {
                "data_alias": "billing.subscriptions",
                "workspace_id_field": "workspace_id",
                "active_statuses": ["active", "pending"],
            },
            "plans": [
                {
                    "plan_id": "free",
                    "label": "Free",
                    "capabilities": ["dashboard.view"],
                },
                {
                    "plan_id": "pro",
                    "label": "Pro",
                    "capabilities": ["dashboard.view", "reports.export"],
                },
            ],
        }
    )


def test_platform_loader_uses_configured_entitlement_adapter_only() -> None:
    from mozaiksai.hosts import platform

    source = inspect.getsource(platform._load_entitlement_adapter)
    assert "app.services.adapters.entitlements" not in source
    assert "grant_adapter" not in source

    adapter = platform._load_entitlement_adapter(config=_config())

    assert isinstance(adapter, ConfiguredEntitlementAdapter)


@pytest.mark.asyncio
async def test_default_plan_capability_grants_when_no_assignment() -> None:
    collection = FakeCollection([])
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    result = await adapter.check("dashboard.view", app_id="app-1")

    assert result.granted is True
    assert result.reason == "default_plan"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "granted"), [
    ("cancelled", True), ("expired", True), ("active", True),
    ("past_due", False), ("unknown", False), ("", False),
])
async def test_ended_generated_plan_gets_only_the_current_default_features(status, granted):
    shared, paid = "feature.module.reports.view", "feature.module.reports.export"
    seed = _config().model_dump()
    seed["plans"][1]["capabilities"].extend([shared, paid])
    config = SubscriptionsConfig.model_validate(seed)
    live = config.model_dump(mode="json")
    live["plans"][0]["capabilities"].append(shared)

    async def catalog(app_id):
        return {"success": True, "app_id": app_id, "revision": 1, "live": live}

    records = FakeCollection([{
        "app_id": "app-1", "tenant_id": None, "workspace_id": None, "status": status, "plan_id": "pro",
        "expires_at": "2020-01-01T00:00:00Z", "plan_snapshot": {"granted_capabilities": [paid]},
    }])
    adapter = ConfiguredEntitlementAdapter(
        config=config, collection_resolver=lambda alias: records, live=True, catalog_source=catalog,
    )
    assert (await adapter.check(shared, app_id="app-1")).granted is granted
    assert not (await adapter.check(paid, app_id="app-1")).granted
    assert not (await adapter.check("dashboard.view", app_id="app-1")).granted


@pytest.mark.asyncio
async def test_assignment_grants_capability_from_granted_capabilities() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": None,
                "workspace_id": None,
                "plan_id": "pro",
                "status": "active",
                "granted_capabilities": [
                    {"pack_id": "reports", "capability_id": "reports.export"},
                ],
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    result = await adapter.check("reports.export", app_id="app-1")

    assert result.granted is True
    assert result.reason == "active_subscription"


@pytest.mark.asyncio
async def test_plan_snapshot_capabilities_take_precedence() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": None,
                "workspace_id": None,
                "plan_id": "pro",
                "status": "active",
                "granted_capabilities": [
                    {"pack_id": "reports", "capability_id": "reports.export"},
                ],
                "plan_snapshot": {
                    "granted_capabilities": [
                        {"pack_id": "billing", "capability_id": "billing.manage"},
                    ],
                },
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    granted = await adapter.check("billing.manage", app_id="app-1")
    stale = await adapter.check("reports.export", app_id="app-1")

    assert granted.granted is True
    assert stale.granted is False


@pytest.mark.asyncio
async def test_inactive_assignment_denies() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": None,
                "workspace_id": None,
                "plan_id": "pro",
                "status": "cancelled",
                "granted_capabilities": [
                    {"pack_id": "reports", "capability_id": "reports.export"},
                ],
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    result = await adapter.check("reports.export", app_id="app-1")

    assert result.granted is False
    assert result.reason == "inactive_subscription"


@pytest.mark.asyncio
async def test_expired_assignment_denies() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": None,
                "workspace_id": None,
                "plan_id": "pro",
                "status": "active",
                "expires_at": "2000-01-01T00:00:00+00:00",
                "granted_capabilities": [
                    {"pack_id": "reports", "capability_id": "reports.export"},
                ],
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    result = await adapter.check("reports.export", app_id="app-1")

    assert result.granted is False
    assert result.reason == "expired"


@pytest.mark.asyncio
async def test_tenant_specific_assignment_is_preferred() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": None,
                "workspace_id": None,
                "plan_id": "free",
                "status": "active",
                "granted_capabilities": [],
            },
            {
                "app_id": "app-1",
                "tenant_id": "tenant-1",
                "workspace_id": None,
                "plan_id": "pro",
                "status": "active",
                "granted_capabilities": [
                    {"pack_id": "reports", "capability_id": "reports.export"},
                ],
            },
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    result = await adapter.check(
        "reports.export",
        app_id="app-1",
        tenant_id="tenant-1",
    )

    assert result.granted is True
    assert collection.queries[0]["tenant_id"] == "tenant-1"


@pytest.mark.asyncio
async def test_workspace_specific_assignment_is_preferred() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": "tenant-1",
                "workspace_id": None,
                "plan_id": "free",
                "status": "active",
                "granted_capabilities": [],
            },
            {
                "app_id": "app-1",
                "tenant_id": "tenant-1",
                "workspace_id": "workspace-1",
                "plan_id": "pro",
                "status": "active",
                "granted_capabilities": [
                    {"pack_id": "reports", "capability_id": "reports.export"},
                ],
            },
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    result = await adapter.check(
        "reports.export",
        app_id="app-1",
        tenant_id="tenant-1",
        workspace_id="workspace-1",
    )

    assert result.granted is True
    assert collection.queries[0]["tenant_id"] == "tenant-1"
    assert collection.queries[0]["workspace_id"] == "workspace-1"


@pytest.mark.asyncio
async def test_mismatched_workspace_assignment_does_not_grant() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": "tenant-1",
                "workspace_id": "workspace-1",
                "plan_id": "pro",
                "status": "active",
                "granted_capabilities": [
                    {"pack_id": "reports", "capability_id": "reports.export"},
                ],
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    result = await adapter.check(
        "reports.export",
        app_id="app-1",
        tenant_id="tenant-1",
        workspace_id="workspace-2",
    )

    assert result.granted is False
    assert result.reason == "no_grant"


@pytest.mark.asyncio
async def test_app_fallback_does_not_match_tenant_assignment() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": "tenant-1",
                "workspace_id": None,
                "plan_id": "pro",
                "status": "active",
                "granted_capabilities": [
                    {"pack_id": "reports", "capability_id": "reports.export"},
                ],
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    result = await adapter.check("reports.export", app_id="app-1")

    assert result.granted is False
    assert collection.queries[0] == {
        "app_id": "app-1",
        "tenant_id": None,
        "workspace_id": None,
    }


@pytest.mark.asyncio
async def test_current_plan_id_uses_active_assignment() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": None,
                "workspace_id": None,
                "plan_id": "pro",
                "status": "active",
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    plan_id = await adapter.current_plan_id(app_id="app-1")

    assert plan_id == "pro"


@pytest.mark.asyncio
async def test_current_plan_id_uses_workspace_assignment() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": "tenant-1",
                "workspace_id": "workspace-1",
                "plan_id": "pro",
                "status": "active",
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    plan_id = await adapter.current_plan_id(
        app_id="app-1",
        tenant_id="tenant-1",
        workspace_id="workspace-1",
    )

    assert plan_id == "pro"


@pytest.mark.asyncio
async def test_current_plan_id_preserves_active_catalog_plan_not_in_static_config() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": None,
                "workspace_id": None,
                "plan_id": "operator_plus",
                "status": "active",
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    plan_id = await adapter.current_plan_id(app_id="app-1")

    assert plan_id == "operator_plus"


@pytest.mark.asyncio
async def test_current_plan_id_falls_back_to_default_for_inactive_assignment() -> None:
    collection = FakeCollection(
        [
            {
                "app_id": "app-1",
                "tenant_id": None,
                "workspace_id": None,
                "plan_id": "pro",
                "status": "cancelled",
            }
        ]
    )
    adapter = ConfiguredEntitlementAdapter(
        config=_config(),
        collection_resolver=lambda alias: collection,
    )

    plan_id = await adapter.current_plan_id(app_id="app-1")

    assert plan_id == "free"


@pytest.mark.asyncio
async def test_current_plan_id_can_resolve_a_nonprimary_v2_product() -> None:
    config = SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Multi-product SaaS",
        "default_product_id": "platform",
        "products": [
            {
                "product_id": "platform",
                "label": "Platform",
                "default_plan_id": "starter",
                "assignment_store": {
                    "data_alias": "billing.platform",
                    "user_id_field": "user_id",
                    "workspace_id_field": "workspace_id",
                    "active_statuses": ["active"],
                },
                "plans": [
                    {"plan_id": "starter", "label": "Starter"},
                    {"plan_id": "builder", "label": "Builder"},
                ],
            },
            {
                "product_id": "ai",
                "label": "AI",
                "default_plan_id": "ai_starter",
                "assignment_store": {
                    "data_alias": "billing.ai",
                    "user_id_field": "user_id",
                    "workspace_id_field": "workspace_id",
                    "active_statuses": ["active"],
                },
                "plans": [
                    {"plan_id": "ai_starter", "label": "Starter"},
                    {"plan_id": "ai_enterprise", "label": "Enterprise"},
                ],
            },
        ],
    })
    platform = FakeCollection([{
        "app_id": "app-1", "user_id": "user-1", "tenant_id": None,
        "workspace_id": None, "plan_id": "builder", "status": "active",
    }])
    ai = FakeCollection([{
        "app_id": "app-1", "user_id": "user-1", "tenant_id": None,
        "workspace_id": None, "plan_id": "ai_enterprise", "status": "active",
    }])
    collections = {"billing.platform": platform, "billing.ai": ai}
    adapter = ConfiguredEntitlementAdapter(
        config=config, collection_resolver=collections.__getitem__,
    )

    assert await adapter.current_plan_id(app_id="app-1", user_id="user-1") == "builder"
    assert await adapter.current_plan_id(
        app_id="app-1", user_id="user-1", product_id="ai",
    ) == "ai_enterprise"
    assert await adapter.current_plan_id(
        app_id="app-1", user_id="user-1", product_id="unknown",
    ) is None
    assert platform.queries == [{
        "app_id": "app-1", "tenant_id": None, "workspace_id": None,
        "user_id": "user-1",
    }]
    assert ai.queries == [{
        "app_id": "app-1", "tenant_id": None, "workspace_id": None,
        "user_id": "user-1",
    }]


@pytest.mark.asyncio
async def test_current_product_plan_returns_active_paid_allowance_snapshot() -> None:
    config = SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Multi-product SaaS",
        "default_product_id": "platform",
        "products": [
            {"product_id": "platform", "label": "Platform",
             "default_plan_id": "builder",
             "plans": [{"plan_id": "builder", "label": "Builder"}]},
            {"product_id": "ai", "label": "AI",
             "default_plan_id": "ai_starter",
             "assignment_store": {
                 "data_alias": "billing.ai", "user_id_field": "user_id",
                 "active_statuses": ["active"],
             },
             "plans": [
                 {"plan_id": "ai_starter", "label": "Starter"},
                 {"plan_id": "ai_pro", "label": "Pro"},
             ]},
        ],
    })
    ai = FakeCollection([{
        "app_id": "app-1", "user_id": "user-1", "tenant_id": None,
        "workspace_id": None, "plan_id": "ai_pro", "status": "active",
        "token_allowances": [
            {"wallet_id": "ai_tokens", "amount": 350, "cadence": "monthly"}
        ],
    }])
    adapter = ConfiguredEntitlementAdapter(
        config=config, collection_resolver=lambda alias: ai,
    )
    selection = await adapter.current_product_plan(
        app_id="app-1", user_id="user-1", product_id="ai"
    )
    assert selection is not None
    assert selection.source == "active_assignment"
    assert selection.plan_id == "ai_pro"
    assert selection.allowances_snapshot[0]["amount"] == 350
    assert await adapter.current_product_plan(
        app_id="app-1", user_id="user-1", product_id="unknown"
    ) is None
