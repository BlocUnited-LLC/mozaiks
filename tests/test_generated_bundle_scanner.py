from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.deployment_contract import (
    generate_deployment_artifacts,
)
from factory_app.workflows.AppGenerator.tools.generated_bundle_scanner import scan_generated_bundle
from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
    resolve_managed_capability_templates,
)
from mozaiksai.core.workflow.generator_support.subscription_data_contract import (
    ensure_subscription_assignment_stores,
)

_WORKSPACE = Path(__file__).resolve().parents[1]
_MOZAIKSPAY_PACK_ROOT = _WORKSPACE / "factory_app" / "build_context" / "mozaikspay"


def _data_contract(*, module_id: str = "tickets") -> str:
    return json.dumps(
        {
            "version": "1",
            "app_id": "support-operations-smoke",
            "surfaces": [
                {
                    "surface_id": module_id,
                    "surface_kind": "module",
                    "collections": [
                        {
                            "name": module_id,
                            "ownership": {
                                "surface_id": module_id,
                                "surface_kind": "module",
                            },
                        }
                    ],
                }
            ],
            "shared_collections": [],
        }
    )


def _module_yaml(*, module_id: str = "tickets") -> str:
    return f"""
schema_version: mozaiks.module.v1
module:
  id: {module_id}
  handler: backend.handler:TicketsModule
actions: []
"""


def _auth_contract_yaml() -> str:
    return """
schema_version: mozaiks.auth.v2
auth_required: true
strategy: oidc
mode: brokered_oidc
signup_enabled: false
routes:
  login: /login
  callback: /auth/callback
  logout: /login
  post_login_default: /dashboard
frontend:
  adapter: oidc_pkce
  client_id_env: VITE_OIDC_CLIENT_ID
  authority_env: VITE_OIDC_AUTHORITY
  discovery_url_env: VITE_OIDC_DISCOVERY_URL
  redirect_uri_env: VITE_OIDC_REDIRECT_URI
  scope_env: VITE_OIDC_SCOPE
  default_scopes: [openid, profile, email]
runtime:
  provider_env: AUTH_PROVIDER
  enabled_env: AUTH_ENABLED
  authority_env: MOZAIKS_OIDC_AUTHORITY
  discovery_url_env: MOZAIKS_OIDC_DISCOVERY_URL
  issuer_env: AUTH_ISSUER
  jwks_url_env: AUTH_JWKS_URL
identity_providers:
  - id: google
    label: Google
    provider_role: upstream_oidc_provider
login_methods:
  - id: broker
    kind: oidc_redirect
    label: Sign in
    primary: true
customization:
  login_theme_source: brand/theme_config.json
  upstream_provider_setup: host_or_operator
"""


def _auth_adapter_js() -> str:
    return (
        _WORKSPACE / "factory_app/build_context/webapp_builder/templates/ui/auth/authAdapter.js"
    ).read_text(encoding="utf-8")


def _auth_routes_json() -> str:
    return json.dumps({"pages": [
        {"path": "/login", "component": "LoginPage", "meta": {"requiresAuth": False}},
        {"path": "/auth/callback", "component": "AuthCallbackPage", "meta": {"requiresAuth": False}},
    ]})


def _mozaikspay_pack() -> list[dict]:
    # The verified source's contract.yaml provides subscription_write_path, which
    # skips the entitlement_dispatch requirement.
    return [{"id": "mozaikspay", "capability_source": "managed_capability", "pack_source_path": str(_MOZAIKSPAY_PACK_ROOT)}]


def _mozaikspay_template_files() -> dict[str, str]:
    """The shipped MozaiksPay pack's materialized files and provenance."""
    return {
        item["filename"]: item["content"]
        for item in resolve_managed_capability_templates(
            _mozaikspay_pack(), context_variables={"build_timestamp": "2026-10-17T00:00:00Z"},
        )
    }


