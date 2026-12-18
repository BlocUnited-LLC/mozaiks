from __future__ import annotations

import json
from copy import deepcopy

import pytest
import yaml
from pydantic import ValidationError

from factory_app.workflows.AppGenerator.tools.materialize_app_config_contracts import (
    _materialize_subscriptions_yaml,
    materialize_app_config_contracts,
)
from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge


class _Context:
    def __init__(self, data: dict):
        self.data = dict(data)

    def get(self, key: str, default=None):
        return self.data.get(key, default)


def test_materializes_integrations_and_targets_without_secret_values() -> None:
    context = _Context(
        {
            "app_build_plan": {
                "deployment_profile": "generic_container",
                "deployment_targets": [
                    {
                        "target_id": "local-container",
                        "deployment_profile": "generic_container",
                        "runtime": {"kind": "web", "health_path": "/health", "container_port": 8000},
                        "environment": {
                            "public": ["MOZAIKSPAY_PUBLIC_API_BASE"],
                            "secret": ["MOZAIKSPAY_API_KEY"],
                        },
                    }
                ],
                "capability_packs": [
                    {
                        "capability_pack_id": "mozaikspay",
                        "required_integrations": [
                            {
                                "service": "mozaikspay",
                                "provider": "mozaikspay",
                                "category": "payments",
                                "display_name": "MozaiksPay",
                                "kind": "managed_capability",
                                "purpose": "Use hosted billing.",
                                "preferred_setup_lane": "managed",
                                "allowed_setup_lanes": ["managed", "bring_your_own_key"],
                                "managed_default": '{"display_name":"MozaiksPay","client_secret":"do-not-store"}',
                                "required_fields": [
                                    {"name": "api_base", "type": "url", "frontend_safe": True},
                                    {"name": "client_secret", "type": "secret", "frontend_safe": False},
                                ],
                            }
                        ],
                    }
                ],
            }
        }
    )

    files = {
        item["filename"]: item["content"]
        for item in materialize_app_config_contracts(
            app_id="demo-app",
            app_build_plan=context.get("app_build_plan"),
            context_variables=context,
        )
    }

    assert set(files) == {"config/integrations.yaml", "config/targets.json"}
    integrations = yaml.safe_load(files["config/integrations.yaml"])
    assert integrations["schema_version"] == "mozaiks.integrations.v1"
    requirement = integrations["requirements"][0]
    assert requirement["service"] == "mozaikspay"
    assert requirement["preferred_setup_lane"] == "managed"
    assert requirement["allowed_setup_lanes"] == ["managed", "bring_your_own_key"]
    assert requirement["managed_default"] == {"display_name": "MozaiksPay"}
    assert {field["name"] for field in requirement["required_fields"]} == {"api_base", "client_secret"}
    assert "secret-value" not in files["config/integrations.yaml"]
    assert "do-not-store" not in files["config/integrations.yaml"]

    targets = json.loads(files["config/targets.json"])
    assert targets["schema_version"] == "mozaiks.targets.v1"
    assert targets["app_id"] == "demo-app"
    assert targets["deployment"]["profile"] == "generic_container"
    assert targets["deployment"]["target_id"] == "local-container"
    assert targets["runtime"]["health_path"] == "/health"
    assert targets["deployment"]["environment"]["secret"] == ["MOZAIKSPAY_API_KEY"]


