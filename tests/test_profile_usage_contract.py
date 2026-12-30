from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from mozaiksai.core.runtime.app.entitlements import ProductPlanSelection
from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig
from mozaiksai.hosts.platform import (
    _current_user_token_wallet_summary,
    _serialize_subscription_usage_limits,
)


def test_profile_usage_serializes_subscription_usage_limits():
    config = SubscriptionsConfig.model_validate(
        {
            "schema_version": "mozaiks.subscriptions.v1",
            "label": "Generated SaaS",
            "default_plan_id": "pro",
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
                            "monthly_limit": 100000,
                            "capability_id": "ai.chat",
                        }
                    ],
                    "token_allowances": [
                        {
                            "wallet_id": "ai_tokens",
                            "amount": 100000,
                            "cadence": "monthly",
                        }
                    ],
                }
            ],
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
            "usage_charge_policies": [
                {
                    "meter_id": "ai_tokens",
                    "label": "AI usage",
                    "source": "runtime_llm_usage",
                    "basis": "provider_cost_usd",
                    "markup_percent": 35,
                    "rounding": "cent",
                }
            ],
        }
    )

    payload = _serialize_subscription_usage_limits(config)

    assert payload == {
        "schema_version": "mozaiks.subscriptions.v1",
        "default_plan_id": "pro",
        "plans": [
            {
                "plan_id": "pro",
                "label": "Pro",
                "usage_limits": [
                    {
                        "meter_id": "ai_tokens",
                        "label": "AI tokens",
                        "unit": "tokens",
                        "monthly_limit": 100000,
                        "capability_id": "ai.chat",
                    }
                ],
                "token_allowances": [
                    {
                        "wallet_id": "ai_tokens",
                        "amount": 100000,
                        "cadence": "monthly",
                        "label": None,
                    }
                ],
            }
        ],
        "token_wallets": [
            {
                "wallet_id": "ai_tokens",
                "label": "AI tokens",
                "unit": "tokens",
                "usage_meter_id": "ai_tokens",
                "scope": "user",
                "auto_debit_usage": True,
                "allow_negative_balance": False,
                "depleted_balance": None,
            }
        ],
        "usage_charge_policies": [
            {
                "meter_id": "ai_tokens",
                "label": "AI usage",
                "source": "runtime_llm_usage",
                "basis": "provider_cost_usd",
                "markup_percent": 35.0,
                "unit_price_usd_per_1k": None,
                "minimum_charge_usd": 0.0,
                "rounding": "cent",
            }
        ],
        "source": "app_config_subscriptions",
    }