def _valid_mozaikspay_saas_bundle(*, include_deployment: bool = True) -> dict[str, str]:
    files = {
        "app.json": '{"name":"SaaS Smoke"}',
        "config/subscriptions.yaml": """
schema_version: mozaiks.subscriptions.v1
label: SaaS Smoke Plans
default_plan_id: free
assignment_store:
  data_alias: subscriptions.assignments
  user_id_field: user_id
  active_statuses: [active, pending]
token_wallets:
  - wallet_id: ai_tokens
    label: AI tokens
    unit: tokens
    usage_meter_id: ai_tokens
    scope: user
    auto_debit_usage: true
plans:
  - plan_id: free
    label: Free
    capabilities: []
    usage_limits:
      - meter_id: ai_tokens
        unit: tokens
        monthly_limit: 1000
    token_allowances:
      - wallet_id: ai_tokens
        amount: 1000
        cadence: monthly
  - plan_id: pro
    label: Pro
    capabilities: [billing_portal.read, reports.generate]
    usage_limits:
      - meter_id: ai_tokens
        unit: tokens
        monthly_limit: 100000
    token_allowances:
      - wallet_id: ai_tokens
        amount: 100000
        cadence: monthly
""",
        "modules/reports/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: reports
  handler: backend.handler:ReportsHandler
actions:
  - id: generate_report
    handler_method: generate_report
    entitlement_gate: reports.generate
""",
    }
    # The MozaiksPay client, billing facade and pages are the verified pack templates, as assembly writes them.
    files.update(_mozaikspay_template_files())
    files["admin/admin_registry.yaml"] = "pages: [{id: overview, label: Overview, path: /admin}, {id: usage, label: Usage, path: /admin/usage}]\n"
    files["data/contract.json"] = json.dumps(ensure_subscription_assignment_stores(
        {"version": "1", "surfaces": [], "shared_collections": []},
        {"contract_required": True, "subscription_config_file": yaml.safe_load(files["config/subscriptions.yaml"])},
    ))
    if include_deployment:
        files.update(
            generate_deployment_artifacts(
                app_id="saas-smoke",
                deployment_profile="generic_container",
                include_dockerfiles=True,
                include_workflow=False,
                include_compose=False,
                extra_optional_variables=[
                    "MOZAIKS_APP_URL",
                    "MOZAIKSPAY_API_BASE",
                    "MOZAIKSPAY_CLIENT_ID",
                    "MOZAIKSPAY_CLIENT_SECRET",
                    "MOZAIKSPAY_API_KEY",
                ],
                extra_secret_variables=[
                    "MOZAIKSPAY_CLIENT_SECRET",
                    "MOZAIKSPAY_API_KEY",
                ],
            )["artifacts"]
        )
    return files


def test_scan_generated_bundle_rejects_data_contract_module_without_module_artifact() -> None:
    errors = scan_generated_bundle(
        {
            "app.json": '{"name":"Support Operations"}',
            "data/contract.json": _data_contract(module_id="tickets"),
            "ui/pages/Tickets.yaml": "name: Tickets\n",
        }
    )

    assert any("data/contract.json declares module surface" in error for error in errors)
    assert any("tickets" in error for error in errors)


def test_scan_generated_bundle_accepts_matching_data_contract_module_artifact() -> None:
    errors = scan_generated_bundle(
        {
            "data/contract.json": _data_contract(module_id="tickets"),
            "modules/tickets/module.yaml": _module_yaml(module_id="tickets"),
        }
    )

    assert errors == []


def test_scan_generated_bundle_normalizes_windows_paths_for_module_alignment() -> None:
    errors = scan_generated_bundle(
        {
            "data\\contract.json": _data_contract(module_id="tickets"),
            "modules\\tickets\\module.yaml": _module_yaml(module_id="tickets"),
        }
    )

    assert errors == []


def test_scan_generated_bundle_rejects_legacy_data_contract_path() -> None:
    errors = scan_generated_bundle(
        {
            "config\\data.json": _data_contract(module_id="tickets"),
            "modules\\tickets\\module.yaml": _module_yaml(module_id="tickets"),
        }
    )

    assert any("removed app paths" in error for error in errors)
    assert any("config/data.json" in error for error in errors)


def test_scan_generated_bundle_rejects_noncanonical_config_descriptor() -> None:
    errors = scan_generated_bundle(
        {
            "config/app_zero_brownfield.json": '{"kind":"descriptor"}',
            "config/shell.json": "{}",
        }
    )

    assert any("noncanonical app config files" in error for error in errors)
    assert any("config/app_zero_brownfield.json" in error for error in errors)


def test_scan_generated_bundle_accepts_runtime_project_manifests() -> None:
    errors = scan_generated_bundle(
        {
            "app.json": '{"name":"Demo"}',
            "provenance.yaml": "schema_version: mozaiks.provenance.v1\ncreated_with:\n  mode: factory\n",
            "dashboard/dashboard.yaml": "schema_version: mozaiks.dashboard.v1\n",
            "package.json": '{"scripts":{"build":"vite"}}',
            "requirements.txt": "fastapi\n",
            "vite.config.js": "export default {};\n",
        }
    )

    assert errors == []


def test_scan_generated_bundle_rejects_build_time_prompting_root() -> None:
    errors = scan_generated_bundle(
        {
            "build_context/ManagedPayments/context.yaml": "context_id: managed_context\n",
            "app.json": '{"name":"Demo"}',
        }
    )

    assert any("outside the canonical app planes" in error for error in errors)
    assert any("build_context/ManagedPayments/context.yaml" in error for error in errors)


def test_scan_generated_bundle_rejects_raw_secret_fields() -> None:
    errors = scan_generated_bundle(
        {
            "security/secrets.yaml": "secrets:\n  - name: OPENAI_API_KEY\n    value: sk-test-raw\n",
        }
    )

    assert any("names-only" in error for error in errors)
    assert any("extra_forbidden" in error for error in errors)
    assert all("sk-test-raw" not in error for error in errors)


def test_scan_generated_bundle_rejects_data_contract_module_id_mismatch() -> None:
    errors = scan_generated_bundle(
        {
            "data/contract.json": _data_contract(module_id="tickets"),
            "modules/tickets/module.yaml": _module_yaml(module_id="queues"),
        }
    )

    assert any("module.id 'queues' must match folder module id 'tickets'" in error for error in errors)


def test_scan_generated_bundle_rejects_raw_provider_secret_literals() -> None:
    errors = scan_generated_bundle(
        {
            "services/integrations/payments_client.py": "import payment_provider\npayment_provider.api_key = 'provider_test_1234567890'\n",
        }
    )

    assert any("raw provider secret key literal" in error for error in errors)
    assert any("imports the payment provider SDK directly" in error for error in errors)
    assert any("assigns payment_provider.api_key directly" in error for error in errors)


def test_scan_generated_bundle_rejects_direct_provider_refund_calls() -> None:
    errors = scan_generated_bundle(
        {
            "modules/payments/backend/service.py": (
                "result = payment_provider.Refund.create(payment_intent=payment_intent_id)\n"
            ),
            "services/integrations/payments_client.py": 'url = "/refunds"\n',
        }
    )

    assert any("refunds APIs directly" in error for error in errors)
    assert any("/refunds" in error for error in errors)


def test_scan_generated_bundle_rejects_raw_payment_provider_imports() -> None:
    errors = scan_generated_bundle(
        {
            "modules/billing/backend/service.py": "import stripe\n",
            "modules/shop/backend/service.py": "from paddle_billing import Client\n",
        }
    )

    for path in ("modules/billing/backend/service.py", "modules/shop/backend/service.py"):
        assert any(error.startswith(f"{path}: imports another payment provider's SDK") for error in errors)


def test_scan_generated_bundle_rejects_app_local_wallet_and_usage_ledgers() -> None:
    errors = scan_generated_bundle(
        {
            "modules/billing/backend/token_wallet_ledger.py": "class TokenWalletLedger:\n    pass\n",
            "services/ledgers/usage.py": (
                "from mozaiksai.core.usage.ledger import RuntimeUsageLedger\n"
            ),
        }
    )

    assert sum("app-local token wallet or usage ledger" in error for error in errors) == 2


def test_scan_generated_bundle_rejects_direct_managed_capability_endpoint_calls() -> None:
    """Backend service files are checked for direct calls to selected managed capability endpoints."""
    errors = scan_generated_bundle(
        {
            "services/integrations/mozaikspay_client.py": "class MozaiksPayClient: pass\n",
            "modules/reports/backend/service.py": (
                'endpoint = "/api/modules/mozaikspay/create_checkout_session"\n'
                'other = "/api/modules/mozaikspay/assign_plan"\n'
            ),
        },
        capability_packs=[{"id": "mozaikspay", "capability_source": "managed_capability"}],
    )

    assert any("/api/modules/mozaikspay/create_checkout_session" in error for error in errors)
    assert any("/api/modules/mozaikspay/assign_plan" in error for error in errors)


def test_scan_generated_bundle_refuses_a_managed_capability_no_verified_source_resolves() -> None:
    """A managed capability the installed catalog does not ship is never admitted by its id alone."""
    errors = scan_generated_bundle(
        {"services/integrations/custompay_client.py": "class CustomPayClient: pass\n"},
        capability_packs=[{"id": "custompay", "capability_source": "managed_capability"}],
    )

    assert len(errors) == 1
    assert errors[0].startswith("Selected CapabilityPack output contract is invalid: Selected pack 'custompay'")


def test_scan_generated_bundle_allows_managed_refund_adapter_call() -> None:
    errors = scan_generated_bundle(
        {
            "modules/billing_portal/backend/service.py": (
                "from services.integrations.mozaikspay_client import MozaiksPayClient\n"
                "result = await client.request_refund(payment_id=payment_id, amount=amount)\n"
            )
        }
    )

    assert errors == []


def test_scan_generated_bundle_enforces_selected_managed_capability_adapter() -> None:
    errors = scan_generated_bundle(
        {
            "app.json": "{}",
            "ui/pages/billing.yaml": "sections: []\n",
        },
        capability_packs=[{"id": "mozaikspay", "capability_source": "managed_capability"}],
    )

    assert any("services/integrations/mozaikspay_client.py" in error for error in errors)


def test_scan_generated_bundle_rejects_selected_managed_capability_internals() -> None:
    errors = scan_generated_bundle(
        {
            "services/integrations/mozaikspay_client.py": "class MozaiksPayClient: pass\n",
            "modules/mozaikspay/module.yaml": "module:\n  id: mozaikspay\n",
        },
        capability_packs=[{"id": "mozaikspay", "capability_source": "managed_capability"}],
    )

    assert any("must not generate provider internals" in error for error in errors)


def test_scan_generated_bundle_reads_forbidden_output_prefixes_only_from_the_verified_contract() -> None:
    """An inline forbidden_outputs row is no pack contract; the verified contract's prefixes apply."""
    errors = scan_generated_bundle(
        {
            "services/integrations/mozaikspay_client.py": "class MozaiksPayClient: pass\n",
            "modules/provider_ledger/module.yaml": "module:\n  id: provider_ledger\n",
            "modules/wallet/module.yaml": "module:\n  id: wallet\n",
        },
        capability_packs=[
            {
                "id": "mozaikspay",
                "capability_source": "managed_capability",
                "forbidden_outputs": [{"path_prefix": "modules/provider_ledger/"}],
            }
        ],
    )

    forbidden = [error for error in errors if "forbidden output prefixes" in error]
    assert len(forbidden) == 1, errors
    assert "modules/wallet/module.yaml" in forbidden[0]
    assert "modules/provider_ledger" not in forbidden[0]


def test_scan_generated_bundle_rejects_mozaikspay_contract_forbidden_output_prefixes() -> None:
    errors = scan_generated_bundle(
        {
            "services/integrations/mozaikspay_client.py": "class MozaiksPayClient: pass\n",
            "modules/wallet/module.yaml": "module:\n  id: wallet\n",
        },
        capability_packs=[
            {
                "id": "mozaikspay",
                "capability_source": "managed_capability",
                "pack_source_path": str(_MOZAIKSPAY_PACK_ROOT),
            }
        ],
    )

    assert any("forbidden output prefixes" in error for error in errors)
    assert any("modules/wallet/module.yaml" in error for error in errors)


def test_scan_generated_bundle_rejects_page_binding_to_selected_managed_capability() -> None:
    errors = scan_generated_bundle(
        {
            "services/integrations/mozaikspay_client.py": "class MozaiksPayClient: pass\n",
            "ui/pages/billing.yaml": 'api_endpoint: "/api/modules/mozaikspay/create_checkout_session"\n',
        },
        capability_packs=[{"id": "mozaikspay", "capability_source": "managed_capability"}],
    )

    assert any("calls managed capability endpoint" in error for error in errors)


_MOZAIKSPAY_REQUIREMENT = """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: payments
    service: mozaikspay
    provider: mozaiks_pay
    category: payments
    preferred_setup_lane: managed
    allowed_setup_lanes: [managed, bring_your_own_key]
"""

_BYOK_STRIPE_REQUIREMENT = """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: stripe
    service: stripe
    provider: stripe
    category: payments
    kind: api_key
    preferred_setup_lane: bring_your_own_key
    allowed_setup_lanes: [bring_your_own_key]
"""

_BYOK_STRIPE_CLIENT = (
    "import httpx\n\n"
    "class StripeClient:\n"
    "    async def create_session(self, amount):\n"
    "        async with httpx.AsyncClient() as client:\n"
    "            return await client.post('https://api.stripe.com/v1/checkout/sessions', data={'amount': amount})\n"
)


def _payment_provider_errors(errors: list[str]) -> list[str]:
    return [error for error in errors if "MozaiksPay is the only payment provider" in error]


def test_scan_generated_bundle_rejects_other_payment_provider_env_handles() -> None:
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": _MOZAIKSPAY_REQUIREMENT,
            ".env.example": "STRIPE_SECRET_KEY=\nSTRIPE_WEBHOOK_SECRET=\n",
        }
    )

    assert any(
        error.startswith(".env.example: declares another payment provider's credential handles")
        for error in _payment_provider_errors(errors)
    )


