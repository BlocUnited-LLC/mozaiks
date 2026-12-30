from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError
from services.integrations.mozaikspay_client import MozaiksPayClient

from mozaiksai.core.runtime.app.entitlements import ConfiguredEntitlementAdapter
from mozaiksai.core.runtime.app.live_catalog import live_catalog_snapshot
from mozaiksai.core.runtime.app.subscriptions_loader import PlanPriceDef, SubscriptionsConfig

from .schemas import (
    SubscriptionStatus,
    mark_current_plan,
    my_subscription_response,
    safe_checkout_response,
    safe_portal_response,
    safe_review_response,
)


def _auth_token_from_ctx(ctx: Any) -> str | None:
    for attr in ("auth_token", "authorization"):
        value = getattr(ctx, attr, None)
        if isinstance(value, str) and value:
            return value
    headers = getattr(ctx, "headers", None)
    if isinstance(headers, dict):
        value = headers.get("Authorization") or headers.get("authorization")
        if isinstance(value, str) and value:
            return value
    return None


def _ctx_scope(ctx: Any) -> dict[str, str | None]:
    return {
        "user_id": getattr(ctx, "user_id", None),
        "tenant_id": getattr(ctx, "tenant_id", None),
        "workspace_id": getattr(ctx, "workspace_id", None),
    }


def _subscriber_scope(ctx: Any) -> dict[str, str | None] | None:
    """Only sign claims bound to the authenticated actor or verified host membership."""
    principal = getattr(getattr(ctx, "persistence", None), "principal", None)
    if getattr(principal, "source", None) != "authenticated" or not principal.user_id:
        return None
    verified = _ctx_scope(principal)
    return verified if verified == _ctx_scope(ctx) else None


def _subscriptions_config() -> dict[str, Any]:
    candidates: list[Path] = []
    active_app_root: Path | None = None
    try:
        from mozaiksai.core.workflow.paths import resolve_active_app_root

        active_app_root = resolve_active_app_root()
    except Exception:
        active_app_root = None

    if active_app_root is not None:
        candidates.append(active_app_root / "config" / "subscriptions.yaml")

    cwd = Path.cwd()
    candidates.extend(
        [
            cwd / "config" / "subscriptions.yaml",
            cwd / "app" / "config" / "subscriptions.yaml",
        ]
    )

    seen: set[Path] = set()
    for subs_path in candidates:
        resolved = subs_path.resolve()
        if resolved in seen or not resolved.exists():
            continue
        seen.add(resolved)
        try:
            import yaml

            raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
        except Exception:
            continue
        return raw if isinstance(raw, dict) else {}
    return {}


async def subscription_catalog_source(app_id: str) -> dict[str, Any] | None:
    return await MozaiksPayClient(app_id=app_id).subscription_catalog()


async def _catalog(ctx: Any) -> tuple[dict[str, Any], int]:
    raw = _subscriptions_config()
    if ctx is None:
        return raw, 0
    catalog, revision = await live_catalog_snapshot(
        ctx.app_id, SubscriptionsConfig.model_validate(raw), source=subscription_catalog_source,
    )
    return catalog.model_dump(mode="json", exclude_none=True), revision


def _safe_https_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme == "https" and bool(parsed.netloc)


def _positive_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _safe_plan(plan: dict[str, Any]) -> dict[str, Any]:
    public_plan = {
        "plan_id": plan.get("plan_id", ""),
        "label": plan.get("label", ""),
        "description": plan.get("description", ""),
        "capabilities": plan.get("capabilities", []),
        "usage_limits": plan.get("usage_limits", []),
        "token_allowances": plan.get("token_allowances", []),
    }
    if plan.get("price") is None:
        return public_plan
    try:
        price = PlanPriceDef.model_validate(plan["price"])
    except ValidationError:
        return public_plan
    public_plan["price"] = price.model_dump(exclude_none=True)
    if price.display:
        public_plan["price_display"] = price.display
    else:
        whole, cents = divmod(price.amount_cents, 100)
        public_plan["price_display"] = f"{price.currency.upper()} {whole}.{cents:02d}/{price.interval}"
    return public_plan