@pytest.mark.asyncio
async def test_current_user_token_wallet_summary_uses_ledger(monkeypatch):
    config = SubscriptionsConfig.model_validate(
        {
            "schema_version": "mozaiks.subscriptions.v1",
            "label": "Generated SaaS",
            "default_plan_id": "pro",
            "token_wallets": [
                {
                    "wallet_id": "ai_tokens",
                    "label": "AI tokens",
                    "unit": "tokens",
                    "usage_meter_id": "ai_tokens",
                    "scope": "user",
                }
            ],
            "plans": [
                {
                    "plan_id": "pro",
                    "label": "Pro",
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

    class _Ledger:
        async def wallet_summaries_for_config(self, **kwargs):
            assert kwargs["app_id"] == "app_1"
            assert kwargs["user_id"] == "user_1"
            assert kwargs["plan_id"] == "pro"
            assert kwargs["ensure_allowances"] is False
            return {
                "wallets": [
                    {
                        "wallet_id": "ai_tokens",
                        "balance": {"balance": 900},
                    }
                ],
                "source": "token_wallet_ledger",
            }

    monkeypatch.setattr(
        "mozaiksai.core.tokens.wallet.get_token_wallet_ledger",
        lambda: _Ledger(),
    )

    payload = await _current_user_token_wallet_summary(
        config,
        app_id="app_1",
        user_id="user_1",
        ensure_allowances=False,
    )

    assert payload["wallets"][0]["balance"]["balance"] == 900
    assert payload["source"] == "token_wallet_ledger"


@pytest.mark.asyncio
async def test_current_user_token_wallet_summary_resolves_v2_wallet_product(monkeypatch):
    config = SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Multi-product SaaS",
        "default_product_id": "platform",
        "token_wallets": [{"wallet_id": "ai_tokens", "scope": "user"}],
        "products": [
            {
                "product_id": "platform", "label": "Platform",
                "default_plan_id": "builder",
                "plans": [{"plan_id": "builder", "label": "Builder"}],
            },
            {
                "product_id": "ai", "label": "AI",
                "default_plan_id": "ai_starter",
                "plans": [
                    {"plan_id": "ai_starter", "label": "Starter"},
                    {"plan_id": "ai_pro", "label": "Pro", "token_allowances": [
                        {"wallet_id": "ai_tokens", "amount": 500, "cadence": "monthly"}
                    ]},
                ],
            },
        ],
    })

    class _Entitlements:
        def __init__(self, *, config):
            assert config is not None

        async def current_plan_id(self, *, product_id=None, **kwargs):
            return "ai_pro" if product_id == "ai" else "builder"

        async def current_product_plan(self, *, product_id, **kwargs):
            assert product_id == "ai"
            return ProductPlanSelection(
                "ai", "ai_pro", "active_assignment",
                [{"wallet_id": "ai_tokens", "amount": 350, "cadence": "monthly"}],
            )

    class _Ledger:
        async def wallet_summaries_for_config(self, **kwargs):
            selected = kwargs["wallet_plans"]["ai_tokens"]
            assert kwargs["plan_id"] == "builder"
            assert selected.product_id == "ai"
            assert selected.plan_id == "ai_pro"
            assert selected.allowances[0].amount == 350
            assert selected.grant_authority == "billing_fulfillment"
            assert kwargs["ensure_allowances"] is True
            return {"wallets": [{"wallet_id": "ai_tokens"}], "source": "token_wallet_ledger"}

    monkeypatch.setattr("mozaiksai.hosts.platform.ConfiguredEntitlementAdapter", _Entitlements)
    monkeypatch.setattr(
        "mozaiksai.core.tokens.wallet.get_token_wallet_ledger", lambda: _Ledger()
    )
    payload = await _current_user_token_wallet_summary(
        config, app_id="app_1", user_id="user_1", ensure_allowances=True
    )
    assert payload["wallets"][0]["wallet_id"] == "ai_tokens"


@pytest.mark.asyncio
async def test_legacy_profile_token_fallback_is_private(monkeypatch, tmp_path):
    from mozaiksai.core.auth.dependencies import UserPrincipal
    from mozaiksai.hosts import platform

    (tmp_path / "app.json").write_text('{"appName": "Test"}', encoding="utf-8")
    monkeypatch.setenv("PLATFORM_PATH", str(tmp_path))
    monkeypatch.setattr(platform, "executor_registry", SimpleNamespace(module_executor=None))
    monkeypatch.setattr(
        platform.app.state, "subscriptions_config", SimpleNamespace(token_wallets=[object()]), raising=False
    )
    summary = AsyncMock(return_value={"wallets": [{"wallet_id": "tokens", "balance": 42}]})
    monkeypatch.setattr(platform, "_current_user_token_wallet_summary", summary)
    principal = UserPrincipal(
        user_id="wallet-user",
        email="wallet@example.com",
        name="Wallet User",
        roles=[],
        scopes=[],
        raw_claims={},
        app_id="example-app",
    )

    assert await platform.get_profile_tabs(user_id="another-user", principal=principal) == {"tabs": []}
    summary.assert_not_awaited()

    result = await platform.get_profile_tabs(principal=principal)
    assert result["tabs"][0]["data"]["wallets"][0]["balance"] == 42
    assert summary.await_args.kwargs["user_id"] == "wallet-user"


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("endpoint", ["tabs", "pages"])
async def test_retired_token_tab_never_hydrates_for_another_viewer(monkeypatch, tmp_path, version, endpoint):
    from mozaiksai.core.auth.dependencies import UserPrincipal
    from mozaiksai.core.runtime.composition.module_executor import ModuleResult
    from mozaiksai.hosts import platform

    (tmp_path / "app.json").write_text('{"appName": "Test"}', encoding="utf-8")
    contracts = tmp_path / "modules" / "billing_portal" / "contracts"
    contracts.mkdir(parents=True)
    tabs = [
        {"id": "tokens", "label": "Tokens", "component": "TokenStatusTab", "action": "get_token_status"},
        {"id": "bio", "label": "Bio", "component": "BioTab", "action": "get_bio"},
    ]
    manifest = {"schema_version": f"mozaiks.profile.{version}", "tabs": tabs}
    if version == "v2":
        manifest["pages"] = [dict(tab, route=tab["id"]) for tab in tabs]
    (contracts / "profile.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    monkeypatch.setenv("PLATFORM_PATH", str(tmp_path))
    execute = AsyncMock(return_value=ModuleResult(success=True, data={"ok": True}))
    registry = SimpleNamespace(module_executor=SimpleNamespace(execute=execute))
    monkeypatch.setattr(platform, "executor_registry", registry)
    principal = UserPrincipal(
        user_id="viewer", email=None, name=None, app_id="example-app", roles=[], scopes=[], raw_claims={},
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(executor_registry=registry)))
    if endpoint == "tabs":
        result = await platform.get_profile_tabs(user_id="another-user", principal=principal)
    else:
        result = await platform.get_profile_pages(request=request, user_id="another-user", principal=principal)
    assert [call.args[0].action for call in execute.await_args_list] == ["get_bio"]
    assert all(item.get("component") != "TokenStatusTab" for item in result[endpoint])
    assert any(item["id"] == "bio" for item in result[endpoint])