def test_scan_generated_bundle_rejects_other_payment_provider_webhook_routes() -> None:
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": _MOZAIKSPAY_REQUIREMENT,
            "services/routes/webhooks.py": (
                '@router.post("/webhooks/stripe")\n'
                "async def webhook(request):\n"
                "    return request.headers['Stripe-Signature']\n"
            ),
        }
    )

    leaks = _payment_provider_errors(errors)
    assert any("webhook or checkout route" in error for error in leaks)
    assert any("verifies another payment provider's webhook signature" in error for error in leaks)


def test_scan_generated_bundle_rejects_other_payment_provider_sdk_mechanics() -> None:
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": _MOZAIKSPAY_REQUIREMENT,
            "modules/billing/backend/service.py": "session = stripe.checkout.Session.create()\n",
        }
    )

    assert any("calls another payment provider's SDK" in error for error in _payment_provider_errors(errors))


def test_scan_generated_bundle_rejects_byok_payment_provider_without_managed_lane() -> None:
    """A bring-your-own-key payment connector is not an escape from MozaiksPay."""
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: direct_payments
    service: direct_payments
    category: payments
    preferred_setup_lane: bring_your_own_key
    allowed_setup_lanes: [bring_your_own_key]
""",
            ".env.example": "STRIPE_SECRET_KEY=\n",
        }
    )

    leaks = _payment_provider_errors(errors)
    assert any(
        "requirement 'direct_payments' is declared for payments with a provider other than MozaiksPay" in e
        for e in leaks
    )
    assert any(error.startswith(".env.example:") for error in leaks)


def test_scan_generated_bundle_rejects_commerce_with_byok_payment_client_and_webhook() -> None:
    """Commerce plus another processor's BYOK HTTP client and webhook is a provider leak (PR #1298 review)."""
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": _BYOK_STRIPE_REQUIREMENT,
            "services/integrations/stripe_client.py": _BYOK_STRIPE_CLIENT,
            "services/adapters/payments/stripe.py": "def normalize(event):\n    return event\n",
            "services/routes/payment_webhooks.py": (
                '@router.post("/api/stripe/webhook")\n'
                "async def webhook(request):\n"
                "    signature = request.headers['Stripe-Signature']\n"
            ),
            "requirements.txt": "httpx>=0.27\nstripe==11.0.0\n",
            "ui/package.json": json.dumps({"dependencies": {"@stripe/stripe-js": "^4.0.0", "react": "^19.0.0"}}),
        },
        capability_packs=[{"id": "commerce"}],
    )

    leaks = _payment_provider_errors(errors)
    assert any("requirement 'stripe' is declared for payments with a provider other than MozaiksPay" in e for e in leaks)
    assert any(e.startswith("services/integrations/stripe_client.py: is another payment provider's client") for e in leaks)
    assert any(e.startswith("services/integrations/stripe_client.py: calls another payment provider's API") for e in leaks)
    assert any(e.startswith("services/adapters/payments/stripe.py: is an app-owned payment adapter") for e in leaks)
    assert any(e.startswith("services/routes/payment_webhooks.py: declares another payment provider's webhook") for e in leaks)
    assert any(e.startswith("services/routes/payment_webhooks.py: verifies another payment provider's webhook") for e in leaks)
    assert any(e.startswith("requirements.txt: depends on another payment provider's SDK ['stripe']") for e in leaks)
    assert any(e.startswith("ui/package.json: depends on another payment provider's SDK ['@stripe/stripe-js']") for e in leaks)


def test_scan_generated_bundle_allows_non_payment_byok_integration() -> None:
    """Email, maps and other non-payment connectors are unaffected by the MozaiksPay-only rule."""
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: sendgrid
    service: email_provider
    provider: sendgrid
    category: email
    kind: api_key
    preferred_setup_lane: bring_your_own_key
    allowed_setup_lanes: [bring_your_own_key]
  - integration_id: mapbox
    service: maps_provider
    provider: mapbox
    category: maps
    preferred_setup_lane: bring_your_own_key
    allowed_setup_lanes: [bring_your_own_key]
""",
            "services/integrations/sendgrid_client.py": (
                "import httpx\n\nasync def send(message):\n"
                "    async with httpx.AsyncClient() as client:\n"
                "        return await client.post('https://api.sendgrid.com/v3/mail/send', json=message)\n"
            ),
            "services/adapters/email/sendgrid.py": "def deliver(message):\n    return message\n",
            "services/routes/sendgrid_webhooks.py": '@router.post("/webhooks/sendgrid")\nasync def events(): pass\n',
            ".env.example": "SENDGRID_API_KEY=\nMAPBOX_TOKEN=\n",
            "requirements.txt": "httpx>=0.27\nsendgrid==6.11.0\n",
            "ui/package.json": json.dumps({"dependencies": {"mapbox-gl": "^3.0.0"}}),
        },
        capability_packs=[{"id": "commerce"}],
    )

    assert _payment_provider_errors(errors) == []


def test_scan_generated_bundle_allows_email_integration_named_for_payment_reminders() -> None:
    """A payment-reminder email connector is email by declared category, not payments by name (#1298 re-review)."""
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: payment_reminders
    service: email_provider
    provider: sendgrid
    category: email
    preferred_setup_lane: bring_your_own_key
    allowed_setup_lanes: [bring_your_own_key]
""",
        }
    )

    assert _payment_provider_errors(errors) == []


def test_scan_generated_bundle_rejects_declared_payments_integration_with_other_provider() -> None:
    """Classification comes from the declared category, whatever the provider is called."""
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: store_checkout
    service: acme_checkout
    provider: acme_checkout
    category: payments
    preferred_setup_lane: bring_your_own_key
    allowed_setup_lanes: [bring_your_own_key]
""",
        }
    )

    assert any(
        "requirement 'store_checkout' is declared for payments with a provider other than MozaiksPay" in e
        for e in _payment_provider_errors(errors)
    )


def test_scan_generated_bundle_accepts_declared_payments_integration_for_mozaikspay() -> None:
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: checkout_payments
    service: checkout_payments
    provider: mozaikspay
    category: payments
    preferred_setup_lane: managed
    allowed_setup_lanes: [managed, bring_your_own_key]
""",
        }
    )

    assert _payment_provider_errors(errors) == []


def test_scan_generated_bundle_backstop_rejects_paystack_client_and_host() -> None:
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: paystack
    service: paystack
    provider: paystack
    category: payments
    kind: api_key
    preferred_setup_lane: bring_your_own_key
    allowed_setup_lanes: [bring_your_own_key]
""",
            "services/integrations/paystack_client.py": (
                "import httpx\n\nasync def initialize(amount):\n"
                "    async with httpx.AsyncClient() as client:\n"
                "        return await client.post('https://api.paystack.co/transaction/initialize', json={'amount': amount})\n"
            ),
        }
    )

    leaks = _payment_provider_errors(errors)
    assert any("requirement 'paystack' is declared for payments with a provider other than MozaiksPay" in e for e in leaks)
    assert any(e.startswith("services/integrations/paystack_client.py: is another payment provider's client") for e in leaks)
    assert any(e.startswith("services/integrations/paystack_client.py: calls another payment provider's API") for e in leaks)