def _safe_token_wallet(wallet: dict[str, Any]) -> dict[str, Any]:
    return {
        "wallet_id": wallet.get("wallet_id", ""),
        "label": wallet.get("label", ""),
        "unit": wallet.get("unit", ""),
        "usage_meter_id": wallet.get("usage_meter_id", ""),
        "scope": wallet.get("scope", ""),
        "auto_debit_usage": bool(wallet.get("auto_debit_usage", False)),
        "depleted_balance": wallet.get("depleted_balance") or None,
    }


def _safe_top_up_product(product: dict[str, Any]) -> dict[str, Any]:
    raw_price = product.get("price")
    price = raw_price if isinstance(raw_price, dict) else {}
    currency = str(price.get("currency") or "usd").strip().lower()
    return {
        "product_id": product.get("product_id", ""),
        "label": product.get("label", ""),
        "description": product.get("description", ""),
        "wallet_id": product.get("wallet_id", "ai_tokens"),
        "token_amount": _positive_int(product.get("token_amount")),
        "price": {
            "amount_cents": _positive_int(price.get("amount_cents")),
            "currency": currency if len(currency) == 3 else "usd",
            "display": str(price.get("display") or "").strip(),
        },
        "active": bool(product.get("active", True)),
    }


class BillingPortalService:
    def __init__(
        self,
        mozaikspay_client: MozaiksPayClient | None = None,
        *,
        assignment_collection: Any | None = None,
    ) -> None:
        self._mozaikspay_client = mozaikspay_client
        # Tests may bind the assignment store; the runtime resolves it from the data alias.
        self._assignment_collection = assignment_collection

    async def _subscription_view(self, ctx: Any, catalog: dict[str, Any], scope: dict[str, Any]) -> Any:
        resolver = (lambda _alias: self._assignment_collection) if self._assignment_collection is not None else None
        adapter = ConfiguredEntitlementAdapter(
            config=SubscriptionsConfig.model_validate(catalog), collection_resolver=resolver,
        )
        return await adapter.subscription_view(app_id=ctx.app_id, **scope)

    async def _current_plan(
        self, ctx: Any, catalog: dict[str, Any], plans: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """The signed-in customer's own plan for the public catalog, or no marker."""
        scope = _subscriber_scope(ctx) if ctx is not None else None
        if scope is None or not getattr(ctx, "app_id", None):
            return {}
        try:
            plan_id = mark_current_plan(await self._subscription_view(ctx, catalog, scope), catalog, plans)
        except Exception:
            # The catalog still renders when the plan cannot be read; no plan is marked.
            return {}
        return {"current_plan_id": plan_id} if plan_id else {}

    async def get_my_subscription(self, ctx: Any) -> dict[str, Any]:
        """The signed-in customer's own plan. No input selects another subject."""
        scope = _subscriber_scope(ctx)
        if scope is None or not getattr(ctx, "app_id", None):
            return {"success": False, "error_code": "SIGN_IN_REQUIRED"}
        try:
            catalog, _ = await _catalog(ctx)
            view = await self._subscription_view(ctx, catalog, scope)
        except Exception:
            # Never claim Free when the plan could not be read.
            return {"success": False, "error_code": "SUBSCRIPTION_UNAVAILABLE"}
        return my_subscription_response(view, catalog, _subscriptions_config().get("token_wallets") or [])

    def _client(self, ctx: Any) -> MozaiksPayClient:
        if self._mozaikspay_client is not None:
            return self._mozaikspay_client
        return MozaiksPayClient(
            auth_token=_auth_token_from_ctx(ctx),
            app_id=getattr(ctx, "app_id", None),
        )

    async def get_subscription_status(self, ctx: Any) -> dict[str, Any]:
        raw = await self._client(ctx).get_subscription_status_for_scope(**_ctx_scope(ctx))
        return SubscriptionStatus.from_hosted(raw).to_dict()

    async def review_subscription_change(self, ctx: Any, *, review_id: str | None = None) -> dict[str, Any]:
        scope = _subscriber_scope(ctx)
        if scope is None or (
            review_id is not None and (not isinstance(review_id, str) or not re.fullmatch("[0-9a-f]{64}", review_id))
        ):
            return {"success": False, "reviews": []}
        raw = await self._client(ctx).subscription_review(review_id=review_id, **scope)
        return safe_review_response(raw, review_id)

    async def decide_subscription_change(
        self, ctx: Any, *, review_id: str, version: int, action: str, plan_id: str | None = None,
    ) -> dict[str, Any]:
        refused = {"success": False, "reviews": []}
        # The authenticated module route enforces POST. A workflow, event or
        # trusted internal dispatch cannot give consent on the subscriber's behalf.
        authority = getattr(ctx, "dispatch_authority", None)
        if (getattr(getattr(ctx, "dispatch_provenance", None), "surface", None) != "http_module_dispatch"
                or getattr(authority, "kind", None) != "authenticated_user"
                or authority.permission_mode != "enforce" or authority.actor_id != ctx.user_id):
            return refused
        if (not review_id or type(version) is not int or version < 0
                or action not in ("consent", "cancel", "switch")
                or (plan_id is not None and (not isinstance(plan_id, str) or not plan_id.strip()))
                or (action == "switch") != (plan_id is not None)):
            return refused
        current = await self.review_subscription_change(ctx, review_id=review_id)
        if not current["reviews"]:
            return refused
        review = current["reviews"][0]
        if review["version"] != version or not review[f"can_{action}"]:
            return refused
        decision = {"action": action, "version": version}
        if action == "switch":
            if not any(plan["plan_id"] == plan_id for plan in review["alternatives"]):
                return refused
            decision["plan_id"] = plan_id
        scope = _subscriber_scope(ctx)
        if scope is None:
            return refused
        raw = await self._client(ctx).subscription_review(review_id=review_id, decision=decision, **scope)
        return safe_review_response(raw, review_id)

    async def get_usage_status(
        self,
        ctx: Any,
        *,
        limit: int = 500,
        **_: Any,
    ) -> dict[str, Any]:
        client = self._client(ctx)
        runtime_ai_usage = await client.get_runtime_ai_usage(limit=limit)
        return {
            "success": True,
            "runtime_ai_usage": runtime_ai_usage,
            "source": "mozaikspay_facade",
        }

    async def get_token_status(
        self,
        ctx: Any,
        *,
        limit: int = 500,
        **_: Any,
    ) -> dict[str, Any]:
        config = _subscriptions_config()
        runtime_ai_usage = await self._client(ctx).get_runtime_ai_usage(limit=limit)
        token_wallets = [
            _safe_token_wallet(wallet)
            for wallet in (config.get("token_wallets") or [])
            if isinstance(wallet, dict)
        ]
        top_up_products = [
            _safe_top_up_product(product)
            for product in (config.get("top_up_products") or [])
            if isinstance(product, dict) and product.get("active", True)
        ]
        return {
            "success": True,
            "runtime_ai_usage": runtime_ai_usage,
            "token_wallets": token_wallets,
            "top_up_products": top_up_products,
            "source": "mozaikspay_facade",
        }

    async def list_plans(self, ctx: Any) -> dict[str, Any]:
        raw, revision = await _catalog(ctx)
        plans = [_safe_plan(plan) for plan in raw.get("plans", []) if isinstance(plan, dict)]
        top_up_products = raw.get("top_up_products", [])
        current = await self._current_plan(ctx, raw, plans)
        return {
            **current,
            "success": True,
            "revision": revision,
            "default_plan_id": raw.get("default_plan_id") or "",
            "plans": plans,
            "top_up_products": [
                _safe_top_up_product(product)
                for product in top_up_products
                if isinstance(product, dict) and product.get("active", True)
            ],
            "pricing_catalog": raw.get("pricing_catalog") or {},
        }

    async def start_subscription_checkout(
        self,
        ctx: Any,
        *,
        plan_id: str,
        success_url: str,
        cancel_url: str,
        revision: int | None = None,
        customer_email: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        if not isinstance(plan_id, str) or not plan_id.strip():
            return {"success": False, "error_code": "INVALID_INPUT", "detail": "plan_id is required"}
        if not _safe_https_url(success_url) or not _safe_https_url(cancel_url):
            return {
                "success": False,
                "error_code": "INVALID_INPUT",
                "detail": "success_url and cancel_url must be https URLs",
            }
        stale = {"success": False, "error_code": "CATALOG_CHANGED", "detail": "Review the current plan prices."}
        if revision is not None and (type(revision) is not int or revision < 0):
            return stale
        catalog, current = await _catalog(ctx)
        if (revision or 0) != current:
            return stale
        plan = next((item for item in catalog.get("plans", []) if item["plan_id"] == plan_id), None)
        if plan is None:
            return {"success": False, "error_code": "PLAN_UNAVAILABLE", "detail": "Choose a current paid plan."}
        if not plan.get("price"):
            # The default (free) plan is never bought through checkout.
            return {"success": False, "error_code": "PLAN_NOT_CHECKOUTABLE", "detail": "This plan needs no checkout."}
        raw = await self._client(ctx).create_subscription_checkout_session(
            plan_id=plan_id,
            **({"revision": current} if current else {}),
            success_url=success_url,
            cancel_url=cancel_url,
            customer_email=customer_email,
            **_ctx_scope(ctx),
        )
        return safe_checkout_response(raw)

    async def start_token_top_up(
        self,
        ctx: Any,
        *,
        product_id: str,
        success_url: str,
        cancel_url: str,
        **_: Any,
    ) -> dict[str, Any]:
        if not product_id:
            return {"success": False, "error_code": "INVALID_INPUT", "detail": "product_id is required"}
        if not _safe_https_url(success_url) or not _safe_https_url(cancel_url):
            return {
                "success": False,
                "error_code": "INVALID_INPUT",
                "detail": "success_url and cancel_url must be https URLs",
            }
        products = [
            product
            for product in (_subscriptions_config().get("top_up_products") or [])
            if isinstance(product, dict) and product.get("product_id") == product_id
        ]
        if not products:
            return {"success": False, "error_code": "TOKEN_TOP_UP_PRODUCT_NOT_FOUND"}
        product = _safe_top_up_product(products[0])
        price = product["price"]
        if product["token_amount"] <= 0 or price["amount_cents"] <= 0:
            return {"success": False, "error_code": "TOKEN_TOP_UP_PRODUCT_NOT_FOUND"}
        raw = await self._client(ctx).create_token_top_up_session(
            product_id=product["product_id"],
            wallet_id=product["wallet_id"],
            token_amount=product["token_amount"],
            amount_cents=price["amount_cents"],
            currency=price["currency"],
            success_url=success_url,
            cancel_url=cancel_url,
            **_ctx_scope(ctx),
        )
        return safe_checkout_response(raw)

    async def open_billing_portal(
        self,
        ctx: Any,
        *,
        return_url: str,
        **_: Any,
    ) -> dict[str, Any]:
        if not return_url:
            return {"success": False, "error_code": "INVALID_INPUT", "detail": "return_url is required"}
        if not _safe_https_url(return_url):
            return {"success": False, "error_code": "INVALID_INPUT", "detail": "return_url must be an https URL"}
        raw = await self._client(ctx).create_billing_portal_session(
            return_url=return_url,
            **_ctx_scope(ctx),
        )
        return safe_portal_response(raw)

    async def handle_subscription_event(
        self,
        ctx: Any,
        status: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "success": True,
            "handled": True,
            "status": status,
            "plan_id": payload.get("plan_id"),
        }
