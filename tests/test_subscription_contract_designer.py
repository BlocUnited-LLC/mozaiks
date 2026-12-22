from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig
from tests.factory_context import factory_context

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_ROOT = REPO_ROOT / "factory_app" / "workflows"
SUBSCRIPTION_WORKFLOW = WORKFLOWS_ROOT / "SubscriptionContractDesigner"


def _sample_design_surface_map() -> dict:
    return {"surfaces": [{
        "surface_id": "reports", "surface_kind": "module", "owner": "app",
        "owned_mutations": ["generate_report"],
    }]}


def _read_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    assert isinstance(data, dict)
    return data


def _workflow_text() -> str:
    parts: list[str] = []
    for path in SUBSCRIPTION_WORKFLOW.rglob("*"):
        if path.is_file() and path.suffix in {".yaml", ".py", ".md", ".jsx", ".js"}:
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def _sample_contract() -> dict:
    return {
        "agent_message": "Contract ready.",
        "contract_required": True,
        "rationale": "The app sells AI usage plans.",
        "plan_design_rationale": [
            {
                "source_context": "concept_blueprint",
                "signal": "The concept sells AI report generation with monthly usage budgets.",
                "decision": "Create free and pro plans with ai_tokens allowances.",
                "affected_plan_ids": ["free", "pro"],
                "affected_pricing_group_ids": ["platform", "ai_usage"],
            },
            {
                "source_context": "design_surface_map",
                "signal": "reports.generate_report is the approved AI action.",
                "decision": "Include limited report generation in Free and meter the action.",
                "affected_plan_ids": ["free", "pro"],
                "affected_pricing_group_ids": ["ai_usage"],
            },
        ],
        "app_id": "app_test",
        "app_name": "AI Reports",
        "subscription_config_file": {
            "schema_version": "mozaiks.subscriptions.v1",
            "label": "AI Reports Plans",
            "default_plan_id": "free",
            "token_wallets": [
                {
                    "wallet_id": "ai_tokens",
                    "label": "AI tokens",
                    "unit": "tokens",
                    "usage_meter_id": "ai_tokens",
                    "scope": "user",
                    "auto_debit_usage": True,
                    "allow_negative_balance": False,
                    "depleted_balance": {
                        "recovery_action": "top_up",
                        "billing_route": "/billing",
                        "top_up_route": "/billing",
                        "upgrade_route": "/pricing",
                        "contact_route": None,
                        "message": "Add tokens or upgrade to keep generating reports.",
                    },
                }
            ],
            "top_up_products": [
                {
                    "product_id": "ai_tokens_10k",
                    "label": "10K AI tokens",
                    "wallet_id": "ai_tokens",
                    "token_amount": 10000,
                    "price": {
                        "amount_cents": 500,
                        "currency": "usd",
                        "display": "$5",
                    },
                    "description": "One-time report generation token pack.",
                    "active": True,
                }
            ],
            "add_on_products": [
                {
                    "add_on_id": "priority_review",
                    "label": "Priority Review",
                    "description": "One-time expert review for a generated report.",
                    "kind": "service",
                    "billing_mode": "one_time",
                    "price": {
                        "amount_cents": 2500,
                        "currency": "usd",
                        "display": "$25",
                        "interval": "one_time",
                    },
                    "required_feature": "module.reports.generate_report",
                    "capability_groups": ["reports"],
                    "duration_days": None,
                    "active": True,
                }
            ],
            "usage_charge_policies": [
                {
                    "meter_id": "ai_tokens",
                    "label": "AI usage",
                    "source": "runtime_llm_usage",
                    "basis": "provider_cost_usd",
                    "markup_percent": 35,
                    "unit_price_usd_per_1k": None,
                    "minimum_charge_usd": 0,
                    "rounding": "cent",
                }
            ],
            "pricing_catalog": {
                "default_group_id": "platform",
                "groups": [
                    {
                        "group_id": "platform",
                        "label": "Platform",
                        "description": "Core report workspace access.",
                        "kind": "subscription",
                        "plan_ids": ["free", "pro"],
                        "capability_groups": ["reports"],
                        "add_on_ids": [],
                    },
                    {
                        "group_id": "ai_usage",
                        "label": "AI Usage",
                        "description": "Included monthly AI report analysis tokens.",
                        "kind": "service",
                        "plan_ids": ["free", "pro"],
                        "capability_groups": ["ai_tokens"],
                        "add_on_ids": [],
                    },
                    {
                        "group_id": "services",
                        "label": "Services",
                        "description": "Optional report services.",
                        "kind": "add_on",
                        "plan_ids": [],
                        "capability_groups": ["reports"],
                        "add_on_ids": ["priority_review"],
                    },
                ],
            },
            "plans": [
                {
                    "plan_id": "free",
                    "label": "Free",
                    "description": "Trial plan.",
                    "included_features": ["module.reports.generate_report"],
                    "usage_limits": [
                        {
                            "meter_id": "ai_tokens",
                            "label": "AI tokens",
                            "unit": "tokens",
                            "monthly_limit": 10000,
                            "feature_id": "module.reports.generate_report",
                        }
                    ],
                    "token_allowances": [
                        {
                            "wallet_id": "ai_tokens",
                            "amount": 10000,
                            "cadence": "monthly",
                            "label": "Monthly AI tokens",
                        }
                    ],
                },
                {
                    "plan_id": "pro",
                    "label": "Pro",
                    "description": "Paid plan.",
                    "included_features": ["module.reports.generate_report"],
                    "usage_limits": [],
                    "token_allowances": [
                        {
                            "wallet_id": "ai_tokens",
                            "amount": 250000,
                            "cadence": "monthly",
                            "label": "Monthly AI tokens",
                        }
                    ],
                },
            ],
        },
        "metering_declarations": [
            {
                "surface_type": "module_action",
                "surface_id": "reports",
                "action_id": "generate_report",
                "wallet_id": "ai_tokens",
                "scope": "user",
                "enforcement": "reserve_then_commit",
                "estimate": 20000,
                "idempotency_key_source": "request_id",
            }
        ],
        "page_surface_requirements": [
            {
                "page_id": "usage",
                "route": "/usage",
                "purpose": "Show current token balance and usage.",
                "required_runtime_endpoints": ["/api/me/usage", "/api/me/tokens"],
            }
        ],
        "app_generator_instructions": [],
        "validation_notes": [],
        "forbidden_outputs": [],
    }


def test_subscription_contract_designer_is_registered_before_generators() -> None:
    registry = json.loads(
        (WORKFLOWS_ROOT / "extended_orchestration" / "extension_registry.json").read_text(
            encoding="utf-8"
        )
    )
    workflow_ids = {item["id"] for item in registry["workflows"]}
    assert "SubscriptionContractDesigner" in workflow_ids

    graph = registry["artifact_dependency_graph"]
    assert graph["subscription_contract"] == ["concept", "design_docs"]
    assert "subscription_contract" in graph["workflow_bundle"]
    assert "subscription_contract" in graph["app_bundle"]

    build = next(item for item in registry["workflow_sequences"] if item["id"] == "build")
    ordered = [
        workflow
        for step in build["steps"]
        for workflow in step.get("workflows", [])
    ]
    assert ordered.index("DesignDocs") < ordered.index("SubscriptionContractDesigner")
    assert ordered.index("SubscriptionContractDesigner") < ordered.index("AgentGenerator")
    assert ordered.index("SubscriptionContractDesigner") < ordered.index("AppGenerator")
    assert "subscription_contract" in build["affected_declarative_families"]


def test_subscription_contract_fallback_queries_use_artifact_version_fields() -> None:
    for workflow_name in ("AgentGenerator", "AppGenerator"):
        context = yaml.safe_load(
            (WORKFLOWS_ROOT / workflow_name / "context_variables.yaml").read_text(
                encoding="utf-8"
            )
        )
        query = context["definitions"]["subscription_contract_artifact"]["source"][
            "query_template"
        ]

        assert query["build_family"] == "subscription_contract"
        assert query["build_key"] == "subscription_contract"
        assert "artifact_kind" not in query
        assert "artifact_key" not in query


def test_subscription_contract_designer_pack_is_host_agnostic() -> None:
    text = _workflow_text().lower()
    assert "mozaikspay" not in text
    assert "managed_billing" not in text
    assert "hosted billing" not in " ".join(text.split())


def test_review_edit_base_is_private_and_only_the_tool_can_set_it():
    from mozaiksai.core.workflow.context.authority import build_context_authority_policy

    context = _read_yaml(SUBSCRIPTION_WORKFLOW / "context_variables.yaml")
    policy = build_context_authority_policy(
        workflow_name="SubscriptionContractDesigner", definitions=context["definitions"],
    )
    key = "subscription_contract_edit_base"
    assert context["definitions"][key]["model_visible"] is False
    assert policy.can_write(key, writer_id="deterministic_tool")
    for writer in ("caller_input", "agent_text", "structured_output", "transition_router"):
        assert not policy.can_write(key, writer_id=writer)