def test_scan_generated_bundle_backstop_rejects_authorizenet_import_and_dependency() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/backend/service.py": (
                "from authorizenet import apicontractsv1\n"
                "from authorizenet.apicontrollers import createTransactionController\n"
            ),
            "requirements.txt": "httpx>=0.27\nauthorizenet==1.1.5\n",
        }
    )

    leaks = _payment_provider_errors(errors)
    assert any(e.startswith("modules/orders/backend/service.py: imports another payment provider's SDK") for e in leaks)
    assert any(e.startswith("requirements.txt: depends on another payment provider's SDK ['authorizenet']") for e in leaks)


def test_payment_backstop_catalog_is_declared_and_covers_common_processors() -> None:
    """The backstop is one declared build-context catalog of precise identifiers."""
    context = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "factory_app/build_context/AppGenerator/context.yaml").read_text()
    )
    assert {"path": "payment_provider_backstop.yaml", "kind": "catalog"}.items() <= next(
        asset for asset in context["assets"] if asset["path"] == "payment_provider_backstop.yaml"
    ).items()
    from factory_app.workflows.AppGenerator.tools.generated_bundle_scanner import _payment_backstop

    ids = _payment_backstop().ids
    assert {
        "stripe", "paypal", "square", "paddle", "braintree", "adyen", "paystack", "authorize_net", "flutterwave",
        "mollie", "checkout_com", "worldpay", "two_checkout", "gocardless", "klarna", "afterpay",
        "coinbase_commerce", "mercado_pago", "razorpay", "lemon_squeezy", "chargebee", "recurly",
    } <= ids
    assert not ids & {"mozaikspay", "mozaiks_pay", "payment", "payments", "checkout", "email", "sendgrid"}


def test_scan_generated_bundle_allows_a_module_named_like_a_processor() -> None:
    """A module directory is never matched by name: modules/square/ may compute areas (#1298 round 3)."""
    errors = scan_generated_bundle(
        {
            "modules/square/backend/service.py": "def area(side: float) -> float:\n    return side * side\n",
        }
    )

    assert _payment_provider_errors(errors) == []


def test_scan_generated_bundle_allows_non_payments_integration_named_like_a_processor() -> None:
    """A maps connector whose id is ``square`` is maps by declared category; its name alone is not evidence."""
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": """
schema_version: mozaiks.integrations.v1
requirements:
  - integration_id: square
    service: maps_provider
    provider: mapbox
    category: maps
    preferred_setup_lane: bring_your_own_key
    allowed_setup_lanes: [bring_your_own_key]
""",
            "services/integrations/square_client.py": (
                "import httpx\n\nasync def tiles(z, x, y):\n"
                "    async with httpx.AsyncClient() as client:\n"
                "        return await client.get(f'https://api.mapbox.com/v4/{z}/{x}/{y}.png')\n"
            ),
        }
    )

    assert _payment_provider_errors(errors) == []
    assert not any("INTEGRATION_CATEGORY_REQUIRED" in error for error in errors)


def test_scan_generated_bundle_rejects_processor_client_with_sdk_import() -> None:
    errors = scan_generated_bundle(
        {"services/integrations/square_client.py": "from squareup import Client\n\nclient = Client()\n"}
    )

    leaks = _payment_provider_errors(errors)
    assert any(e.startswith("services/integrations/square_client.py: imports another payment provider's SDK") for e in leaks)
    assert any(e.startswith("services/integrations/square_client.py: is another payment provider's client") for e in leaks)


@pytest.mark.parametrize("category_line", ["", "    category: payment\n"])
def test_scan_generated_bundle_requires_a_declared_integration_category(category_line: str) -> None:
    errors = scan_generated_bundle(
        {
            "config/integrations.yaml": (
                "schema_version: mozaiks.integrations.v1\n"
                "requirements:\n"
                "  - integration_id: acme_checkout\n"
                "    service: acme_checkout\n"
                "    purpose: Take checkout payments\n"
                f"{category_line}"
                "    preferred_setup_lane: bring_your_own_key\n"
                "    allowed_setup_lanes: [bring_your_own_key]\n"
            ),
        }
    )

    required = [error for error in errors if "INTEGRATION_CATEGORY_REQUIRED" in error]
    assert len(required) == 1
    # The repair agent gets the integration, what it carried and every allowed value.
    assert "integration 'acme_checkout'" in required[0]
    assert ("invalid category 'payment'" if category_line else "no category") in required[0]
    assert "payments, push, search, sms, source_control, storage" in required[0]


def test_scan_generated_bundle_accepts_mozaikspay_requirement() -> None:
    errors = scan_generated_bundle({"config/integrations.yaml": _MOZAIKSPAY_REQUIREMENT})

    assert _payment_provider_errors(errors) == []


def test_scan_generated_bundle_accepts_mozaikspay_saas_contract_with_deployment_artifacts() -> None:
    errors = scan_generated_bundle(
        _valid_mozaikspay_saas_bundle(include_deployment=True),
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=True,
    )

    assert errors == []


def test_scan_generated_bundle_rejects_authenticated_app_without_auth_deploy_contract() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=False,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml()
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert any("Authenticated generated apps must document" in error for error in errors)
    assert any("auth.required=true" in error for error in errors)
    assert any("AUTH_PROVIDER" in error for error in errors)


def test_scan_generated_bundle_accepts_authenticated_app_deploy_contract() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml()
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert errors == []


def _authenticated_deployment_files(provider: str = "jwt") -> dict[str, str]:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        auth_required=True,
        auth_provider=provider,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml()
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()
    return files


@pytest.mark.parametrize("provider", ["jwt", "keycloak", "custom_oidc"])
def test_scan_generated_bundle_accepts_authenticated_provider_contract(provider: str) -> None:
    assert scan_generated_bundle(
        _authenticated_deployment_files(provider), require_deployment_artifacts=True,
    ) == []


@pytest.mark.parametrize(
    ("provider", "audience_env"),
    [("jwt", "AUTH_AUDIENCE"), ("keycloak", "KEYCLOAK_CLIENT_ID")],
)
def test_scan_generated_bundle_rejects_missing_provider_audience(
    provider: str, audience_env: str,
) -> None:
    files = _authenticated_deployment_files(provider)
    manifest = json.loads(files["deployment.manifest.json"])
    manifest["required_env"].remove(audience_env)
    files["deployment.manifest.json"] = json.dumps(manifest)

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)
    assert any(audience_env in error and "required_env" in error for error in errors)


def test_scan_generated_bundle_rejects_conflicting_auth_provider() -> None:
    files = _authenticated_deployment_files()
    manifest = json.loads(files["deployment.manifest.json"])
    manifest["auth"]["provider"] = "custom_oidc"
    files["deployment.manifest.json"] = json.dumps(manifest)

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)
    assert any("auth must match deploy_target_spec.auth" in error for error in errors)


def test_scan_generated_bundle_rejects_public_app_with_auth_deployment() -> None:
    files = generate_deployment_artifacts(
        app_id="public-smoke", auth_required=True, include_workflow=False,
    )["artifacts"]
    files["app.json"] = '{"name":"Public Smoke","authRequired":false}'

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)
    assert any("auth.required=false" in error for error in errors)


def test_scan_generated_bundle_rejects_missing_auth_in_private_manifest() -> None:
    files = _authenticated_deployment_files()
    manifest = json.loads(files["deployment.manifest.json"])
    manifest["auth"] = None
    files["deployment.manifest.json"] = json.dumps(manifest)

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)
    assert any("auth.required=true" in error for error in errors)


@pytest.mark.parametrize("intent", ["true", "false", 1, 0, None, [], {}])
def test_scan_generated_bundle_rejects_non_boolean_auth_intent(intent: object) -> None:
    errors = scan_generated_bundle({"app.json": json.dumps({"name": "Example", "authRequired": intent})})
    assert "app.json.authRequired must be a boolean" in errors


def test_scan_generated_bundle_rejects_authenticated_app_without_auth_yaml() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert any("config/auth.yaml" in error for error in errors)
    assert any("mozaiks.auth.v2" in error for error in errors)


def test_scan_generated_bundle_rejects_auth_yaml_with_provider_url_literal() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml() + "\nprovider_url: https://accounts.google.com\n"
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert any("provider_url" in error for error in errors)


def test_scan_generated_bundle_rejects_auth_yaml_with_unknown_mode() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml().replace(
        "mode: brokered_oidc",
        "mode: direct_google_oauth",
    )
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert any("mode:" in error for error in errors)


def test_scan_generated_bundle_rejects_auth_yaml_with_direct_login_method_url() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml() + """
login_methods:
  - id: google
    kind: direct_google
    label: Sign in with Google
    url: https://accounts.google.com