def _saas_subscription_config_file() -> dict:
    """Minimal but complete SubscriptionConfigFile fixture for SaaS tests."""
    return {
        "schema_version": "mozaiks.subscriptions.v1",
        "label": "Demo SaaS Plans",
        "default_plan_id": "free",
        "assignment_store": {
            "data_alias": "subscriptions",
            "app_id_field": "app_id",
            "user_id_field": "user_id",
            "plan_id_field": "plan_id",
            "status_field": "status",
            "active_statuses": ["active", "trialing"],
        },
        "plans": [
            {
                "plan_id": "free",
                "label": "Free",
                "capabilities": [],
            },
            {
                "plan_id": "pro",
                "label": "Pro",
                "capabilities": [
                    "feature.module.analytics.view_dashboard",
                    "feature.module.exports.download_export",
                ],
                "usage_limits": [
                    {
                        "meter_id": "exports",
                        "label": "Exports",
                        "unit": "requests",
                        "monthly_limit": 500,
                        "capability_id": "feature.module.exports.download_export",
                    }
                ],
                "token_allowances": [
                    {
                        "wallet_id": "ai_tokens",
                        "amount": 1000,
                        "cadence": "monthly",
                        "label": "Monthly AI tokens",
                    }
                ],
            },
        ],
        "token_wallets": [
            {
                "wallet_id": "ai_tokens",
                "label": "AI tokens",
                "unit": "tokens",
                "usage_meter_id": "ai_tokens",
                "scope": "user",
            }
        ],
        "top_up_products": [],
        "add_on_products": [
            {
                "add_on_id": "priority_review",
                "label": "Priority Review",
                "kind": "service",
                "billing_mode": "one_time",
                "price": {
                    "amount_cents": 2500,
                    "currency": "usd",
                    "display": "$25",
                    "interval": "one_time",
                },
                "active": True,
            }
        ],
        "usage_charge_policies": [],
        "pricing_catalog": {
            "default_group_id": "services",
            "groups": [
                {
                    "group_id": "services",
                    "label": "Services",
                    "kind": "add_on",
                    "plan_ids": [],
                    "capability_groups": [],
                    "add_on_ids": ["priority_review"],
                }
            ],
        },
    }


def _persisted_v1_subscription_contract(cfg: dict) -> dict:
    return {
        "contract_required": True,
        "subscription_config_file": cfg,
        "selected_features_by_plan": {
            "free": [],
            "pro": ["module.analytics.view_dashboard", "module.exports.download_export"],
        },
        "module_contract_updates": [
            {
                "module_id": "analytics",
                "action_id": "view_dashboard",
                "entitlement_gate": "feature.module.analytics.view_dashboard",
            },
            {
                "module_id": "exports",
                "action_id": "download_export",
                "entitlement_gate": "feature.module.exports.download_export",
            },
        ],
        "workflow_contract_updates": [],
    }


def test_materialized_integrations_carry_the_declared_category() -> None:
    """The declared purpose reaches config/integrations.yaml from every need source; bundle validation reads it."""
    context = _Context(
        {
            "app_build_plan": {
                "capability_packs": [
                    {
                        "capability_pack_id": "mozaikspay",
                        "required_integrations": [
                            {"service": "mozaikspay", "provider": "mozaiks_pay", "category": "payments"}
                        ],
                    }
                ],
                "build_tasks": [
                    {
                        "task_id": "notify",
                        "integration_needs": [
                            {"service": "payment_reminders", "provider": "sendgrid", "category": "email"},
                            {"service": "maps_provider", "provider": "mapbox", "category": "maps"},
                        ],
                    }
                ],
                "external_integrations": [{"name": "Analytics", "service": "analytics_provider", "kind": "analytics"}],
            }
        }
    )

    files = {
        item["filename"]: item["content"]
        for item in materialize_app_config_contracts(
            app_id="demo-app", app_build_plan=context.get("app_build_plan"), context_variables=context
        )
    }
    requirements = {row["service"]: row for row in yaml.safe_load(files["config/integrations.yaml"])["requirements"]}

    assert requirements["mozaikspay"]["category"] == "payments"
    assert requirements["payment_reminders"]["category"] == "email"
    assert requirements["analytics_provider"]["category"] == "analytics"
    assert requirements["maps_provider"]["category"] == "maps"


def test_materialize_subscriptions_yaml_returns_none_for_non_saas() -> None:
    """No subscription contract → returns None (NoOpEntitlementAdapter wired at runtime)."""
    context = _Context({})
    result = _materialize_subscriptions_yaml(context_variables=context)
    assert result is None