def test_subscription_contract_designer_schema_supports_semantic_pricing_catalog() -> None:
    structured_outputs = _read_yaml(SUBSCRIPTION_WORKFLOW / "structured_outputs.yaml")
    models = structured_outputs["models"]

    assert "PricingCatalog" in models
    assert "PricingCatalogGroup" in models
    assert "PlanDesignRationale" in models
    assert "UsageChargePolicy" in models
    assert "TokenWalletRecovery" in models
    assert "TokenTopUpProduct" in models
    assert "TokenTopUpPrice" in models
    assert "AddOnProduct" in models
    assert "AddOnProductPrice" in models

    subscription_fields = models["SubscriptionConfigDesign"]["fields"]
    assert subscription_fields["pricing_catalog"]["variants"] == ["PricingCatalog", "null"]
    assert subscription_fields["usage_charge_policies"]["items"] == "UsageChargePolicy"
    assert subscription_fields["top_up_products"]["items"] == "TokenTopUpProduct"
    assert subscription_fields["add_on_products"]["items"] == "AddOnProduct"
    assert models["TokenWallet"]["fields"]["depleted_balance"]["variants"] == ["TokenWalletRecovery", "null"]
    assert models["TokenTopUpProduct"]["fields"]["price"]["type"] == "TokenTopUpPrice"
    assert models["AddOnProduct"]["fields"]["price"]["variants"] == ["AddOnProductPrice", "null"]
    assert "required_feature" in models["AddOnProduct"]["fields"]
    assert "required_capability" not in models["AddOnProduct"]["fields"]
    assert "included_features" in models["SubscriptionPlan"]["fields"]
    assert "capabilities" not in models["SubscriptionPlan"]["fields"]
    assert "feature_id" in models["UsageLimit"]["fields"]
    assert "capability_id" not in models["UsageLimit"]["fields"]

    output_fields = models["SubscriptionContractOutput"]["fields"]
    assert output_fields["plan_design_rationale"]["items"] == "PlanDesignRationale"
    assert "module_contract_updates" not in output_fields
    assert "workflow_contract_updates" not in output_fields
    assert "code_files" not in output_fields


def test_subscription_contract_designer_prompt_maps_plans_to_upstream_context() -> None:
    agents_text = (SUBSCRIPTION_WORKFLOW / "agents.yaml").read_text(encoding="utf-8")

    assert "[SEMANTIC PLAN REASONING]" in agents_text
    assert "concept_blueprint" in agents_text
    assert "design_surface_map" in agents_text
    assert "experience_spec" in agents_text
    assert "builder_options" in agents_text
    assert "pricing_catalog.groups are display metadata" in agents_text
    assert "Do not create pricing.yaml" in agents_text
    assert "usage_charge_policies" in agents_text
    assert "markup_percent" in agents_text
    assert "provider-cost estimates" in agents_text
    assert "plan_design_rationale" in agents_text
    assert "Do not emit token_wallets" in agents_text
    assert "access only" in agents_text
    assert "add_on_products" in agents_text
    assert "pricing_catalog.groups[].add_on_ids" in agents_text
    assert "[APPROVED PRICING FEATURE INVENTORY]" in agents_text
    assert "module.tasks.create_task" in agents_text
    assert "module.tasks.summarize_tasks" in agents_text
    assert "monthly_limit: 25" in agents_text
    assert "Do not write" in agents_text


def test_subscription_contract_designer_exposes_review_ui() -> None:
    orchestrator = _read_yaml(SUBSCRIPTION_WORKFLOW / "orchestrator.yaml")
    tools = _read_yaml(SUBSCRIPTION_WORKFLOW / "tools.yaml")
    ui_config = _read_yaml(SUBSCRIPTION_WORKFLOW / "ui_config.yaml")
    ui_index = (SUBSCRIPTION_WORKFLOW / "ui" / "index.js").read_text(encoding="utf-8")
    ui_source = (
        SUBSCRIPTION_WORKFLOW
        / "ui"
        / "SubscriptionContractDesigner"
        / "SubscriptionContractReview.jsx"
    ).read_text(encoding="utf-8")

    assert orchestrator["human_in_the_loop"] is True
    assert "ContractDesignerAgent" in ui_config["visual_agents"]
    tool = tools["tools"][0]
    assert tool["function"] == "save_subscription_contract"
    assert tool["tool_type"] == "UI_Tool"
    assert tool["ui"]["component"] == "SubscriptionContractReview"
    assert tool["ui"]["mode"] == "artifact"
    assert tool["ui_contract"]["payload_schema"]["properties"]["selected_features_by_plan"]["type"] == "object"
    assert tool["ui_contract"]["actions_schema"][0]["id"] == "confirm"
    assert "SubscriptionContractReview" in ui_index
    assert "Confirm Subscription Plan Contract" in ui_source
    assert "matches what the user wants" in ui_source
    assert "does not charge anyone" in ui_source
    assert "Add-on products" in ui_source
    assert "Included features" in ui_source
    assert "selected_features_by_plan" in ui_source
    assert "Usage limits (display only)" in ui_source
    assert "Validation Notes" in ui_source
    assert "payload.validation_notes" in ui_source
    assert "Request Changes" in ui_source
    assert "canRequestChanges" in ui_source


def test_appgenerator_and_agentgenerator_receive_subscription_contract_context() -> None:
    app_context = _read_yaml(WORKFLOWS_ROOT / "AppGenerator" / "context_variables.yaml")
    agent_context = _read_yaml(WORKFLOWS_ROOT / "AgentGenerator" / "context_variables.yaml")
    app_middleware = _read_yaml(WORKFLOWS_ROOT / "AppGenerator" / "middleware.yaml")
    agent_middleware = _read_yaml(WORKFLOWS_ROOT / "AgentGenerator" / "middleware.yaml")

    assert "subscription_contract" in app_context["definitions"]
    assert "subscription_contract_artifact" in app_context["definitions"]
    assert "subscription_contract" in agent_context["definitions"]
    assert "subscription_contract_artifact" in agent_context["definitions"]

    assert "subscription_contract" in app_context["agents"]["AppPlanAgent"]["variables"]
    assert "subscription_contract" in app_context["agents"]["AppSchemaAgent"]["variables"]
    assert "subscription_contract" in app_context["agents"]["ConfigMiddlewareAgent"]["variables"]
    assert "subscription_contract" in agent_context["agents"]["PatternAgent"]["variables"]
    assert "subscription_contract" in agent_context["agents"]["WorkflowBundleBuilderAgent"]["variables"]

    rendered_app_middleware = yaml.safe_dump(app_middleware)
    rendered_agent_middleware = yaml.safe_dump(agent_middleware)
    assert "../_shared/subscription_contract_context.py" in rendered_app_middleware
    assert "../_shared/subscription_contract_context.py" in rendered_agent_middleware


def test_subscription_context_injection_preserves_plan_design_reasoning() -> None:
    from factory_app.workflows._shared.subscription_contract_context import _trim_contract
    from factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract import (
        normalize_subscription_contract,
    )

    normalized = normalize_subscription_contract(
        _sample_contract(), {"design_surface_map": _sample_design_surface_map()},
    )
    trimmed = _trim_contract(normalized)

    assert "plan_design_rationale" in trimmed
    assert trimmed["plan_design_rationale"][0]["source_context"] == "concept_blueprint"
    assert trimmed["subscription_config_file"]["pricing_catalog"]["groups"][0]["group_id"] == "platform"
    assert trimmed["subscription_config_file"]["usage_charge_policies"][0]["markup_percent"] == 35
    assert trimmed["subscription_config_file"]["top_up_products"][0]["product_id"] == "ai_tokens_10k"
    assert trimmed["subscription_config_file"]["top_up_products"][0]["price"]["amount_cents"] == 500
    assert trimmed["subscription_config_file"]["add_on_products"][0]["add_on_id"] == "priority_review"
    assert trimmed["subscription_config_file"]["pricing_catalog"]["groups"][2]["add_on_ids"] == ["priority_review"]
    assert trimmed["subscription_config_file"]["token_wallets"][0]["depleted_balance"]["recovery_action"] == "top_up"
    assert trimmed["selected_features_by_plan"] == {
        "free": ["module.reports.generate_report"],
        "pro": ["module.reports.generate_report"],
    }