"""
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert any("login_methods.0.url" in error for error in errors)
    assert any("login_methods.0.kind" in error for error in errors)
    assert all("https://accounts.google.com" not in error for error in errors)


def test_scan_generated_bundle_accepts_public_signup_auth_mode() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml().replace(
        "mode: brokered_oidc\nsignup_enabled: false",
        "mode: public_self_signup\nsignup_enabled: true",
    ).replace(
        "  - id: broker\n    kind: oidc_redirect\n    label: Sign in\n    primary: true",
        "  - id: sign-in\n    kind: oidc_redirect\n    label: Sign in\n    primary: true\n"
        "  - id: create-account\n    kind: create_account\n    label: Create account\n    primary: false",
    )
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert errors == []


def test_scan_generated_bundle_rejects_auth_adapter_without_shared_implementation() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml()
    files["ui/auth/authAdapter.js"] = "async function handleCallback() {}\n"

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert any("@mozaiks/chat-ui/auth" in error for error in errors)


def test_scan_generated_bundle_rejects_auth_adapter_local_storage() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml()
    files["ui/auth/authAdapter.js"] = _auth_adapter_js() + "\nlocalStorage.setItem('token', token);\n"

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert any("regenerate the auth scaffold" in error for error in errors)


def test_scan_generated_bundle_rejects_auth_adapter_provider_specific_code() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="generic_container",
        include_dockerfiles=True,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml()
    files["ui/auth/authAdapter.js"] = _auth_adapter_js() + "\nconst provider = 'accounts.google.com';\n"

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert any("regenerate the auth scaffold" in error for error in errors)


def test_scan_generated_bundle_accepts_production_profile_readiness_only_contract() -> None:
    files = generate_deployment_artifacts(
        app_id="private-smoke",
        deployment_profile="production_container",
        include_dockerfiles=False,
        include_workflow=False,
        include_compose=False,
        auth_required=True,
    )["artifacts"]
    files["app.json"] = '{"name":"Private Smoke","authRequired":true}'
    files["config/auth.yaml"] = _auth_contract_yaml()
    files["ui/auth/authAdapter.js"] = _auth_adapter_js()
    files["ui/route_manifest.json"] = _auth_routes_json()

    errors = scan_generated_bundle(files, require_deployment_artifacts=True)

    assert errors == []
    assert ".github/workflows/readiness.yml" in files
    assert ".github/workflows/deploy.yml" not in files


def test_scan_generated_bundle_rejects_mozaikspay_saas_without_env_handles() -> None:
    files = _valid_mozaikspay_saas_bundle(include_deployment=True)
    files[".env.example"] = "OPENAI_API_KEY=\nMONGO_URI=\n"

    errors = scan_generated_bundle(
        files,
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=True,
    )

    assert any(".env.example must document" in error for error in errors)
    assert any("MOZAIKSPAY_API_BASE" in error for error in errors)


def test_scan_generated_bundle_accepts_subscription_only_mozaikspay_saas_without_token_wallets() -> None:
    files = _valid_mozaikspay_saas_bundle()
    files["config/subscriptions.yaml"] = """
schema_version: mozaiks.subscriptions.v1
label: SaaS Smoke Plans
default_plan_id: free
assignment_store:
  data_alias: subscriptions.assignments
  user_id_field: user_id
  active_statuses: [active, pending]
plans:
  - plan_id: free
    label: Free
    capabilities: []
  - plan_id: pro
    label: Pro
    capabilities: [billing_portal.read, reports.generate]
"""

    errors = scan_generated_bundle(
        files,
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=True,
    )

    assert errors == []


def test_scan_generated_bundle_rejects_token_wallets_without_usage_credit_or_quota_contract() -> None:
    files = _valid_mozaikspay_saas_bundle()
    files["config/subscriptions.yaml"] = """
schema_version: mozaiks.subscriptions.v1
label: SaaS Smoke Plans
default_plan_id: free
assignment_store:
  data_alias: subscriptions.assignments
  user_id_field: user_id
  active_statuses: [active, pending]
token_wallets:
  - wallet_id: ai_tokens
    label: AI tokens
    unit: tokens
    usage_meter_id: ai_tokens
    scope: user
    auto_debit_usage: true
plans:
  - plan_id: free
    label: Free
    capabilities: []
  - plan_id: pro
    label: Pro
    capabilities: [billing_portal.read]
"""

    errors = scan_generated_bundle(
        files,
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=True,
    )

    assert any("token_wallets must be emitted only" in error for error in errors)


def test_scan_generated_bundle_rejects_mozaikspay_saas_without_subscriptions() -> None:
    files = _valid_mozaikspay_saas_bundle()
    files.pop("config/subscriptions.yaml")

    errors = scan_generated_bundle(
        files,
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=True,
    )

    assert any("config/subscriptions.yaml" in error for error in errors)


def test_scan_generated_bundle_rejects_mozaikspay_saas_without_billing_facade() -> None:
    files = _valid_mozaikspay_saas_bundle()
    files.pop("modules/billing_portal/module.yaml")

    errors = scan_generated_bundle(
        files,
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=True,
    )

    assert any("billing_portal/module.yaml" in error for error in errors)


def test_scan_generated_bundle_rejects_mozaikspay_saas_without_runtime_usage_delegate() -> None:
    files = _valid_mozaikspay_saas_bundle()
    files["modules/billing_portal/backend/service.py"] = files[
        "modules/billing_portal/backend/service.py"
    ].replace("get_runtime_ai_usage", "get_usage_status")

    errors = scan_generated_bundle(
        files,
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=True,
    )

    assert any("get_runtime_ai_usage" in error for error in errors)


def test_scan_generated_bundle_rejects_managed_mozaikspay_saas_without_deployment_artifacts() -> None:
    errors = scan_generated_bundle(
        _valid_mozaikspay_saas_bundle(include_deployment=False),
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=True,
    )

    assert any("deployment artifacts" in error for error in errors)
    assert any("Dockerfile" in error for error in errors)


def test_scan_generated_bundle_allows_mozaikspay_saas_without_deployment_artifacts_when_not_required() -> None:
    errors = scan_generated_bundle(
        _valid_mozaikspay_saas_bundle(include_deployment=False),
        capability_packs=_mozaikspay_pack(),
        require_deployment_artifacts=False,
    )

    assert errors == []


# ---------------------------------------------------------------------------
# Pack-capability provision mechanism
# ---------------------------------------------------------------------------

_ASSIGNMENT_STORE_SUBS_YAML = """
schema_version: mozaiks.subscriptions.v1
label: Plans
default_plan_id: free
assignment_store:
  data_alias: billing.assignments
  user_id_field: user_id
  active_statuses: [active]
plans:
  - plan_id: free
    label: Free
    capabilities: []
"""


def test_scan_generated_bundle_ignores_an_inline_subscription_write_path_claim() -> None:
    """An inline provides_capabilities claim never exempts entitlement_dispatch; only a verified contract can."""
    claim = {"capability_source": "managed_capability", "provides_capabilities": ["subscription_write_path"]}
    unresolved = scan_generated_bundle(
        {"config/subscriptions.yaml": _ASSIGNMENT_STORE_SUBS_YAML}, capability_packs=[{"id": "custombilling", **claim}],
    )
    assert len(unresolved) == 1 and "Selected pack 'custombilling'" in unresolved[0], unresolved
    # mozaiks_cloud's verified contract provides only its cloud write paths.
    errors = scan_generated_bundle(
        {"config/subscriptions.yaml": _ASSIGNMENT_STORE_SUBS_YAML}, capability_packs=[{"id": "mozaiks_cloud", **claim}],
    )
    assert any("entitlement_dispatch" in error and "assignment_store" in error for error in errors)


def test_scan_generated_bundle_skips_entitlement_dispatch_for_mozaikspay_via_contract_file() -> None:
    """mozaikspay loaded with pack_source_path provides subscription_write_path via contract.yaml."""
    errors = scan_generated_bundle(
        {"config/subscriptions.yaml": _ASSIGNMENT_STORE_SUBS_YAML},
        capability_packs=_mozaikspay_pack(),
    )
    assert not any("entitlement_dispatch" in error for error in errors)


def test_scan_generated_bundle_requires_entitlement_dispatch_when_no_managed_subscription_writer() -> None:
    """assignment_store without any subscription_write_path provider requires entitlement_dispatch."""
    errors = scan_generated_bundle(
        {"config/subscriptions.yaml": _ASSIGNMENT_STORE_SUBS_YAML},
        capability_packs=[],
    )
    assert any("entitlement_dispatch" in error for error in errors)
    assert any("assignment_store" in error for error in errors)


def test_scan_generated_bundle_does_not_skip_entitlement_dispatch_for_non_managed_subscription_writer() -> None:
    """Only selected managed_capability packs can own the subscription write path."""
    errors = scan_generated_bundle(
        {"config/subscriptions.yaml": _ASSIGNMENT_STORE_SUBS_YAML},
        capability_packs=[{
            "id": "messaging",
            "capability_source": "operator_pack",
            "provides_capabilities": ["subscription_write_path"],
        }],
    )

    assert any("entitlement_dispatch" in error for error in errors)
    assert any("assignment_store" in error for error in errors)


# ---------------------------------------------------------------------------
# Schema-native page structure validation (_scan_page_schema_structure)
# ---------------------------------------------------------------------------


def test_scan_page_schema_structure_rejects_unknown_primitive() -> None:
    errors = scan_generated_bundle(
        {
            "ui/pages/orders.yaml": """