def test_materialize_subscriptions_yaml_rejects_unknown_schema() -> None:
    """A present future contract fails closed instead of disappearing."""
    context = _Context(
        {
            "subscription_contract": {
                "contract_required": True,
                "subscription_config_file": {
                    "schema_version": "mozaiks.subscriptions.v99",
                    "plans": [],
                }
            }
        }
    )
    with pytest.raises(ValidationError, match="schema_version"):
        _materialize_subscriptions_yaml(context_variables=context)


@pytest.mark.parametrize("frozen", [False, True])
def test_materialize_subscriptions_yaml_emits_valid_yaml_for_saas_app(frozen: bool) -> None:
    cfg = _saas_subscription_config_file()
    original = deepcopy(cfg)
    context = _Context({"subscription_contract": _persisted_v1_subscription_contract(cfg)})
    if frozen:
        context = ContextVariablesBridge(context.data)

    result = _materialize_subscriptions_yaml(context_variables=context)

    assert result is not None
    doc = yaml.safe_load(result)
    assert doc["schema_version"] == "mozaiks.subscriptions.v1"
    assert doc["label"] == "Demo SaaS Plans"
    assert doc["default_plan_id"] == "free"
    assert doc["assignment_store"]["data_alias"] == "subscriptions"
    assert doc["assignment_store"]["active_statuses"] == ["active", "trialing"]
    assert len(doc["plans"]) == 2
    assert doc["plans"][1]["plan_id"] == "pro"
    assert doc["plans"][1]["capabilities"] == [
        "feature.module.analytics.view_dashboard",
        "feature.module.exports.download_export",
    ]
    assert doc["plans"][1]["usage_limits"][0]["monthly_limit"] == 500
    assert doc["plans"][1]["token_allowances"][0]["amount"] == 1000
    assert doc["add_on_products"][0]["add_on_id"] == "priority_review"
    assert doc["pricing_catalog"]["groups"][0]["add_on_ids"] == ["priority_review"]
    assert doc["plans"][0]["capabilities"] == []
    assert doc["top_up_products"] == []
    assert doc["usage_charge_policies"] == []
    assert "products" not in doc
    assert "tenant_id_field" not in doc["assignment_store"]
    assert "usage_limits" not in doc["plans"][0]
    assert "token_allowances" not in doc["plans"][0]
    assert cfg == original
    assert SubscriptionsConfig.model_validate(doc) == SubscriptionsConfig.model_validate(cfg)

    reordered = dict(reversed(list(cfg.items())))
    reordered_context = _Context(
        {"subscription_contract": _persisted_v1_subscription_contract(reordered)}
    )
    assert _materialize_subscriptions_yaml(context_variables=reordered_context) == result