def test_appgenerator_writes_subscriptions_yaml_without_a_task() -> None:
    file_contracts = _read_yaml(REPO_ROOT / "factory_app" / "build_context" / "AppGenerator" / "file_contracts.yaml")
    structured_outputs = _read_yaml(WORKFLOWS_ROOT / "AppGenerator" / "structured_outputs.yaml")
    agents_text = (WORKFLOWS_ROOT / "AppGenerator" / "agents.yaml").read_text(encoding="utf-8")

    # Assembly writes config/subscriptions.yaml from the approved contract; no agent authors it.
    assert "subscription_config" not in file_contracts["task_contracts"]
    task_types = structured_outputs["models"]["AppBuildTask"]["fields"]["task_type"]["values"]
    assert "subscription_config" not in task_types
    modes = structured_outputs["models"]["ConfigMiddlewareOutput"]["fields"]["mode"]["values"]
    assert "subscription_config" not in modes
    assert "task_type: subscription_config" not in agents_text
    assert "current_build_task_type == \"subscription_config\"" not in agents_text
    assert "plan no task for `config/subscriptions.yaml`" in agents_text
    # The planner still reads these contract fields to plan billing surfaces.
    assert "top_up_products" in agents_text
    assert "add_on_products" in agents_text
    assert "action gates from the approved plan feature selections" in agents_text
    assert "Omit `entitlement_gate`; deterministic code applies approved subscription decisions." in agents_text
    assert "entitlement_gate" not in structured_outputs["models"]["ModuleAction"]["fields"]
    assert "Treat the action list in `current_build_task.initial_message` as a closed contract" in agents_text
    assert "Use `generate_report`, not `backend.handler:generate_report`" in agents_text
    assert "Do not invent events from action verbs" in agents_text
    assert "`module_contract` must be a `ModuleContractBundle` wrapper" in agents_text
    assert "`module_contract.module_yaml` must use the runtime loader shape exactly" in agents_text
    assert "`input_schema` and `output_schema` must be typed `JsonSchemaContract` objects" in agents_text
    assert "`properties` is a finite typed list" in agents_text
    assert "an array with `items_type: object` requires nonempty `items_properties`" in agents_text
    assert "Never set an action's `input_schema` or `output_schema` to null" in agents_text
    assert "`permissions`, `actions`, and `capabilities` are top-level siblings" in agents_text
    assert "Capabilities do not use `id` or `grants`" in agents_text
    assert "Supply each contract once in its typed field" in agents_text
    assert "Also serialize the typed contract to `code_files`" not in agents_text
    assert "belongs inside that action's `actions` entry" in agents_text
    assert "Always include `agent_message` as a required top-level string in every mode" in agents_text
    assert "/api/me/usage" in agents_text
    assert "/api/me/tokens" in agents_text
    assert "/api/modules/billing_portal/*" in agents_text


def test_app_build_plan_releases_a_task_that_owns_subscriptions_yaml() -> None:
    """Assembly writes the file, so a task that lists it loses the path; one left empty is dropped."""
    from factory_app.workflows.AppGenerator.tools.app_build_plan import app_build_plan

    class Context:
        def __init__(self) -> None:
            self.data = {"subscription_contract": {"contract_required": True}}

        def set(self, key: str, value) -> None:
            self.data[key] = value

        def get(self, key: str, default=None):
            return self.data.get(key, default)

    def task(task_id: str, owned_paths: list[str], depends_on: list[str]) -> dict:
        return {
            "task_id": task_id, "task_type": "service_foundation", "capability_pack_id": None,
            "surface_id": "app_services", "surface_kind": "external_integration",
            "execution_target": "app_bundle", "initial_agent": "ConfigMiddlewareAgent",
            "description": "Emit app service config.", "initial_message": "Emit services/config.py.",
            "owned_paths": owned_paths, "depends_on": depends_on, "acceptance_criteria": [],
        }

    context = Context()
    app_build_plan(
        AppBuildPlan={
            "agent_message": "Plan ready.",
            "app_kind": "saas",
            "pages": [{"name": "Usage", "route": "/usage", "purpose": "Review usage and token balances."}],
            "monetization_provider": "entitlement_dispatch",
            "capability_packs": [{"capability_pack_id": "entitlement_dispatch", "capability_source": "generated_module"}],
            "build_tasks": [
                task("only_subscriptions", ["config/subscriptions.yaml"], []),
                task("services", ["services/config.py", "config/subscriptions.yaml"], ["only_subscriptions"]),
            ],
            "generation_order": ["only_subscriptions", "services"],
        },
        context_variables=context,
    )

    assert context.get("app_plan_ready") is True
    plan = context.get("app_build_plan")
    assert [(t["task_id"], t["owned_paths"], t["depends_on"]) for t in plan["build_tasks"]] == [
        ("services", ["services/config.py"], []),
    ]
    assert plan["generation_order"] == ["services"]


def test_agentgenerator_preserves_workflow_metering_without_selling_workflow_features() -> None:
    agents_text = (WORKFLOWS_ROOT / "AgentGenerator" / "agents.yaml").read_text(encoding="utf-8")

    assert "read its authored metering_declarations" in agents_text
    assert "Workflow features are unavailable for" in agents_text
    assert "do not invent a" in agents_text
    assert "must not implement reserve/commit logic" in agents_text
    assert "OSS runtime token wallet primitives" in agents_text


def _designer_reply(output):
    from mozaiksai.core.workflow.outputs.runtime_validation import validate_agent_structured_output
    from mozaiksai.core.workflow.outputs.structured import build_models_from_config

    spec = _read_yaml(SUBSCRIPTION_WORKFLOW / "structured_outputs.yaml")
    models = build_models_from_config(spec["models"], exact_model_ids=frozenset(spec["models"]))
    registry = {agent: models[model] for agent, model in spec["registry"].items()}
    return validate_agent_structured_output(
        agent_name="ContractDesignerAgent", reply=output, structured_registry=registry,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize(
    "price",
    [None, {"amount_cents": 1800, "currency": "usd", "interval": "month", "display": "Member rate"}],
)
async def test_save_subscription_contract_validates_and_persists_provider_neutral_config(
    monkeypatch: pytest.MonkeyPatch, read_only: bool, price: dict | None,
) -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    persisted: dict = {}
    review_payload: dict = {}

    async def _fake_persist_summary_artifact(**kwargs):
        persisted.update(kwargs)
        return SimpleNamespace(id="av_subscription_contract")

    monkeypatch.setattr(module, "persist_summary_artifact", _fake_persist_summary_artifact)

    async def _fake_use_ui_tool(*args, **kwargs):
        review_payload.update(args[1])
        return {"action": "confirm", "approved": True, "status": "approved"}

    monkeypatch.setattr(module, "use_ui_tool", _fake_use_ui_tool)
    context = {
        **factory_context({"app_id": "app_test"}),
        "design_surface_map": _sample_design_surface_map(),
        "chat_id": "chat_1",
        "user_id": "user_1",
        "structured_output": _sample_contract(),
    }

    if price is not None:
        context["structured_output"]["subscription_config_file"]["plans"][1]["price"] = price
    if read_only:
        from tests.factory_export_fixture import summary_record

        payload = {
            "surface_map": context["design_surface_map"], "experience_spec": {"pages": []},
            "access_policy_review": {"status": "not_required", "target_app_id": "app_test",
                                     "build_id": context["run_build_binding"]["build_id"]},
        }
        design = summary_record("design_docs", payload, app="app_test", user="user_1")
        context.update(design_docs_artifact_version_id=design.id, experience_spec=payload["experience_spec"])
        # Loading another workflow's tools reloads the shared helpers, so a fresh import of
        # subscription_contract_context can differ from the copy the save tool calls. Patch that copy.
        monkeypatch.setitem(module.subscription_design_context.__globals__, "get_artifact_store", lambda: SimpleNamespace(
            get_build_record=AsyncMock(return_value=design)))
    reply = _designer_reply(context["structured_output"])
    assert reply.validation_passed, reply.error
    context["structured_output"] = reply.structured_data
    if read_only:
        from mozaiksai.core.workflow.context.frozen import freeze
        context["structured_output"] = freeze(context["structured_output"])
    result = await module.save_subscription_contract(context)

    assert result["success"] is True
    assert result["review_status"] == "confirmed"
    assert context["subscription_contract"]["contract_required"] is True
    assert context["subscription_contract"]["user_confirmed"] is True
    assert context["subscription_contract_review_status"] == "confirmed"
    assert context["subscription_contract_files"][0]["filename"] == "config/subscriptions.yaml"
    parsed = yaml.safe_load(context["subscription_contract_files"][0]["content"])
    config = SubscriptionsConfig.model_validate(parsed)
    assert config.token_wallets[0].wallet_id == "ai_tokens"
    assert config.token_wallets[0].depleted_balance is not None
    assert config.token_wallets[0].depleted_balance.recovery_action == "top_up"
    assert config.top_up_products[0].product_id == "ai_tokens_10k"
    assert config.top_up_products[0].price.amount_cents == 500
    assert config.top_up_products[0].price.currency == "usd"
    assert config.add_on_products[0].add_on_id == "priority_review"
    assert config.add_on_products[0].price is not None
    assert config.add_on_products[0].price.amount_cents == 2500
    assert config.pricing_catalog is not None
    assert config.pricing_catalog.default_group_id == "platform"
    assert config.pricing_catalog.groups[1].group_id == "ai_usage"
    assert config.usage_charge_policies[0].markup_percent == 35
    from factory_app.workflows.AppGenerator.tools.materialize_app_config_contracts import (
        _materialize_subscriptions_yaml,
    )

    rendered = _materialize_subscriptions_yaml(context_variables=context)
    assert SubscriptionsConfig.model_validate(yaml.safe_load(rendered)) == config
    assert config.plans[0].price is None
    if price is not None:
        assert config.plans[1].price.model_dump() == price
        assert review_payload["plans"][1]["price"] == price
    else:
        assert config.plans[1].price is None
    assert config.plans[1].token_allowances[0].amount == 250000
    assert config.plans[0].capabilities == ["feature.module.reports.generate_report"]
    assert config.plans[0].usage_limits[0].capability_id == "feature.module.reports.generate_report"
    assert config.add_on_products[0].required_capability == "feature.module.reports.generate_report"
    assert context["subscription_contract"]["selected_features_by_plan"]["free"] == [
        "module.reports.generate_report"
    ]
    assert context["subscription_contract"]["module_contract_updates"] == [{
        "module_id": "reports", "action_id": "generate_report",
        "entitlement_gate": None,
        "metering": _sample_contract()["metering_declarations"][0],
    }]
    assert review_payload["selected_features_by_plan"] == context["subscription_contract"]["selected_features_by_plan"]
    assert context["subscription_contract"]["plan_design_rationale"][0]["source_context"] == "concept_blueprint"

    assert persisted["artifact_kind"] == "subscription_contract"
    assert persisted["artifact_key"] == "subscription_contract"
    assert context["subscription_contract_artifact_version_id"] == "av_subscription_contract"
    assert persisted["input_artifact_kinds"] == (("concept",) if read_only else ("concept", "design_docs"))
    assert persisted["canonical_inputs_version"] == ({"design_docs": context["design_docs_artifact_version_id"]} if read_only else None)


@pytest.mark.asyncio
async def test_save_subscription_contract_blocks_downstream_context_when_review_requests_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    async def _fake_persist_summary_artifact(**kwargs):
        raise AssertionError("unconfirmed subscription contracts must not be persisted")

    async def _fake_use_ui_tool(*args, **kwargs):
        return {
            "action": "request_changes",
            "approved": False,
            "status": "changes_requested",
            "requested_changes": "Make the free plan access-only.",
        }

    monkeypatch.setattr(module, "persist_summary_artifact", _fake_persist_summary_artifact)
    monkeypatch.setattr(module, "use_ui_tool", _fake_use_ui_tool)

    context = {
        **factory_context({"app_id": "app_test"}),
        "design_surface_map": _sample_design_surface_map(),
        "chat_id": "chat_1",
        "user_id": "user_1",
        "structured_output": _sample_contract(),
    }

    result = await module.save_subscription_contract(context)

    assert result["success"] is False
    assert result["review_status"] == "review_changes"
    assert "error" not in result
    assert result["requested_changes"] == "Make the free plan access-only."
    assert context["subscription_contract"] is None
    assert context["subscription_contract_files"] == []
    assert context["subscription_contract_review_status"] == "review_changes"


@pytest.mark.parametrize(
    "field,value", [("amount_cents", 0), ("currency", "US"), ("interval", "forever"), ("provider_price_id", "private")],
)
def test_invalid_recurring_price_is_rejected_before_review(field, value) -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract import (
        normalize_subscription_contract,
    )

    output = _sample_contract()
    price = {"amount_cents": 1800, "currency": "usd", "interval": "month", field: value}
    output["subscription_config_file"]["plans"][1]["price"] = price
    reply = _designer_reply(output)
    if field in {"provider_price_id", "interval"}:
        assert not reply.validation_passed
        assert field in reply.error
    else:
        assert reply.validation_passed
        with pytest.raises(ValueError, match=field):
            normalize_subscription_contract(reply.structured_data, {"design_surface_map": _sample_design_surface_map()})


@pytest.mark.asyncio
async def test_priced_contract_cannot_be_saved_without_owner_review(monkeypatch) -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    output = _sample_contract()
    output["subscription_config_file"]["plans"][1]["price"] = {"amount_cents": 1800}
    persist = AsyncMock()
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    context = {
        **factory_context({"app_id": "app_test"}),
        "structured_output": output,
        "design_surface_map": _sample_design_surface_map(),
        "coding_participation": "autonomous",
    }
    result = await module.save_subscription_contract(context)
    assert result["review_status"] == "blocked"
    assert context["subscription_contract"] is None
    assert context["subscription_contract_files"] == []
    persist.assert_not_awaited()


def test_transition_graph_routes_owner_edits_and_repairs_back_to_designer() -> None:
    graph = _read_yaml(SUBSCRIPTION_WORKFLOW / "transition_graph.yaml")
    rules = graph["transition_rules"]

    loop_back = {
        rule["condition_value"]
        for rule in rules
        if rule["source_agent"] == rule["target_agent"] == "ContractDesignerAgent"
        and rule["transition_type"] == "condition"
        and rule["condition_type"] == "context_equals"
        and rule["condition_key"] == "subscription_contract_review_status"
        and rule["transition_target"] == "AgentTarget"
    }
    assert loop_back == {"changes_requested", "review_changes"}

    terminate = [
        rule
        for rule in rules
        if rule["source_agent"] == "ContractDesignerAgent" and rule["target_agent"] == "terminate"
    ]
    assert terminate, "designer must still terminate once review is not requesting changes"

    # The declared rules must compile into a valid AG2 TransitionGraph.
    from mozaiksai.core.workflow.execution.network_graph import (
        compile_transition_rules_to_graph,
    )

    compiled = compile_transition_rules_to_graph(
        rules,
        initial_agent_name="ContractDesignerAgent",
        agent_id_by_name={"ContractDesignerAgent": "contract_designer"},
    )
    assert compiled is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["review", "persistence"])