name: Orders
route: /orders
title: Orders
schema_version: mozaiks.app_page.v1
page_type: record_list
layout: full-width
sections:
  - id: orders-table
    primitive: LegacyGridWidget
    config: {}
""",
        }
    )

    assert any("page_schema.value_error" in e for e in errors)


def test_scan_page_schema_structure_accepts_canonical_primitives() -> None:
    # Spot-check a representative subset — DataTable, Form, PageHeader, SummaryStrip.
    errors = scan_generated_bundle(
        {
            "ui/pages/dashboard.yaml": """
name: Dashboard
route: /dashboard
title: Dashboard
schema_version: mozaiks.app_page.v1
page_type: record_list
layout: full-width
sections:
  - id: header
    primitive: PageHeader
    config:
      title: Dashboard
  - id: summary
    primitive: SummaryStrip
    config:
      items:
        - label: Total
          value: 1
  - id: table
    primitive: DataTable
    config:
      columns:
        - key: id
          label: ID
  - id: form
    primitive: Form
    config:
      fields:
        - name: name
          label: Name
          type: text
""",
        }
    )

    assert not any("canonical section primitive" in e for e in errors)


def test_scan_page_schema_structure_rejects_missing_required_fields() -> None:
    errors = scan_generated_bundle(
        {
            "ui/pages/broken.yaml": """
title: Missing name and route
sections: []
""",
        }
    )

    assert any("$.name: page_schema.missing" in e for e in errors)
    assert any("$.route: page_schema.missing" in e for e in errors)


def test_scan_page_schema_structure_skips_custom_pages() -> None:
    # Custom pages under ui/pages/custom/ are React escape-hatch files — not schema-native.
    errors = scan_generated_bundle(
        {
            "ui/pages/custom/SpecialDashboard.jsx": "export default function SpecialDashboard() { return null; }",
        }
    )

    # Must NOT schema-scan the custom React page.
    assert not any("canonical section primitive" in e for e in errors)

    # A YAML file under ui/pages/custom/ is not a canonical artifact: no
    # emitter writes one and no runtime loader serves one, so layout
    # classification fails it closed instead of silently skipping it.
    yaml_errors = scan_generated_bundle(
        {
            "ui/pages/custom/SpecialDashboard.yaml": "primitive: NotCanonicalAtAll\n",
        }
    )
    assert any("ui/pages/custom/SpecialDashboard.yaml" in e for e in yaml_errors)
    assert not any("canonical section primitive" in e for e in yaml_errors)


# ---------------------------------------------------------------------------
# API endpoint → module/action reference closure (_scan_page_api_endpoint_alignment)
# ---------------------------------------------------------------------------


def _simple_module_yaml(module_id: str, *action_ids: str) -> str:
    actions_yaml = "\n".join(
        f"  - id: {action_id}\n    handler_method: {action_id}" for action_id in action_ids
    )
    return f"""schema_version: mozaiks.module.v1
module:
  id: {module_id}
  handler: backend.handler:Handler
actions:
{actions_yaml if actions_yaml else "  []"}
"""


def test_scan_page_api_endpoint_alignment_skips_when_no_modules() -> None:
    # Bundle with no module.yaml files — api_endpoint closure check must not fire.
    errors = scan_generated_bundle(
        {
            "ui/pages/landing.yaml": """
name: Landing
route: /landing
sections:
  - id: cta
    primitive: Button
    api_endpoint: /api/modules/some_module/some_action
""",
        }
    )

    # The missing-module check fires on a different path; this check must stay silent.
    assert not any("not declared in this bundle" in e for e in errors)


def test_scan_page_api_endpoint_alignment_accepts_valid_endpoint() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _simple_module_yaml("orders", "list_orders", "create_order"),
            "modules/orders/backend/handler.py": "class Handler: pass\n",
            "ui/pages/orders.yaml": """
name: Orders
route: /orders
sections:
  - id: orders-table
    primitive: DataTable
    config:
      api_endpoint: /api/modules/orders/list_orders
""",
        }
    )

    assert not any("api_endpoint" in e and "not declared" in e for e in errors)


def test_scan_page_api_endpoint_alignment_rejects_undeclared_module() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _simple_module_yaml("orders", "list_orders"),
            "modules/orders/backend/handler.py": "class Handler: pass\n",
            "ui/pages/invoices.yaml": """
name: Invoices
route: /invoices
sections:
  - id: invoices-table
    primitive: DataTable
    config:
      api_endpoint: /api/modules/invoices/list_invoices
""",
        }
    )

    assert any(
        "module 'invoices' which is not declared in this bundle" in e for e in errors
    )


def test_scan_page_api_endpoint_alignment_rejects_undeclared_action() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _simple_module_yaml("orders", "list_orders"),
            "modules/orders/backend/handler.py": "class Handler: pass\n",
            "ui/pages/orders.yaml": """
name: Orders
route: /orders
sections:
  - id: orders-table
    primitive: DataTable
    api_endpoint: /api/modules/orders/delete_order
""",
        }
    )

    assert any(
        "action 'delete_order' which is not declared in modules/orders/module.yaml" in e
        for e in errors
    )


def test_scan_page_api_endpoint_alignment_checks_both_section_and_config_endpoints() -> None:
    # The scanner checks both section.api_endpoint and section.config.api_endpoint.
    errors = scan_generated_bundle(
        {
            "modules/users/module.yaml": _simple_module_yaml("users", "list_users"),
            "modules/users/backend/handler.py": "class Handler: pass\n",
            "ui/pages/admin.yaml": """
name: Admin
route: /admin
sections:
  - id: direct-ep
    primitive: DataTable
    api_endpoint: /api/modules/users/ghost_action
  - id: config-ep
    primitive: Form
    config:
      api_endpoint: /api/modules/users/another_ghost
""",
        }
    )

    assert any("ghost_action" in e for e in errors)
    assert any("another_ghost" in e for e in errors)


# ---------------------------------------------------------------------------
# Route manifest → custom page file closure (_scan_route_manifest_component_files)
# ---------------------------------------------------------------------------


def test_scan_route_manifest_component_files_passes_when_no_manifest() -> None:
    errors = scan_generated_bundle(
        {
            "ui/pages/dashboard.yaml": """
name: Dashboard
route: /dashboard
sections:
  - id: header
    primitive: PageHeader