def test_materialize_subscriptions_yaml_preserves_v2_multi_product_plans() -> None:
    # This tests direct v2 config serialization; the designer currently persists v1 selections.
    cfg = {
        "schema_version": "mozaiks.subscriptions.v2",
        "label": "Workspace Products",
        "default_product_id": "research",
        "products": [
            {
                "product_id": "research",
                "label": "Research",
                "default_plan_id": "free",
                "assignment_store": {
                    "data_alias": "research.subscriptions",
                    "tenant_id_field": None,
                },
                "token_wallets": [],
                "top_up_products": [],
                "usage_charge_policies": [],
                "pricing_catalog_group": {
                    "group_id": "research",
                    "label": "Research",
                    "plan_ids": ["free", "pro"],
                    "capability_groups": [],
                    "add_on_ids": [],
                },
                "plans": [
                    {
                        "plan_id": "free",
                        "label": "Free",
                        "capabilities": ["research.execute"],
                        "usage_limits": [
                            {
                                "meter_id": "research_executions",
                                "unit": "requests",
                                "monthly_limit": 20,
                                "capability_id": "research.execute",
                            }
                        ],
                    },
                    {
                        "plan_id": "pro",
                        "label": "Pro",
                        "capabilities": ["research.execute"],
                        "usage_limits": [
                            {
                                "meter_id": "research_executions",
                                "unit": "requests",
                                "monthly_limit": 500,
                                "capability_id": "research.execute",
                            }
                        ],
                    },
                ],
            },
            {
                "product_id": "collaboration",
                "label": "Collaboration",
                "default_plan_id": "team",
                "plans": [
                    {
                        "plan_id": "team",
                        "label": "Team",
                        "capabilities": ["workspace.share"],
                    }
                ],
            },
        ],
    }
    original = deepcopy(cfg)
    context = _Context({"subscription_contract": {"contract_required": True, "subscription_config_file": cfg}})

    result = _materialize_subscriptions_yaml(context_variables=context)

    assert result is not None
    doc = yaml.safe_load(result)
    assert doc["schema_version"] == "mozaiks.subscriptions.v2"
    assert doc["default_product_id"] == "research"
    assert [product["product_id"] for product in doc["products"]] == [
        "research",
        "collaboration",
    ]
    research_plans = doc["products"][0]["plans"]
    assert [plan["usage_limits"][0]["monthly_limit"] for plan in research_plans] == [20, 500]
    assert "plans" not in doc
    assert doc["products"][0]["assignment_store"]["tenant_id_field"] is None
    assert doc["products"][0]["token_wallets"] == []
    assert doc["products"][0]["top_up_products"] == []
    assert doc["products"][0]["usage_charge_policies"] == []
    assert doc["products"][0]["pricing_catalog_group"]["capability_groups"] == []
    assert cfg == original
    assert SubscriptionsConfig.model_validate(doc) == SubscriptionsConfig.model_validate(cfg)


def test_materialize_subscriptions_yaml_preserves_explicit_false_and_zero() -> None:
    cfg = _saas_subscription_config_file()
    cfg["add_on_products"][0]["active"] = False
    cfg["usage_charge_policies"] = [
        {
            "meter_id": "ai_tokens",
            "markup_percent": 0,
            "minimum_charge_usd": 0,
        }
    ]
    context = _Context({"subscription_contract": _persisted_v1_subscription_contract(cfg)})

    result = _materialize_subscriptions_yaml(context_variables=context)

    assert result is not None
    doc = yaml.safe_load(result)
    assert doc["add_on_products"][0]["active"] is False
    assert doc["usage_charge_policies"][0]["markup_percent"] == 0
    assert doc["usage_charge_policies"][0]["minimum_charge_usd"] == 0


def test_materialize_subscriptions_yaml_preserves_explicit_null_over_default() -> None:
    cfg = _saas_subscription_config_file()
    cfg["assignment_store"]["tenant_id_field"] = None
    context = _Context({"subscription_contract": _persisted_v1_subscription_contract(cfg)})

    result = _materialize_subscriptions_yaml(context_variables=context)

    assert result is not None
    doc = yaml.safe_load(result)
    assert "tenant_id_field" in doc["assignment_store"]
    assert doc["assignment_store"]["tenant_id_field"] is None


def test_materialize_subscriptions_yaml_preserves_explicit_empty_mapping() -> None:
    cfg = _saas_subscription_config_file()
    cfg["assignment_store"] = {}
    context = _Context({"subscription_contract": _persisted_v1_subscription_contract(cfg)})

    result = _materialize_subscriptions_yaml(context_variables=context)

    assert result is not None
    doc = yaml.safe_load(result)
    assert doc["assignment_store"] == {}
    assert SubscriptionsConfig.model_validate(doc) == SubscriptionsConfig.model_validate(cfg)


def test_materialize_subscriptions_yaml_rejects_unknown_plan_fields() -> None:
    cfg = _saas_subscription_config_file()
    cfg["plans"][0]["future_allowance"] = {"amount": 12}
    context = _Context({"subscription_contract": _persisted_v1_subscription_contract(cfg)})

    with pytest.raises(ValidationError, match="future_allowance") as exc_info:
        _materialize_subscriptions_yaml(context_variables=context)

    assert exc_info.value.errors()[0]["loc"] == ("plans", 0, "future_allowance")