async def test_subscription_save_does_not_publish_success_after_dependency_failure(monkeypatch, failure):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    async def review(*_args, **_kwargs):
        if failure == "review":
            raise module.UIToolError("review transport unavailable")
        return {"action": "confirm", "approved": True}

    async def persist(**_kwargs):
        if failure == "review":
            raise AssertionError("must not save before review")
        raise RuntimeError("artifact store unavailable")

    monkeypatch.setattr(module, "use_ui_tool", review)
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    context = {
        **factory_context({"app_id": "app_test"}), "design_surface_map": _sample_design_surface_map(),
        "chat_id": "chat", "structured_output": _sample_contract(),
    }
    with pytest.raises((module.UIToolError, RuntimeError), match="unavailable"):
        await module.save_subscription_contract(context)
    assert not context.get("subscription_contract")
    assert context.get("subscription_contract_review_status") != "confirmed"


def _generator_agent_stub(name: str, context: dict) -> SimpleNamespace:
    agent = SimpleNamespace(
        name=name,
        context_variables=SimpleNamespace(data=context),
        system_message="base",
    )

    def update_system_message(message):
        agent.system_message = message

    agent.update_system_message = update_system_message
    return agent


@pytest.mark.parametrize("review_status", ["changes_requested", "review_changes"])
def test_inject_subscription_contract_context_raises_on_unapproved_changes_requested(review_status) -> None:
    from factory_app.workflows._shared.subscription_contract_context import (
        inject_subscription_contract_context,
    )

    agent = _generator_agent_stub(
        "AppPlanAgent",
        {
            "subscription_contract": None,
            "subscription_contract_review_status": review_status,
        },
    )

    with pytest.raises(RuntimeError, match="requested changes"):
        inject_subscription_contract_context(agent, [])


def test_inject_subscription_contract_context_noop_without_contract_or_rejection() -> None:
    from factory_app.workflows._shared.subscription_contract_context import (
        inject_subscription_contract_context,
    )

    agent = _generator_agent_stub("AppPlanAgent", {})
    inject_subscription_contract_context(agent, [])
    assert agent.system_message == "base"


def test_inject_subscription_contract_context_ignores_rejection_for_untargeted_agents() -> None:
    from factory_app.workflows._shared.subscription_contract_context import (
        inject_subscription_contract_context,
    )

    agent = _generator_agent_stub(
        "SomeOtherAgent",
        {
            "subscription_contract": None,
            "subscription_contract_review_status": "changes_requested",
        },
    )
    inject_subscription_contract_context(agent, [])
    assert agent.system_message == "base"


def test_subscription_contract_normalizer_rejects_hosted_product_terms() -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract import (
        normalize_subscription_contract,
    )

    contract = _sample_contract()
    contract["app_generator_instructions"] = [
        {"target": "AppPlanAgent", "instruction": "Call managed_billing.create_plan_catalog."}
    ]

    with pytest.raises(ValueError, match="provider-neutral"):
        normalize_subscription_contract(contract, {"design_surface_map": _sample_design_surface_map()})


def test_operator_exclusions_are_neutral_but_plan_content_stays_strict() -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract import (
        normalize_subscription_contract,
    )

    design = {"design_surface_map": _sample_design_surface_map()}
    proposal = _sample_contract()
    proposal["forbidden_outputs"] = ["hosted billing internals", "custom checkout"]
    contract = normalize_subscription_contract(proposal, design)
    assert "operator billing internals" in contract["forbidden_outputs"]
    assert "custom checkout" in contract["forbidden_outputs"]
    assert "hosted billing" not in json.dumps(contract)
    proposal["subscription_config_file"]["plans"][1]["label"] = "Hosted billing"
    with pytest.raises(ValueError, match="provider-neutral") as exc:
        normalize_subscription_contract(proposal, design)
    assert "hosted billing" not in str(exc.value).lower()


def test_subscription_contract_allows_access_only_saas_without_token_wallets() -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract import (
        normalize_subscription_contract,
    )

    contract = _sample_contract()
    contract["rationale"] = "The app sells paid access tiers but no AI credits or quotas."
    contract["metering_declarations"] = []
    config = contract["subscription_config_file"]
    config.pop("token_wallets", None)
    config.pop("top_up_products", None)
    config.pop("add_on_products", None)
    config.pop("usage_charge_policies", None)
    for plan in config["plans"]:
        plan["usage_limits"] = []
        plan["token_allowances"] = []

    normalized = normalize_subscription_contract(contract, {"design_surface_map": _sample_design_surface_map()})

    parsed = normalized["subscription_config_file"]
    assert "token_wallets" not in parsed
    assert "top_up_products" not in parsed
    assert "add_on_products" not in parsed
    assert "usage_charge_policies" not in parsed
    assert all("token_allowances" not in plan for plan in parsed["plans"])
    assert all("usage_limits" not in plan for plan in parsed["plans"])
    assert parsed["plans"][1]["capabilities"] == ["feature.module.reports.generate_report"]