""",
        }
    )

    assert not any("route_manifest" in e and "404" in e for e in errors)


def test_scan_route_manifest_component_files_accepts_present_jsx() -> None:
    errors = scan_generated_bundle(
        {
            "ui/route_manifest.json": '{"pages": [{"path": "/custom", "component": "CustomDashboard"}]}',
            "ui/pages/custom/CustomDashboard.jsx": "export default function CustomDashboard() { return null; }\n",
            "ui/index.js": "import CustomDashboard from './pages/custom/CustomDashboard';\n"
            "export function register(registerComponent) { registerComponent('CustomDashboard', CustomDashboard); }",
        }
    )

    assert not any("CustomDashboard" in e and "ui/route_manifest.json" in e for e in errors)


@pytest.mark.parametrize("binding", ["Main", "TimerPage"])
def test_scan_custom_route_resolves_registered_import_instead_of_component_filename(binding) -> None:
    errors = scan_generated_bundle({
        "ui/route_manifest.json": '{"pages": [{"path": "/main", "component": "Main"}]}',
        "ui/index.js": f"import {binding} from './pages/custom/main';\n"
        f"export function register(registerComponent) {{ registerComponent('Main', {binding}, {{}}); }}",
        "ui/pages/custom/main.jsx": "export default function Main() { return null; }\n",
    })
    assert not any("ui/route_manifest.json" in e or "registers component" in e for e in errors)


@pytest.mark.parametrize("mutation", ["missing_registry", "wrong_key", "wrong_binding", "wrong_import_case", "missing_file"])
def test_scan_custom_route_requires_exact_registered_file_binding(mutation) -> None:
    files = {
        "ui/route_manifest.json": '{"pages": [{"path": "/main", "component": "Main"}]}',
        "ui/index.js": "import Main from './pages/custom/Main';\n"
        "export function register(registerComponent) { registerComponent('Main', Main, {}); }",
        "ui/pages/custom/Main.jsx": "export default function Main() { return null; }\n",
    }
    if mutation == "missing_registry":
        files.pop("ui/index.js")
    elif mutation == "wrong_key":
        files["ui/index.js"] = files["ui/index.js"].replace("registerComponent('Main'", "registerComponent('Other'")
    elif mutation == "wrong_binding":
        files["ui/index.js"] = files["ui/index.js"].replace("'Main', Main", "'Main', Other")
    elif mutation == "wrong_import_case":
        files["ui/index.js"] = files["ui/index.js"].replace("./pages/custom/Main", "./pages/custom/main")
    else:
        files.pop("ui/pages/custom/Main.jsx")
    errors = scan_generated_bundle(files)
    assert any("ui/route_manifest.json" in e and "component 'Main'" in e for e in errors)


def test_scan_route_manifest_component_files_rejects_missing_jsx() -> None:
    errors = scan_generated_bundle(
        {
            "ui/route_manifest.json": '{"pages": [{"path": "/dashboard", "component": "MissingPage"}]}',
            "ui/index.js": "import MissingPage from './pages/custom/MissingPage';\n"
            "export function register(registerComponent) { registerComponent('MissingPage', MissingPage); }",
        }
    )

    assert any("MissingPage" in e and "no registered import" in e for e in errors)
    assert any("missing file 'ui/pages/custom/MissingPage.jsx'" in e for e in errors)


def test_scan_route_manifest_component_files_rejects_multiple_missing_jsx() -> None:
    errors = scan_generated_bundle(
        {
            "ui/route_manifest.json": """
{
  "pages": [
    {"path": "/alpha", "component": "AlphaPage"},
    {"path": "/beta", "component": "BetaPage"}
  ]
}
""",
            "ui/pages/custom/AlphaPage.jsx": "export default function AlphaPage() { return null; }\n",
            "ui/index.js": "import AlphaPage from './pages/custom/AlphaPage';\n"
            "import BetaPage from './pages/custom/BetaPage';\n"
            "export function register(registerComponent) { "
            "registerComponent('AlphaPage', AlphaPage); registerComponent('BetaPage', BetaPage); }",
        }
    )

    # AlphaPage present → no error for it.
    assert not any("AlphaPage" in e and "ui/route_manifest.json" in e for e in errors)
    # BetaPage missing → error.
    assert any("BetaPage" in e and "missing file" in e for e in errors)


# ---------------------------------------------------------------------------
# Page_type taxonomy (_scan_page_schema_structure — page_type branch)
# ---------------------------------------------------------------------------


def test_scan_page_schema_structure_rejects_unknown_page_type() -> None:
    errors = scan_generated_bundle(
        {
            "ui/pages/dashboard.yaml": """
name: Dashboard
route: /dashboard
title: Dashboard
schema_version: mozaiks.app_page.v1
page_type: magic_dashboard
layout: full-width
sections:
  - id: header
    primitive: PageHeader
    config:
      title: Dashboard
""",
        }
    )

    assert any("$.page_type: page_schema.literal_error" in e for e in errors)


def test_scan_page_schema_structure_accepts_canonical_page_types() -> None:
    # Spot-check several canonical page_type values.
    for page_type in ("record_list", "analytics_dashboard", "activity_feed", "settings"):
        errors = scan_generated_bundle(
            {
                f"ui/pages/{page_type}.yaml": f"""
name: Page
route: /{page_type}
title: Page
schema_version: mozaiks.app_page.v1
page_type: {page_type}
layout: full-width
sections:
  - id: s1
    primitive: PageHeader
    config:
      title: Page
""",
            }
        )
        assert not any("page_type" in e and "canonical" in e for e in errors), (
            f"page_type='{page_type}' should be accepted but got: {errors}"
        )


def test_scan_page_schema_structure_rejects_missing_page_type() -> None:
    errors = scan_generated_bundle(
        {
            "ui/pages/orders.yaml": """
schema_version: mozaiks.app_page.v1
name: Orders
route: /orders
title: Orders
layout: full-width
sections:
  - id: table
    primitive: PageHeader
    config:
      title: Orders
""",
        }
    )

    assert any("$.page_type: page_schema.missing" in e for e in errors)


# ---------------------------------------------------------------------------
# Action api_surface taxonomy (_scan_action_api_surface)
# ---------------------------------------------------------------------------


def _module_yaml_with_api_surface(module_id: str, action_id: str, api_surface: str | None) -> str:
    surface_line = f"\n    api_surface: {api_surface}" if api_surface is not None else ""
    return f"""schema_version: mozaiks.module.v1
module:
  id: {module_id}
  handler: backend.handler:Handler
actions:
  - id: {action_id}
    handler_method: {action_id}{surface_line}