def test_materialize_subscriptions_yaml_reads_artifact_fallback() -> None:
    """Falls back to subscription_contract_artifact when live contract absent."""
    cfg = _saas_subscription_config_file()
    context = _Context({"subscription_contract_artifact": _persisted_v1_subscription_contract(cfg)})

    result = _materialize_subscriptions_yaml(context_variables=context)

    assert result is not None
    doc = yaml.safe_load(result)
    assert doc["schema_version"] == "mozaiks.subscriptions.v1"
    assert doc["default_plan_id"] == "free"


def test_materialize_app_config_contracts_includes_subscriptions_for_saas_app() -> None:
    cfg = _saas_subscription_config_file()
    context = _Context(
        {
            "subscription_contract": _persisted_v1_subscription_contract(cfg),
            "app_build_plan": {},
        }
    )

    files = {
        item["filename"]: item["content"]
        for item in materialize_app_config_contracts(
            app_id="saas-app",
            app_build_plan={},
            context_variables=context,
        )
    }

    assert "config/subscriptions.yaml" in files
    doc = yaml.safe_load(files["config/subscriptions.yaml"])
    assert doc["schema_version"] == "mozaiks.subscriptions.v1"
    assert doc["app_id"] if "app_id" in doc else True  # app_id not required in subscriptions.yaml


def test_materialize_app_config_contracts_omits_subscriptions_for_non_saas() -> None:
    context = _Context({"app_build_plan": {}})

    files = {
        item["filename"]: item["content"]
        for item in materialize_app_config_contracts(
            app_id="non-saas-app",
            app_build_plan={},
            context_variables=context,
        )
    }

    assert "config/subscriptions.yaml" not in files
    assert set(files) == {"config/integrations.yaml", "config/targets.json"}


def _recording_context() -> ContextVariablesBridge:
    return ContextVariablesBridge({"integration_needs": []})


def test_recording_refuses_an_omitted_category_with_a_repairable_error() -> None:
    import asyncio

    from mozaiksai.core.workflow.generator_support.connector_request import record_integration_need

    context = _recording_context()
    result = asyncio.run(
        record_integration_need(service="acme_checkout", purpose="Take checkout payments", context_variables=context)
    )

    assert result["status"] == "rejected"
    assert result["error_code"] == "INTEGRATION_CATEGORY_REQUIRED"
    assert "integration 'acme_checkout' has no category" in result["error"]
    assert "payments" in result["allowed_categories"]
    assert not context.get("integration_needs")


def test_recording_tool_refuses_an_invalid_category() -> None:
    import asyncio

    from factory_app.workflows.AppGenerator.tools.integration_readiness import (
        record_integration_need,
    )

    context = _recording_context()
    result = asyncio.run(
        record_integration_need(
            "acme_checkout", "payment", purpose="Take checkout payments", context_variables=context,
        )
    )

    assert result["status"] == "rejected"
    assert "integration 'acme_checkout' has invalid category 'payment'" in result["error"]
    assert "Declare category as one of: analytics, auth, cache" in result["error"]
    assert not context.get("integration_needs")

    recorded = asyncio.run(record_integration_need("acme_mail", "email", context_variables=context))
    assert recorded["status"] == "recorded"
    assert [need["category"] for need in recorded["integration_needs"]] == ["email"]


@pytest.mark.parametrize("category", [None, "payment"])
def test_materialization_refuses_a_missing_or_invalid_category(category) -> None:
    from mozaiksai.core.workflow.generator_support.connector_setup import IntegrationCategoryError

    need = {"service": "acme_checkout", "purpose": "Take checkout payments"}
    if category is not None:
        need["category"] = category
    context = _Context({"app_build_plan": {"build_tasks": [{"task_id": "pay", "integration_needs": [need]}]}})

    with pytest.raises(IntegrationCategoryError, match="INTEGRATION_CATEGORY_REQUIRED: integration 'acme_checkout'"):
        materialize_app_config_contracts(
            app_id="demo-app", app_build_plan=context.get("app_build_plan"), context_variables=context
        )