def test_subscription_contract_rejects_token_wallets_without_usage_credit_or_quota_intent() -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract import (
        normalize_subscription_contract,
    )

    contract = _sample_contract()
    contract["metering_declarations"] = []
    config = contract["subscription_config_file"]
    config.pop("top_up_products", None)
    config.pop("usage_charge_policies", None)
    for plan in config["plans"]:
        plan["usage_limits"] = []

    with pytest.raises(ValueError, match="token_wallets are only valid"):
        normalize_subscription_contract(contract, {"design_surface_map": _sample_design_surface_map()})


def _normalize(config: dict) -> dict:
    from factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract import (
        normalize_subscription_contract,
    )

    contract = _sample_contract()
    contract["subscription_config_file"] = config
    return normalize_subscription_contract(
        contract, {"design_surface_map": _sample_design_surface_map()},
    )["subscription_config_file"]


def test_designer_schema_does_not_offer_an_assignment_store() -> None:
    """The store is the writer/reader contract, not a design decision.

    Structured outputs are exact, so a field missing from the schema cannot be
    generated at all.
    """
    structured_outputs = _read_yaml(SUBSCRIPTION_WORKFLOW / "structured_outputs.yaml")
    assert "assignment_store" not in structured_outputs["models"]["SubscriptionConfigDesign"]["fields"]
    assert "AssignmentStore" not in structured_outputs["models"]
    assert "BillingRevisionField" not in structured_outputs["models"]


def test_normalization_writes_the_constructed_store() -> None:
    from factory_app.workflows._shared.subscription_contract_context import (
        subscription_assignment_store,
    )

    contract = _sample_contract()
    normalized = _normalize(contract["subscription_config_file"])

    assert normalized["assignment_store"] == subscription_assignment_store()
    assert normalized["assignment_store"]["active_statuses"] == ["active", "pending", "trialing"]
    assert normalized["assignment_store"]["revision_field"] == "billing_revision"


def test_a_recorded_designer_store_is_replaced() -> None:
    """Outputs recorded before the store was code-owned still carry one; it never survives."""
    from factory_app.workflows._shared.subscription_contract_context import (
        subscription_assignment_store,
    )

    contract = _sample_contract()
    contract["subscription_config_file"]["assignment_store"] = {
        "data_alias": "billing.subscriptions", "user_id_field": "user_id",
        "revision_field": None, "active_statuses": ["active", "trial"],
    }

    normalized = _normalize(contract["subscription_config_file"])

    assert normalized["assignment_store"] == subscription_assignment_store()


def test_constructed_store_survives_the_full_generator_roundtrip() -> None:
    """design -> normalize -> materialize -> reload yields the constructed store unchanged."""
    import yaml

    from factory_app.workflows._shared.subscription_contract_context import (
        subscription_assignment_store,
    )
    from factory_app.workflows.AppGenerator.tools.materialize_app_config_contracts import (
        _materialize_subscriptions_yaml,
    )
    from factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract import (
        normalize_subscription_contract,
    )
    from mozaiksai.core.runtime.app.subscriptions_loader import SubscriptionsConfig

    normalized = normalize_subscription_contract(
        _sample_contract(), {"design_surface_map": _sample_design_surface_map()},
    )
    rendered = _materialize_subscriptions_yaml(context_variables={"subscription_contract": normalized})

    assert yaml.safe_load(rendered)["assignment_store"] == subscription_assignment_store()
    reloaded = SubscriptionsConfig.model_validate(yaml.safe_load(rendered))
    assert reloaded.assignment_store is not None
    assert reloaded.assignment_store.model_dump(mode="json", exclude_none=True) == subscription_assignment_store()


# ---------------------------------------------------------------------------
# The concept's own monetization answer has to reach the designer and bind it
# ---------------------------------------------------------------------------
#
# On a live monetized greenfield run the designer emitted contract_required=false
# for a concept whose monetization_intent recorded subscription_contract_likely
# true. The signal was in its context, nested inside concept_blueprint, but the
# prompt never named it and called "monetized" not enough. These cases drive the
# save tool through a real ContextVariablesBridge under a real
# StructuredOutputOverlay: every read is frozen, so a `dict` test anywhere in
# the guard would silently disarm it, exactly as DesignDocs' guard was until
# #708.


def _monetized_blueprint(*, likely: bool = True) -> dict:
    return {
        "app_name": "TaskTracker Pro",
        "agentic_capabilities": [],
        "monetization_intent": {
            "monetized": True,
            "likely_revenue_models": ["subscriptions"],
            "subscription_contract_likely": likely,
            "money_flow_summary": "Users can upgrade to a Pro subscription for advanced features and unlimited tasks.",
            "rationale": "Free tier plus a Pro subscription.",
        },
    }


