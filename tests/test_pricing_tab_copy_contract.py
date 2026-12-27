"""Pricing tabs: one rule for which plans show, and the same copy fields everywhere.

A tab shows its ``plan_ids``; none listed means every plan, unless the tab is
``kind: add_on`` or sets ``show_plans: false``. ``entry_line``, ``strip``,
``faq`` and ``compare`` have the same shapes on a subscriptions.yaml group, a
page section, a page group and the chat-ui ``PricingCatalog`` props.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from mozaiksai.core.runtime.app import live_catalog
from mozaiksai.core.runtime.app.page_schema import PageSchemaValidationError, validate_page_schema
from mozaiksai.core.runtime.app.subscriptions_loader import (
    PlanDef,
    PricingCatalogGroupDef,
    SubscriptionsConfig,
)

ROOT = Path(__file__).resolve().parents[1]
FEATURE = "feature.module.reports.export_report"
COPY = {
    "entry_line": {"text": "Start free: explore first.", "action": {"label": "Start free", "href": "/signup"}},
    "strip": ["Cancel anytime", "Your plan runs to the end of the month you paid for"],
    "faq": [{"question": "Can I change plans?", "answer": "Yes, from billing."}],
    "compare": {"title": "Compare all features", "columns": ["team"], "rows": [
        {"label": "Your own domain", "note": "On every paid plan", "values": {"team": True, "free": False}},
        {"label": "AI usage", "values": {"team": "2M tokens a month"}},
    ]},
}


def _config(groups, default_group_id="apps"):
    return {
        "schema_version": "mozaiks.subscriptions.v1", "label": "Reports", "default_plan_id": "free",
        "plans": [
            {"plan_id": "free", "label": "Free", "capabilities": [FEATURE]},
            {"plan_id": "team", "label": "Team", "capabilities": [FEATURE],
             "price": {"amount_cents": 900, "currency": "usd", "interval": "month"}},
        ],
        "pricing_catalog": {"default_group_id": default_group_id, "groups": groups},
    }


def test_group_copy_and_show_plans_round_trip_through_subscriptions_yaml():
    groups = [
        {"group_id": "apps", "label": "Apps", "plan_ids": ["free", "team"], **COPY},
        {"group_id": "ai", "label": "AI", "kind": "service", "show_plans": False,
         "faq": [{"question": "What is AI usage?", "answer": "Included in every plan."}]},
    ]
    config = SubscriptionsConfig.model_validate(_config(groups))
    dumped = config.model_dump(mode="json", exclude_none=True)
    assert SubscriptionsConfig.model_validate(dumped).model_dump(mode="json", exclude_none=True) == dumped
    apps, ai = dumped["pricing_catalog"]["groups"]
    assert {key: apps[key] for key in COPY} == COPY
    assert (apps["show_plans"], ai["show_plans"], ai["plan_ids"]) == (True, False, [])


@pytest.mark.parametrize(("group", "message"), [
    ({"group_id": "ai", "label": "AI", "show_plans": False, "plan_ids": ["team"]}, "show_plans: false"),
    ({"group_id": "apps", "label": "Apps", "compare": {"rows": [{"label": "x", "values": {"gold": True}}]}},
     "compare references unknown plan_ids"),
    ({"group_id": "apps", "label": "Apps", "entry_line": {"text": "x", "action": {"label": "Go", "href": "https://x.test"}}},
     "href"),
    ({"group_id": "apps", "label": "Apps", "strip": ["a", "b", "c", "d", "e"]}, "strip"),
    ({"group_id": "apps", "label": "Apps", "faq": [{"question": "q"}]}, "answer"),
    ({"group_id": "apps", "label": "Apps", "banner": "extra"}, "banner"),
])
def test_subscriptions_yaml_rejects_malformed_tab_copy(group, message):
    with pytest.raises(ValidationError, match=message):
        SubscriptionsConfig.model_validate(_config([group]))


def _page(config):
    return {
        "schema_version": "mozaiks.app_page.v1", "name": "Pricing", "route": "/pricing", "title": "Pricing", "page_type": "landing",
        "layout": "full-width",
        "sections": [{"id": "plans", "primitive": "PricingCatalog", "config": {
            "title": "Plans", "plans": [{"plan_id": "free", "label": "Free"}, {"plan_id": "team", "label": "Team"}],
            **config,
        }}],
    }


def test_page_sections_and_page_groups_take_the_same_copy_shapes():
    page = _page({**COPY, "groups": [
        {"group_id": "apps", "label": "Apps", "plan_ids": ["team"], **COPY},
        {"group_id": "ai", "label": "AI", "kind": "service", "show_plans": False, "strip": ["Every plan includes AI usage"]},
    ]})
    validated = validate_page_schema(page, expected_name="Pricing")
    config = validated.sections[0].config
    assert config["groups"][1]["show_plans"] is False
    assert config["groups"][0]["faq"] == COPY["faq"]
    for bad in (
        {"groups": [{"group_id": "ai", "label": "AI", "show_plans": False, "plan_ids": ["team"]}]},
        {"entry_line": {"text": "x", "action": {"label": "Go", "action_type": "navigate", "href": "/signup"}}},
        {"groups": [{"group_id": "apps", "label": "Apps", "faq": [{"question": "q", "answer": "a", "extra": 1}]}]},
    ):
        with pytest.raises(PageSchemaValidationError):
            validate_page_schema(_page(bad), expected_name="Pricing")


def _publish_with_new_plan(groups, default_group_id):
    previous = SubscriptionsConfig.model_validate(_config(groups, default_group_id)).model_dump(mode="json")
    plans = [PlanDef.model_validate(plan) for plan in previous["plans"]]
    plans.append(PlanDef.model_validate({
        "plan_id": "annual", "label": "Annual", "capabilities": [FEATURE],
        "price": {"amount_cents": 9000, "currency": "usd", "interval": "year"},
    }))
    return {group["group_id"]: group for group in live_catalog._proposed(previous, plans)["pricing_catalog"]["groups"]}


def test_publisher_applies_the_same_rule_as_the_renderer():
    # A no-plans default tab never receives a published plan; the first plan tab does.
    groups = _publish_with_new_plan([
        {"group_id": "ai", "label": "AI", "kind": "service", "show_plans": False},
        {"group_id": "apps", "label": "Apps", "plan_ids": ["free", "team"]},
        {"group_id": "all", "label": "All plans"},
    ], default_group_id="ai")
    assert groups["ai"]["plan_ids"] == [] and groups["ai"]["show_plans"] is False
    assert groups["apps"]["plan_ids"] == ["free", "team", "annual"]
    # Empty plan_ids still means every plan, so it stays empty and shows the new one too.
    assert groups["all"]["plan_ids"] == []

    with pytest.raises(ValueError, match="pricing group for subscription plans"):
        _publish_with_new_plan([
            {"group_id": "ai", "label": "AI", "kind": "service", "show_plans": False},
        ], default_group_id="ai")


def test_generated_primitive_schema_lists_the_group_fields():
    schemas = json.loads((ROOT / "chat-ui/src/ui/page-renderer/primitive_schemas.json").read_text(encoding="utf-8"))
    properties = schemas["PricingCatalog"]["properties"]
    assert "show_plans?,entry_line?,strip?,faq?,compare?" in properties["groups"]
    for field in ("entry_line", "strip", "faq", "compare"):
        assert field in properties
    assert set(PricingCatalogGroupDef.model_fields) >= {"show_plans", "entry_line", "strip", "faq", "compare"}


def _v2(group):
    return {
        "schema_version": "mozaiks.subscriptions.v2", "label": "Multi-product SaaS", "default_product_id": "apps",
        "products": [{
            "product_id": "apps", "label": "Apps", "default_plan_id": "free",
            "plans": [{"plan_id": "free", "label": "Free"}, {"plan_id": "team", "label": "Team",
                       "price": {"amount_cents": 900, "currency": "usd", "interval": "month"}}],
            "pricing_catalog_group": group,
        }],
    }


def test_compare_names_declared_plans_on_every_path():
    stray = {"rows": [{"label": "Domain", "values": {"team": True, "not_declared": True}}]}
    stray_column = {"columns": ["not_declared"], "rows": [{"label": "Domain", "values": {"team": True}}]}
    good = {"rows": [{"label": "Domain", "values": {"team": True, "free": False}}]}

    # v2 product groups, which the assembled catalog is built from.
    for table in (stray, stray_column):
        with pytest.raises(ValidationError, match="compare references unknown plan_ids"):
            SubscriptionsConfig.model_validate(_v2({"group_id": "apps", "label": "Apps", "compare": table}))
    assembled = SubscriptionsConfig.model_validate(
        _v2({"group_id": "apps", "label": "Apps", "compare": good})
    ).assembled_pricing_catalog
    assert assembled is not None and assembled.groups[0].compare is not None

    # v2 root catalog and v1 groups.
    v2_root = {**_v2(None), "pricing_catalog": {"groups": [{"group_id": "apps", "label": "Apps", "compare": stray}]}}
    del v2_root["products"][0]["pricing_catalog_group"]
    with pytest.raises(ValidationError, match="compare references unknown plan_ids"):
        SubscriptionsConfig.model_validate(v2_root)
    with pytest.raises(ValidationError, match="compare references unknown plan_ids"):
        SubscriptionsConfig.model_validate(_config([{"group_id": "apps", "label": "Apps", "compare": stray_column}]))

    # Page sections and page groups name only the plans the section declares.
    for config in (
        {"compare": stray},
        {"groups": [{"group_id": "apps", "label": "Apps", "compare": stray}]},
        {"groups": [{"group_id": "apps", "label": "Apps", "compare": stray_column}]},
    ):
        with pytest.raises(PageSchemaValidationError):
            validate_page_schema(_page(config), expected_name="Pricing")
    validate_page_schema(_page({"groups": [{"group_id": "apps", "label": "Apps", "compare": good}]}), expected_name="Pricing")
    # A catalog read from an endpoint takes compare copy from subscriptions.yaml instead.
    endpoint_page = _page({"compare": good})
    endpoint_page["sections"][0]["config"].pop("plans")
    endpoint_page["sections"][0]["config"]["api_endpoint"] = "/api/modules/billing_portal/list_plans"
    with pytest.raises(PageSchemaValidationError):
        validate_page_schema(endpoint_page, expected_name="Pricing")


def test_retiring_a_plan_cleans_compare_copy_instead_of_refusing():
    groups = [{"group_id": "apps", "label": "Apps", "plan_ids": ["free", "team"], "compare": {
        "columns": ["free", "team"],
        "rows": [{"label": "Your own domain", "values": {"free": False, "team": True}}],
    }}]
    previous = SubscriptionsConfig.model_validate(_config(groups)).model_dump(mode="json")
    plans = [PlanDef.model_validate(plan) for plan in previous["plans"] if plan["plan_id"] != "team"]
    plans.append(PlanDef.model_validate({
        "plan_id": "annual", "label": "Annual", "capabilities": [FEATURE],
        "price": {"amount_cents": 9000, "currency": "usd", "interval": "year"},
    }))
    proposed = live_catalog._proposed(previous, plans)
    (apps,) = proposed["pricing_catalog"]["groups"]
    assert apps["plan_ids"] == ["free", "annual"]
    # The retired plan leaves the table; the new plan waits until the copy is edited.
    assert apps["compare"]["columns"] == ["free"]
    assert apps["compare"]["rows"][0]["values"] == {"free": False}

    # Every column retired: the table falls back to the tab's visible plans.
    only_team = [{**groups[0], "compare": {"columns": ["team"], "rows": [{"label": "x", "values": {"team": True}}]}}]
    previous = SubscriptionsConfig.model_validate(_config(only_team)).model_dump(mode="json")
    (apps,) = live_catalog._proposed(previous, plans)["pricing_catalog"]["groups"]
    assert apps["compare"]["columns"] is None and apps["compare"]["rows"][0]["values"] == {}