"""


def test_scan_action_api_surface_rejects_unknown_value() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _module_yaml_with_api_surface(
                "orders", "list_orders", "external"
            ),
            "modules/orders/backend/handler.py": "class Handler: pass\n",
        }
    )

    assert any("api_surface 'external' is not a canonical value" in e for e in errors)


def test_scan_action_api_surface_accepts_all_canonical_values() -> None:
    for surface in ("public", "public_readonly", "internal", "admin_internal"):
        errors = scan_generated_bundle(
            {
                "modules/orders/module.yaml": _module_yaml_with_api_surface(
                    "orders", "list_orders", surface
                ),
                "modules/orders/backend/handler.py": "class Handler: pass\n",
            }
        )
        assert not any("api_surface" in e and "canonical" in e for e in errors), (
            f"api_surface='{surface}' should be accepted but got: {errors}"
        )


def test_scan_action_api_surface_accepts_null_and_absent() -> None:
    # Absent api_surface → no error.
    errors_absent = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _module_yaml_with_api_surface("orders", "op", None),
            "modules/orders/backend/handler.py": "class Handler: pass\n",
        }
    )
    assert not any("api_surface" in e for e in errors_absent)


# ---------------------------------------------------------------------------
# Event/reaction closure (_scan_event_reaction_closure)
# ---------------------------------------------------------------------------


def _events_yaml(module_id: str, *event_types: str) -> str:
    events_block = "\n".join(
        f"  - type: {et}\n    version: 1\n    description: test\n    producer: {module_id}"
        for et in event_types
    )
    return f"schema_version: mozaiks.events.v1\nevents:\n{events_block}\n"


def _reactions_yaml(reactions: list[dict]) -> str:
    lines = ["schema_version: mozaiks.reactions.v1", "reactions:"]
    for r in reactions:
        lines.append(f"  - id: {r['id']}")
        lines.append(f"    event_type: {r['event_type']}")
        lines.append("    target:")
        lines.append(f"      kind: {r['target']['kind']}")
        for k, v in r["target"].items():
            if k != "kind":
                lines.append(f"      {k}: {v}")
    return "\n".join(lines) + "\n"


def test_scan_event_reaction_closure_accepts_valid_bundle() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _simple_module_yaml("orders", "create_order"),
            "modules/orders/contracts/events.yaml": _events_yaml(
                "orders", "domain.orders.order_created"
            ),
            "modules/orders/contracts/reactions.yaml": _reactions_yaml(
                [
                    {
                        "id": "on_order_created",
                        "event_type": "domain.orders.order_created",
                        "target": {"kind": "handler", "handler_method": "handle_order_created"},
                    }
                ]
            ),
        }
    )

    assert not any("reaction" in e.lower() for e in errors)


def test_scan_event_reaction_closure_rejects_undeclared_event_type() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _simple_module_yaml("orders", "create_order"),
            "modules/orders/contracts/events.yaml": _events_yaml(
                "orders", "domain.orders.order_created"
            ),
            "modules/orders/contracts/reactions.yaml": _reactions_yaml(
                [
                    {
                        "id": "on_ghost_event",
                        "event_type": "domain.orders.ghost_event",
                        "target": {"kind": "handler", "handler_method": "handle_ghost"},
                    }
                ]
            ),
        }
    )

    assert any("ghost_event" in e and "not declared" in e for e in errors)


def test_scan_event_reaction_closure_passes_platform_namespace_events() -> None:
    # hosted.* events are platform-provided — not in bundle events.yaml.
    errors = scan_generated_bundle(
        {
            "modules/billing/module.yaml": _simple_module_yaml("billing", "refresh_status"),
            "modules/billing/contracts/reactions.yaml": _reactions_yaml(
                [
                    {
                        "id": "on_subscription_activated",
                        "event_type": "hosted.billing.subscription.activated",
                        "target": {"kind": "handler", "handler_method": "on_activated"},
                    }
                ]
            ),
        }
    )

    assert not any("not declared" in e for e in errors)


def test_scan_event_reaction_closure_rejects_unknown_target_kind() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _simple_module_yaml("orders", "create_order"),
            "modules/orders/contracts/events.yaml": _events_yaml(
                "orders", "domain.orders.order_created"
            ),
            "modules/orders/contracts/reactions.yaml": _reactions_yaml(
                [
                    {
                        "id": "on_order_created",
                        "event_type": "domain.orders.order_created",
                        "target": {"kind": "webhook"},
                    }
                ]
            ),
        }
    )

    assert any("target.kind 'webhook' is not canonical" in e for e in errors)


def test_scan_event_reaction_closure_rejects_handler_without_method() -> None:
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _simple_module_yaml("orders", "create_order"),
            "modules/orders/contracts/events.yaml": _events_yaml(
                "orders", "domain.orders.order_created"
            ),
        }
    )
    # Build a reactions.yaml with handler kind but no handler_method via raw YAML.
    bundle = {
        "modules/orders/module.yaml": _simple_module_yaml("orders", "create_order"),
        "modules/orders/contracts/events.yaml": _events_yaml(
            "orders", "domain.orders.order_created"
        ),
        "modules/orders/contracts/reactions.yaml": (
            "schema_version: mozaiks.reactions.v1\n"
            "reactions:\n"
            "  - id: missing_method\n"
            "    event_type: domain.orders.order_created\n"
            "    target:\n"
            "      kind: handler\n"
        ),
    }
    errors = scan_generated_bundle(bundle)

    assert any("handler_method" in e for e in errors)


def test_scan_event_reaction_closure_accepts_capability_reaction() -> None:
    errors = scan_generated_bundle(
        {
            "modules/commerce/module.yaml": _simple_module_yaml("commerce", "request_checkout"),
            "modules/commerce/contracts/events.yaml": _events_yaml(
                "commerce", "domain.commerce.checkout.requested"
            ),
            "modules/commerce/contracts/reactions.yaml": _reactions_yaml(
                [
                    {
                        "id": "checkout_payment_bridge",
                        "event_type": "domain.commerce.checkout.requested",
                        "target": {
                            "kind": "capability",
                            "capability_id": "mozaikspay.checkout.create_session",
                        },
                    }
                ]
            ),
        }
    )

    assert not any("reaction" in e.lower() for e in errors)


def test_scan_event_reaction_closure_accepts_notification_reaction() -> None:
    errors = scan_generated_bundle(
        {
            "modules/commerce/module.yaml": _simple_module_yaml("commerce", "pay_order"),
            "modules/commerce/contracts/events.yaml": _events_yaml(
                "commerce", "domain.commerce.order.paid"
            ),
            "modules/commerce/contracts/reactions.yaml": _reactions_yaml(
                [
                    {
                        "id": "order_receipt",
                        "event_type": "domain.commerce.order.paid",
                        "target": {
                            "kind": "notification",
                            "notification_id": "commerce_order_receipt",
                        },
                    }
                ]
            ),
        }
    )

    assert not any("reaction" in e.lower() for e in errors)


def test_scan_event_reaction_closure_passes_when_no_reactions_present() -> None:
    # Bundle with no reactions.yaml at all — check must not fire.
    errors = scan_generated_bundle(
        {
            "modules/orders/module.yaml": _simple_module_yaml("orders", "list_orders"),
            "modules/orders/contracts/events.yaml": _events_yaml(
                "orders", "domain.orders.order_created"
            ),
        }
    )

    assert not any("reaction" in e.lower() for e in errors)


# ---------------------------------------------------------------------------
# Mutation tests — each breaks one reference and verifies early detection
# ---------------------------------------------------------------------------


def _full_crud_bundle() -> dict[str, str]:
    """A representative CRUD bundle with module, events, and reactions wired."""
    return {
        "app.json": '{"name":"Orders"}',
        "modules/orders/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: orders
  handler: backend.handler:OrdersHandler
actions:
  - id: list_orders
    handler_method: list_orders
    api_surface: public_readonly
  - id: create_order
    handler_method: create_order
    emits:
      - domain.orders.order_created
""",
        "modules/orders/backend/handler.py": "class OrdersHandler: pass\n",
        "modules/orders/contracts/events.yaml": """
schema_version: mozaiks.events.v1
events:
  - type: domain.orders.order_created
    version: 1
    description: Emitted after an order is created.
    producer: orders
    payload_schema:
      type: object
      properties:
        order_id: {type: string}
""",
        "modules/orders/contracts/reactions.yaml": """
schema_version: mozaiks.reactions.v1
reactions:
  - id: on_order_created_notify
    event_type: domain.orders.order_created
    target:
      kind: notification
      notification_id: order_receipt
""",
        "ui/pages/orders.yaml": """
schema_version: mozaiks.app_page.v1
name: Orders
route: /orders
title: Orders
page_type: record_list
layout: full-width
sections:
  - id: orders-table
    primitive: DataTable
    config:
      columns:
        - key: id
          label: ID
      api_endpoint: /api/modules/orders/list_orders
""",
    }


def test_full_crud_bundle_passes_all_checks() -> None:
    errors = scan_generated_bundle(_full_crud_bundle())
    assert errors == [], f"Clean CRUD bundle should pass all checks: {errors}"


def test_mutation_unknown_api_surface_caught_early() -> None:
    bundle = _full_crud_bundle()
    bundle["modules/orders/module.yaml"] = bundle["modules/orders/module.yaml"].replace(
        "api_surface: public_readonly", "api_surface: semi_public"
    )
    errors = scan_generated_bundle(bundle)
    assert any("api_surface 'semi_public' is not a canonical value" in e for e in errors)


def test_mutation_unknown_page_type_caught_early() -> None:
    bundle = _full_crud_bundle()
    bundle["ui/pages/orders.yaml"] = bundle["ui/pages/orders.yaml"].replace(
        "page_type: record_list", "page_type: unknown_layout"
    )
    errors = scan_generated_bundle(bundle)
    assert any("$.page_type: page_schema.literal_error" in e for e in errors)


def test_mutation_orphaned_reaction_event_caught_early() -> None:
    bundle = _full_crud_bundle()
    bundle["modules/orders/contracts/reactions.yaml"] = bundle[
        "modules/orders/contracts/reactions.yaml"
    ].replace("domain.orders.order_created", "domain.orders.ghost_event")
    errors = scan_generated_bundle(bundle)
    assert any("ghost_event" in e and "not declared" in e for e in errors)


def test_mutation_bad_reaction_target_kind_caught_early() -> None:
    bundle = _full_crud_bundle()
    bundle["modules/orders/contracts/reactions.yaml"] = bundle[
        "modules/orders/contracts/reactions.yaml"
    ].replace("kind: notification", "kind: webhook")
    errors = scan_generated_bundle(bundle)
    assert any("target.kind 'webhook' is not canonical" in e for e in errors)


def test_mutation_missing_api_endpoint_module_caught_early() -> None:
    bundle = _full_crud_bundle()
    bundle["ui/pages/orders.yaml"] = bundle["ui/pages/orders.yaml"].replace(
        "/api/modules/orders/list_orders", "/api/modules/ghost_module/list_orders"
    )
    errors = scan_generated_bundle(bundle)
    assert any("module 'ghost_module' which is not declared" in e for e in errors)


def test_payment_provider_id_cannot_replace_connector_service():
    from factory_app.workflows.AppGenerator.tools.generated_bundle_scanner import (
        _scan_payment_provider_leaks,
    )

    wrong_key = _MOZAIKSPAY_REQUIREMENT.replace("service: mozaikspay", "service: mozaiks_pay")
    errors = _scan_payment_provider_leaks({"config/integrations.yaml": wrong_key})
    assert any("must use service 'mozaikspay'" in error for error in errors)