def _no_contract_output() -> dict:
    return {
        "agent_message": "No subscription contract required for TaskTracker Pro.",
        "contract_required": False,
        "rationale": "The app does not sell recurring access or paid feature gates.",
        "plan_design_rationale": [],
        "app_id": "app_test",
        "app_name": "TaskTracker Pro",
        "subscription_config_file": None,
        "metering_declarations": [],
        "page_surface_requirements": [],
        "app_generator_instructions": [],
        "validation_notes": [],
        "forbidden_outputs": [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_parent", [False, True])
async def test_app_contract_revision_subscription_uses_selected_concept_design_and_parent(monkeypatch, wrong_parent):
    from factory_app.workflows._shared import revision_app_source
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core import artifacts
    from mozaiksai.core.artifacts.models import BuildRecord
    from tests.factory_export_fixture import draft_inputs

    records, context = draft_inputs(app="app_test", user="user_1")
    original = {"design_docs": "approved-design", "subscription_contract": "approved-subscription"}
    source = BuildRecord(id="approved-app", app_id="app_test", build_family="app_bundle", build_key="app_bundle",
                         version_number=1, lineage_root_id="approved-app", lifecycle_status="current", validation_status="passed",
                         canonical_inputs_version=original, commit_metadata={"author_user_id": "user_1",
                         "metadata": {"target_app_id": "app_test", "build_registry_id": "reg"}})
    records[source.id] = source
    design = records[context["design_docs_artifact_version_id"]]
    design.parent_build_record_id = "other-design" if wrong_parent else original["design_docs"]
    design.canonical_inputs_version = {"concept": "approved-concept"}
    context.update(user_id="user_1", coding_participation="autonomous", structured_output=_no_contract_output(),
                   change_intent={"requires_app_contract_revision": True}, workflow_sequence="design_revision",
                   refinement_request_meta={"build_family": "app_bundle", "build_record_id": source.id,
                                            "extra": {"canonical_inputs_version": dict(original)}})
    store = SimpleNamespace(get_build_record=AsyncMock(side_effect=lambda *, app_id, build_record_id: records[build_record_id]))
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    monkeypatch.setattr(revision_app_source, "get_artifact_store", lambda: store)
    monkeypatch.setattr(module, "subscription_design_context", AsyncMock(return_value=context))
    persist = AsyncMock(return_value=SimpleNamespace(id="revised-subscription"))
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    if wrong_parent:
        with pytest.raises(ValueError, match="did not descend"):
            await module.save_subscription_contract(context)
        persist.assert_not_awaited()
    else:
        assert (await module.save_subscription_contract(context))["success"]
        saved = persist.await_args.kwargs
        assert saved["draft_only"] and saved["resolve_current_parent"] is False
        assert saved["parent_version_id"] == "approved-subscription"
        assert saved["input_artifact_kinds"] == ()
        assert saved["canonical_inputs_version"] == {"concept": "approved-concept", "design_docs": design.id}


def _live_designer_context(*, blueprint: dict | None, monetization_enabled: bool, output: dict, chat_id: str | None = "chat_1"):
    """What the tool really receives: a bridge under an overlay, frozen on read."""
    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay

    data = {
        **factory_context({"app_id": "app_test"}),
        "design_surface_map": _sample_design_surface_map(),
        "user_id": "user_1",
        "workflow_name": "SubscriptionContractDesigner",
        "monetization_enabled": monetization_enabled,
        # The runtime seeds declared state; the outcome wrapper refuses to run
        # without a real attempt count.
        "subscription_contract_review_status": "blocked",
        "subscription_contract_review_attempts": 0,
        "subscription_contract_review_response": None,
    }
    if chat_id:
        data["chat_id"] = chat_id
    if blueprint is not None:
        data["concept_blueprint"] = blueprint
    return StructuredOutputOverlay(ContextVariablesBridge(data), output)


def _live_designer_context_with(extra: dict, **kwargs):
    """Same as _live_designer_context, with extra declared state seeded."""
    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay

    context = _live_designer_context(**kwargs)
    base = ContextVariablesBridge({**context._base.snapshot(), **extra})  # noqa: SLF001
    return StructuredOutputOverlay(base, kwargs["output"])


@pytest.mark.asyncio
async def test_a_brownfield_path_is_not_forced_to_a_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """The existing app may already own billing; the prompt asks for the reason instead."""
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    async def _fake_persist(**kwargs):
        return SimpleNamespace(id="av_brownfield")

    async def _fake_review(*args, **kwargs):
        return {"action": "confirm", "approved": True, "status": "approved"}

    monkeypatch.setattr(module, "persist_summary_artifact", _fake_persist)
    monkeypatch.setattr(module, "use_ui_tool", _fake_review)
    context = _live_designer_context_with(
        {"brownfield_build_path": "full_migration"},
        blueprint=_monetized_blueprint(), monetization_enabled=True, output=_no_contract_output(),
    )

    result = await module.save_subscription_contract(context)

    assert result["success"] is True
    assert result["contract_required"] is False


def _refuse_review_and_persistence(monkeypatch: pytest.MonkeyPatch, module) -> None:
    async def _no_review(*args, **kwargs):
        raise AssertionError("the guard must fire before the review UI is shown")

    async def _no_persist(**kwargs):
        raise AssertionError("a contradicted no-contract must not be persisted")

    monkeypatch.setattr(module, "use_ui_tool", _no_review)
    monkeypatch.setattr(module, "persist_summary_artifact", _no_persist)


def test_the_live_context_is_frozen_all_the_way_down() -> None:
    """Pin the premise: a bridge read is a mapping proxy, and so is the nested intent."""
    from types import MappingProxyType

    context = _live_designer_context(blueprint=_monetized_blueprint(), monetization_enabled=True, output=_no_contract_output())
    blueprint = context.get("concept_blueprint")
    assert isinstance(blueprint, MappingProxyType) and not isinstance(blueprint, dict)
    assert isinstance(blueprint["monetization_intent"], MappingProxyType)
    assert blueprint["monetization_intent"]["subscription_contract_likely"] is True


@pytest.mark.asyncio
async def test_a_contradicted_no_contract_is_returned_to_the_designer(monkeypatch: pytest.MonkeyPatch) -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    _refuse_review_and_persistence(monkeypatch, module)
    context = _live_designer_context(blueprint=_monetized_blueprint(), monetization_enabled=True, output=_no_contract_output())

    result = await module.save_subscription_contract(context)

    assert result["success"] is False
    assert result["review_status"] == "changes_requested"
    assert "subscription_contract_likely=true" in result["requested_changes"]
    assert "Pro subscription" in result["requested_changes"], "quote the concept's own words back"
    # Outcome validation logs a rejection only when the payload carries `error`;
    # a refusal the log never records is invisible to the next acceptance run.
    assert result["error"] == result["requested_changes"]
    # The next turn reads the reason from context, not from this return value.
    assert context.get("subscription_contract_review_status") == "changes_requested"
    response = context.get("subscription_contract_review_response")
    assert response["source"] == "concept_monetization_intent"
    assert "subscription_contract_likely" in response["requested_changes"]
    assert context.get("subscription_contract") is None
    assert list(context.get("subscription_contract_files") or []) == []


@pytest.mark.asyncio
async def test_a_determined_contract_saves_a_supplied_plan_despite_a_false_flag(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    saved: dict = {}

    async def _fake_persist(**kwargs):
        saved.update(kwargs["summary_payload"])
        return SimpleNamespace(id="av_determined")

    async def _fake_review(*args, **kwargs):
        assert args[1]["contract_required"] is True
        return {"action": "confirm", "approved": True, "status": "approved"}

    monkeypatch.setattr(module, "persist_summary_artifact", _fake_persist)
    monkeypatch.setattr(module, "use_ui_tool", _fake_review)
    output = _sample_contract()
    output["contract_required"] = False
    context = _live_designer_context(
        blueprint=_monetized_blueprint(), monetization_enabled=True, output=output,
    )

    with caplog.at_level("INFO", logger=module.__name__):
        result = await module.save_subscription_contract(context)

    assert result["success"] is True and result["review_status"] == "confirmed"
    assert result["contract_required"] is True
    assert output["contract_required"] is False, "the model output is not mutated"
    assert saved["contract_required"] is True
    assert saved["subscription_config_file"]["plans"]
    assert context.get("subscription_contract")["contract_required"] is True
    assert any("CONTRACT_REQUIRED_DETERMINED" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_4582201a_recorded_null_plan_still_requests_a_design(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import MappingProxyType

    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay

    starting_context = json.loads(
        (REPO_ROOT / "tests/fixtures/subscription_contract_designer_4582201a_context.json").read_text(
            encoding="utf-8"
        )
    )
    outputs = json.loads(
        (REPO_ROOT / "tests/fixtures/subscription_contract_designer_4582201a_outputs.json").read_text(
            encoding="utf-8"
        )
    )
    assert len(outputs) == 4 and all(output == outputs[0] for output in outputs)
    assert starting_context["chat_id"] == "4582201a-cc4c-4845-90e3-5232952cc391"
    assert outputs[0]["contract_required"] is False
    assert outputs[0]["subscription_config_file"] is None

    _refuse_review_and_persistence(monkeypatch, module)
    bridge = ContextVariablesBridge(starting_context)
    assert isinstance(bridge.get("concept_blueprint"), MappingProxyType)
    result = await module.save_subscription_contract(StructuredOutputOverlay(bridge, outputs[0]))

    assert result["success"] is False and result["review_status"] == "changes_requested"
    assert "subscription_contract_likely=true" in result["requested_changes"]
    assert "paid Pro version" in result["requested_changes"]
    assert bridge.get("subscription_contract_review_response")["source"] == "concept_monetization_intent"


@pytest.mark.asyncio
async def test_the_guard_fires_headless_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """No chat means no review card; the contradiction is still refused."""
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    _refuse_review_and_persistence(monkeypatch, module)
    context = _live_designer_context(
        blueprint=_monetized_blueprint(), monetization_enabled=True, output=_no_contract_output(), chat_id=None,
    )

    result = await module.save_subscription_contract(context)

    assert result["review_status"] == "changes_requested"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blueprint, monetization_enabled",
    [
        (_monetized_blueprint(likely=False), True),   # the concept did not ask for a subscription
        (_monetized_blueprint(), False),               # the operator disabled monetization for this build
        ({"app_name": "TaskTracker Pro"}, True),      # the concept never answered
        (None, True),                                  # no concept in scope
    ],
)
async def test_no_contract_stands_when_the_concept_did_not_decide(
    monkeypatch: pytest.MonkeyPatch, blueprint, monetization_enabled,
) -> None:
    """The guard binds the designer only to a decision the concept actually made."""
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    async def _fake_persist(**kwargs):
        return SimpleNamespace(id="av_noop")

    async def _fake_review(*args, **kwargs):
        return {"action": "confirm", "approved": True, "status": "approved"}

    monkeypatch.setattr(module, "persist_summary_artifact", _fake_persist)
    monkeypatch.setattr(module, "use_ui_tool", _fake_review)
    context = _live_designer_context(blueprint=blueprint, monetization_enabled=monetization_enabled, output=_no_contract_output())

    result = await module.save_subscription_contract(context)

    assert result["success"] is True
    assert result["contract_required"] is False
    assert result["review_status"] == "confirmed"


@pytest.mark.asyncio
async def test_a_required_contract_is_not_second_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    async def _fake_persist(**kwargs):
        return SimpleNamespace(id="av_required")

    async def _fake_review(*args, **kwargs):
        return {"action": "confirm", "approved": True, "status": "approved"}

    monkeypatch.setattr(module, "persist_summary_artifact", _fake_persist)
    monkeypatch.setattr(module, "use_ui_tool", _fake_review)
    context = _live_designer_context(blueprint=_monetized_blueprint(), monetization_enabled=True, output=_sample_contract())

    result = await module.save_subscription_contract(context)

    assert result["success"] is True
    assert result["contract_required"] is True


def _review_outcome_spec():
    from mozaiksai.core.workflow.declarative.contracts import ToolOutcomeSpec

    tools = _read_yaml(SUBSCRIPTION_WORKFLOW / "tools.yaml")["tools"]
    entry = next(t for t in tools if t.get("function") == "save_subscription_contract")
    return ToolOutcomeSpec.model_validate(entry["outcome"])


@pytest.mark.asyncio
async def test_autonomous_no_contract_records_not_required_without_human_approval(monkeypatch):
    from factory_app.workflows._shared.subscription_contract_context import (
        inject_subscription_contract_context,
    )
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome

    persist = AsyncMock(return_value=SimpleNamespace(id="av_no_contract"))
    ui = AsyncMock(side_effect=AssertionError("An autonomous no-contract decision needs no approval"))
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    monkeypatch.setattr(module, "use_ui_tool", ui)
    context = _live_designer_context_with(
        {"coding_participation": "autonomous", "subscription_contract_review_response": {"approved": True}},
        blueprint=_monetized_blueprint(likely=False), monetization_enabled=True, output=_no_contract_output(),
    )
    spec = _review_outcome_spec()
    result = await wrap_tool_outcome(module.save_subscription_contract, spec)(context_variables=context)

    assert result["success"] is True
    assert result["review_status"] == context.get(spec.context_key) == "not_required"
    assert context.get(spec.attempts_key) == 1
    assert context.get("subscription_contract_review_response") is None
    ui.assert_not_awaited()
    saved = persist.call_args.kwargs["summary_payload"]
    assert saved["contract_required"] is False
    assert saved["user_confirmed"] is False
    assert saved["review_status"] == "not_required"
    assert "review_response" not in saved
    assert saved["code_files"] == []
    assert context.get("subscription_contract_artifact_version_id") == "av_no_contract"
    agent = _generator_agent_stub("AppPlanAgent", {"subscription_contract": saved})
    inject_subscription_contract_context(agent, [])
    assert "No app-owned SaaS subscription contract is required" in agent.system_message
    rules = _read_yaml(SUBSCRIPTION_WORKFLOW / "transition_graph.yaml")["transition_rules"]
    route = next(rule for rule in rules if rule.get("condition_value") == result["review_status"])
    assert route["transition_target"] == "TerminateTarget"
    assert route["termination_reason"] == "workflow_complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "collaborative", "unknown", "Autonomous", "autonomous "])
async def test_no_contract_keeps_review_without_exact_autonomous_mode(monkeypatch, mode):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    persist = AsyncMock(return_value=SimpleNamespace(id="av_reviewed"))
    ui = AsyncMock(return_value={"action": "request_changes", "approved": False, "requested_changes": "Keep reviewing"})
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    monkeypatch.setattr(module, "use_ui_tool", ui)
    context = _live_designer_context_with(
        {"coding_participation": mode}, blueprint=None, monetization_enabled=False, output=_no_contract_output(),
    )
    result = await module.save_subscription_contract(context)
    assert result["review_status"] == "review_changes"
    assert "error" not in result
    ui.assert_awaited_once()
    persist.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["required", "contradicted_noop", "nonempty_config", "nonempty_metering", "missing_decision"])
async def test_autonomous_mode_never_bypasses_substantive_subscription_review(monkeypatch, case):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )

    output = _sample_contract() if case == "required" else _no_contract_output()
    if case == "nonempty_config":
        output["subscription_config_file"] = _sample_contract()["subscription_config_file"]
    elif case == "nonempty_metering":
        output["metering_declarations"] = _sample_contract()["metering_declarations"]
    elif case == "missing_decision":
        output.pop("contract_required")
    persist = AsyncMock()
    ui = AsyncMock(return_value={"action": "request_changes", "approved": False})
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    monkeypatch.setattr(module, "use_ui_tool", ui)
    context = _live_designer_context_with(
        {"coding_participation": "autonomous"},
        blueprint=_monetized_blueprint() if case in {"required", "contradicted_noop"} else None,
        monetization_enabled=True, output=output,
    )
    result = await module.save_subscription_contract(context)
    assert result["review_status"] == "changes_requested"
    assert ui.await_count == (0 if case == "contradicted_noop" else 1)
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_autonomous_no_contract_cannot_complete_after_persistence_failure(monkeypatch):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome

    persist = AsyncMock(side_effect=RuntimeError("storage unavailable"))
    ui = AsyncMock(side_effect=AssertionError("No approval is needed"))
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    monkeypatch.setattr(module, "use_ui_tool", ui)
    context = _live_designer_context_with(
        {"coding_participation": "autonomous"}, blueprint=None, monetization_enabled=False, output=_no_contract_output(),
    )
    result = await wrap_tool_outcome(module.save_subscription_contract, _review_outcome_spec())(context_variables=context)
    assert result["review_status"] == "blocked"
    assert context.get("subscription_contract_review_status") == "blocked"
    assert context.get("subscription_contract") is None
    persist.assert_awaited_once()
    ui.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_refusal_survives_outcome_validation_and_permits_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """changes_requested is the declared retryable value, so the designer gets the turn back."""
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome

    _refuse_review_and_persistence(monkeypatch, module)
    spec = _review_outcome_spec()
    assert "changes_requested" in spec.retry_on and spec.max_attempts > 1
    context = _live_designer_context(blueprint=_monetized_blueprint(), monetization_enabled=True, output=_no_contract_output())
    wrapped = wrap_tool_outcome(module.save_subscription_contract, spec)

    result = await wrapped(context_variables=context)

    assert result.get("outcome_error") is None, "the payload must not be replaced"
    assert result["review_status"] == "changes_requested"
    assert context.get(spec.context_key) == "changes_requested"
    assert context.get(spec.attempts_key) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_failures", [0, 1, 2])
async def test_owner_edits_preserve_the_remaining_contract_repair_budget(monkeypatch, prior_failures):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
    from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome

    review = AsyncMock()
    persist = AsyncMock()
    monkeypatch.setattr(module, "use_ui_tool", review)
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    spec = _review_outcome_spec()
    assert spec.max_attempts == 3
    assert spec.retry_without_attempt == ["review_changes"]
    save = wrap_tool_outcome(module.save_subscription_contract, spec)
    output = _sample_contract()
    context = _live_designer_context(blueprint=_monetized_blueprint(), monetization_enabled=True, output=output)
    malformed = StructuredOutputOverlay(context._base, {**output, "subscription_config_file": "invalid"})

    for attempt in range(1, prior_failures + 1):
        assert (await save(context_variables=malformed))["review_status"] == "changes_requested"
        assert context.get(spec.attempts_key) == attempt

    for label in ("Plus", "Studio"):
        feedback = f"Change just the paid plan label to {label}."
        review.return_value = {"action": "request_changes", "approved": False, "requested_changes": feedback}
        result = await save(context_variables=StructuredOutputOverlay(context._base, output))
        assert result["review_status"] == context.get(spec.context_key) == "review_changes"
        assert "error" not in result and "outcome_error" not in result
        assert context.get(spec.attempts_key) == prior_failures
        assert not context.get("subscription_contract_failure_feedback")
        assert context.get("subscription_contract_review_response")["requested_changes"] == feedback
        assert context.get("subscription_contract") is None
        assert not context.get("subscription_contract_files")
        output["subscription_config_file"]["plans"][1]["label"] = label

    for attempt in range(prior_failures + 1, 4):
        result = await save(context_variables=malformed)
        assert result["review_status"] == ("blocked" if attempt == 3 else "changes_requested")
        assert "subscription_config_file must be an object" in result["error"]
        response = context.get("subscription_contract_review_response")
        assert response["source"] == "contract_validation"
        assert response["owner_requested_changes"] == "Change just the paid plan label to Studio."
        assert context.get("subscription_contract_failure_feedback") == "The plan draft failed subscription contract validation."
        assert context.get(spec.attempts_key) == attempt
    assert result["outcome_error"] == "attempts_exhausted"
    assert (await save(context_variables=context))["outcome_error"] == "attempts_exhausted"
    assert review.await_count == 2
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_guided_price_and_rename_reach_a_fresh_review_after_an_invalid_draft(monkeypatch):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
    from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome

    output = _sample_contract()
    context = _live_designer_context_with(
        {"coding_participation": "guided", "builder_options": {"monetization": {"enabled": True}}},
        blueprint=None, monetization_enabled=False, output=output,
    )
    spec = _review_outcome_spec()
    save = wrap_tool_outcome(module.save_subscription_contract, spec)
    review = AsyncMock(side_effect=[
        {"action": "request_changes", "approved": False, "requested_changes": text}
        for text in ("Set Pro to $17/month.", "Rename Pro to Studio only.", "Keep this as a draft.")
    ])
    persist = AsyncMock()
    monkeypatch.setattr(module, "use_ui_tool", review)
    monkeypatch.setattr(module, "persist_summary_artifact", persist)

    invalid = StructuredOutputOverlay(context._base, {**output, "subscription_config_file": "invalid"})
    assert (await save(context_variables=invalid))["review_status"] == "changes_requested"
    assert (await save(context_variables=context))["review_status"] == "review_changes"
    paid = output["subscription_config_file"]["plans"][1]
    paid["price"] = {"amount_cents": 1700, "currency": "usd", "interval": "month"}
    for label in ("Pro", "Studio"):
        paid["label"] = label
        result = await save(context_variables=StructuredOutputOverlay(context._base, output))
        assert result["review_status"] == "review_changes"
        assert context.get(spec.attempts_key) == 1
    assert review.await_count == 3
    before, after = [yaml.safe_load(call.args[1]["yaml_preview"]) for call in review.await_args_list[-2:]]
    assert before["plans"][1]["label"] == "Pro"
    assert before["plans"][1]["price"]["amount_cents"] == 1700
    before["plans"][1]["label"] = "Studio"
    assert before == after
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_label_edit_recompiles_the_reviewed_csv_plan_without_regenerating_its_terms(monkeypatch):
    from factory_app.workflows._shared.subscription_contract_context import (
        inject_subscription_action_inventory,
    )
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
    from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome

    review = AsyncMock(return_value={
        "action": "request_changes", "approved": False, "requested_changes": "Rename Pro to Studio.",
    })
    persist = AsyncMock()
    monkeypatch.setattr(module, "use_ui_tool", review)
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    spec = _review_outcome_spec()
    save = wrap_tool_outcome(module.save_subscription_contract, spec)
    create = "module.owner_list.create_list_item"
    export = "module.owner_list.export_list_items"
    design = {"surfaces": [{
        "surface_id": "owner_list", "surface_kind": "module", "owner": "app",
        "owned_mutations": ["create_list_item"], "custom_reads": ["export_list_items"],
    }]}
    draft = {**_no_contract_output(), "contract_required": True, "subscription_config_file": {
        "label": "List plans", "schema_version": "mozaiks.subscriptions.v1", "default_plan_id": "free",
        "plans": [
            {"plan_id": "free", "label": "Free", "included_features": [create],
             "usage_limits": [], "token_allowances": []},
            {"plan_id": "pro", "label": "Pro", "included_features": [create, export], "usage_limits": [],
             "token_allowances": [],
             "price": {"amount_cents": 1700, "currency": "usd", "interval": "month", "display": "$17/month"}},
        ],
        "token_wallets": [], "top_up_products": [], "add_on_products": [], "usage_charge_policies": [],
        "pricing_catalog": None,
    }}
    reply = _designer_reply(draft)
    assert reply.validation_passed, reply.error
    context = _live_designer_context_with(
        {"design_surface_map": design, "coding_participation": "guided", "subscription_contract_edit_base": None},
        blueprint=None, monetization_enabled=False, output=reply.structured_data,
    )
    base = context._base
    assert (await save(context_variables=context))["review_status"] == "review_changes"
    before = review.await_args.args[1]
    agent = SimpleNamespace(name="ContractDesignerAgent", context_variables=base, system_message="BASE")
    await inject_subscription_action_inventory(agent, [])
    assert "[CURRENT PLAN REVIEW]" in agent.system_message
    assert '"amount_cents": 1700' in agent.system_message
    assert export in agent.system_message
    assert "feature.module." not in agent.system_message
    assert base.get("subscription_contract") is None

    # The agent supplies a stable identifier and a label. No plan, price or feature list.
    def rename(plan_id):
        response = _designer_reply({
            **_no_contract_output(), "contract_required": True,
            "plan_label_change": {"plan_id": plan_id, "label": "Studio"},
        })
        assert response.validation_passed, response.error
        return StructuredOutputOverlay(base, response.structured_data)

    assert (await save(context_variables=rename("missing")))["review_status"] == "changes_requested"
    assert review.await_count == 1
    await inject_subscription_action_inventory(agent, [])
    assert agent.system_message.count("[CURRENT PLAN REVIEW]") == 1
    assert agent.system_message.count("[APPROVED PRICING FEATURE INVENTORY]") == 1
    assert agent.system_message.count("Rename Pro to Studio.") == 1
    assert (await save(context_variables=rename("pro")))["review_status"] == "review_changes"
    assert base.get(spec.attempts_key) == 1
    after = review.await_args.args[1]
    expected = yaml.safe_load(before["yaml_preview"])
    assert expected["default_plan_id"] == "free"
    free, paid = expected["plans"]
    assert paid["plan_id"] == "pro" and paid["label"] == "Pro"
    assert paid["price"] == {"amount_cents": 1700, "currency": "usd", "interval": "month", "display": "$17/month"}
    assert "feature." + export in paid["capabilities"] and "feature." + export not in free["capabilities"]
    paid["label"] = "Studio"
    actual = yaml.safe_load(after["yaml_preview"])
    assert actual == expected
    await _check_csv_access(SubscriptionsConfig.model_validate(actual), "feature." + export)
    assert after["module_contract_updates"] == before["module_contract_updates"]
    assert any(gate["action_id"] == "export_list_items" and gate["entitlement_gate"] == "feature." + export
               for gate in after["module_contract_updates"])
    assert not base.get("subscription_contract_files")
    withdrawn = _live_designer_context_with(
        {"subscription_contract_edit_base": base.snapshot()["subscription_contract_edit_base"]},
        blueprint=None, monetization_enabled=False, output=rename("pro").get("structured_output"),
    )
    assert "unavailable features" in (await save(context_variables=withdrawn))["error"]
    assert review.await_count == 2
    persist.assert_not_awaited()


async def _check_csv_access(config, capability):
    from mozaiksai.core.runtime.app.entitlements import ConfiguredEntitlementAdapter

    async def find_one(query, projection):
        if query.get("user_id") == "subscriber":
            return {"plan_id": "pro", "status": "active"}
        return None

    assignments = SimpleNamespace(find_one=find_one)
    reader = ConfiguredEntitlementAdapter(config=config, collection_resolver=lambda alias: assignments)
    paid = await reader.check(capability, app_id="app_test", user_id="subscriber")
    free = await reader.check(capability, app_id="app_test", user_id="free-user")
    assert paid.granted and paid.reason == "active_subscription"
    assert not free.granted and free.reason == "no_grant"


@pytest.mark.asyncio
async def test_label_edit_requires_the_same_review_and_cannot_replace_a_plan(monkeypatch):
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay

    review = AsyncMock(return_value={
        "action": "request_changes", "approved": False, "requested_changes": "Rename Pro.",
    })
    monkeypatch.setattr(module, "use_ui_tool", review)
    change = {"plan_label_change": {"plan_id": "pro", "label": "Studio"}, "contract_required": True}
    original = _sample_contract()
    context = _live_designer_context(blueprint=None, monetization_enabled=False, output=original)
    base = context._base

    async def rejected(output):
        result = await module.save_subscription_contract(StructuredOutputOverlay(base, output))
        assert result["review_status"] == "changes_requested"
        assert not base.get("subscription_contract")

    await rejected(change)
    assert (await module.save_subscription_contract(context))["review_status"] == "review_changes"
    saved = base.snapshot()["subscription_contract_edit_base"]
    for invalid_terms in (None, {"subscription_config_file": None}):
        malformed = _live_designer_context_with(
            {"subscription_contract_edit_base": {**saved, "terms": invalid_terms}},
            blueprint=None, monetization_enabled=False, output=change,
        )
        result = await module.save_subscription_contract(malformed)
        assert result["review_status"] == "changes_requested"
        assert "requires a current plan review" in result["error"]
    await rejected({**original, **change})
    await rejected({**change, "plan_label_change": {"plan_id": "pro", "label": "Studio", "price": None}})
    await rejected({**change, "plan_label_change": {"plan_id": "pro", "label": "   "}})
    await rejected({**change, "plan_label_change": {"plan_id": "pro", "label": "Hosted billing"}})
    assert "billing provider" in base.get("subscription_contract_failure_feedback")
    other = _live_designer_context_with(
        {"subscription_contract_edit_base": base.snapshot()["subscription_contract_edit_base"]},
        blueprint=None, monetization_enabled=False, output=change, chat_id="another-chat",
    )
    assert (await module.save_subscription_contract(other))["review_status"] == "changes_requested"
    another_build = _live_designer_context_with(
        {"subscription_contract_edit_base": base.snapshot()["subscription_contract_edit_base"],
         "run_build_binding": {**base.snapshot()["run_build_binding"], "build_id": "another-build"}},
        blueprint=None, monetization_enabled=False, output=change,
    )
    assert (await module.save_subscription_contract(another_build))["review_status"] == "changes_requested"
    assert review.await_count == 1

    persist = AsyncMock(return_value=SimpleNamespace(id="approved-test-terms"))
    monkeypatch.setattr(module, "persist_summary_artifact", persist)
    review.return_value = {"action": "confirm", "approved": True}
    result = await module.save_subscription_contract(StructuredOutputOverlay(base, change))
    assert result["review_status"] == "confirmed"
    assert base.get("subscription_contract_edit_base") is None
    persist.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_malformed_contract_reaches_the_designer_with_the_validator_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejection with no declared outcome used to be discarded as invalid_tool_outcome."""
    from factory_app.workflows.SubscriptionContractDesigner.tools import (
        save_subscription_contract as module,
    )
    from mozaiksai.core.workflow.validation.tool_outcomes import wrap_tool_outcome

    _refuse_review_and_persistence(monkeypatch, module)
    output = _sample_contract()
    output["subscription_config_file"] = "not an object"
    context = _live_designer_context(blueprint=_monetized_blueprint(), monetization_enabled=True, output=output)
    wrapped = wrap_tool_outcome(module.save_subscription_contract, _review_outcome_spec())

    result = await wrapped(context_variables=context)

    assert result.get("outcome_error") is None
    assert result["review_status"] == "changes_requested"
    assert result["error"].startswith("invalid_subscription_contract")
    assert "subscription_config_file must be an object" in result["details"]
    assert "subscription_config_file must be an object" in context.get("subscription_contract_review_response")["requested_changes"]


def test_the_prompt_names_the_concept_signal_and_its_precedence() -> None:
    agents_text = (SUBSCRIPTION_WORKFLOW / "agents.yaml").read_text(encoding="utf-8")
    assert "concept_blueprint.monetization_intent" in agents_text, "name where the signal lives"
    assert "subscription_contract_likely" in agents_text
    assert "a\n               subscription contract is required" in agents_text.replace("\n", "\\n") or (
        "subscription contract is required" in agents_text
    ), "state that the concept's answer binds the decision"
    assert '"monetized" is only a broad intent signal' in agents_text, "the broad signal stays broad"
    assert "changes_requested" in agents_text, "tell the designer what a refusal looks like"

    context_vars = _read_yaml(SUBSCRIPTION_WORKFLOW / "context_variables.yaml")["definitions"]
    assert "monetization_intent" in context_vars["concept_blueprint"]["description"]
    assert "subscription_contract_likely" in context_vars["concept_blueprint"]["description"]
    assert "Operator switch" in context_vars["monetization_enabled"]["description"]
