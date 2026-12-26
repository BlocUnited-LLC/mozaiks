from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError


class AlternativePrice(BaseModel):
    amount_cents: int = Field(ge=0)
    currency: str = Field(pattern=r"^[A-Za-z]{3}$")
    interval: Literal["day", "week", "month", "year"]


class AlternativePlan(BaseModel):
    plan_id: str
    label: str
    price: AlternativePrice
    effective_at: str


class RenewalReview(BaseModel):
    """Public subscriber projection. Never forward provider or account identifiers."""

    review_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    version: int = Field(ge=0)
    subject: str
    body: str
    status: str
    renewal_at: str
    deadline: str
    first_charge_at: str | None = None
    can_cancel: bool = False
    can_consent: bool = False
    can_switch: bool = False
    alternatives: list[AlternativePlan] = Field(default_factory=list)


def safe_review_response(raw: dict[str, Any], review_id: str | None) -> dict[str, Any]:
    refused = {"success": False, "reviews": []}
    if raw.get("success") is not True or not isinstance(raw.get("reviews"), list):
        return refused
    try:
        reviews = [RenewalReview.model_validate(item, strict=True) for item in raw["reviews"]]
    except ValidationError:
        return refused
    if review_id and any(review.review_id != review_id for review in reviews):
        return refused
    if len({r.review_id for r in reviews}) != len(reviews):
        return refused
    return {"success": True, "reviews": [r.model_dump() for r in reviews]}


@dataclass(frozen=True)
class SubscriptionStatus:
    success: bool
    found: bool = False
    plan_id: str | None = None
    plan_name: str | None = None
    status: str | None = None
    starts_at: str | None = None
    expires_at: str | None = None
    on_free_plan: bool = True

    @classmethod
    def from_hosted(cls, raw: dict[str, Any]) -> SubscriptionStatus:
        return cls(
            success=bool(raw.get("success", True)),
            found=bool(raw.get("found", False)),
            plan_id=raw.get("plan_id"),
            plan_name=raw.get("plan_name"),
            status=raw.get("status"),
            starts_at=raw.get("starts_at"),
            expires_at=raw.get("expires_at"),
            on_free_plan=bool(raw.get("on_free_plan", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "found": self.found,
            "plan_id": self.plan_id,
            "plan_name": self.plan_name,
            "status": self.status,
            "starts_at": self.starts_at,
            "expires_at": self.expires_at,
            "on_free_plan": self.on_free_plan,
        }


def safe_portal_response(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "success": bool(raw.get("success", False)),
        "portal_url": raw.get("portal_url"),
        "return_url": raw.get("return_url"),
        "error": raw.get("error") or raw.get("error_code"),
    }


def safe_checkout_response(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "success": bool(raw.get("success", False)),
        "checkout_url": raw.get("checkout_url"),
        "success_url": raw.get("success_url"),
        "cancel_url": raw.get("cancel_url"),
        "plan_id": raw.get("plan_id"),
        "product_id": raw.get("product_id"),
        "wallet_id": raw.get("wallet_id"),
        "token_amount": raw.get("token_amount"),
        "amount_cents": raw.get("amount_cents"),
        "currency": raw.get("currency"),
        "error": raw.get("error") or raw.get("error_code"),
    }


# Provider statuses as one small, provider-neutral vocabulary for display.
_DISPLAY_STATUS = {
    "active": "active",
    "trialing": "trialing",
    "pending": "pending",
    "incomplete": "pending",
    "past_due": "past_due",
    "unpaid": "past_due",
    "cancelled": "ended",
    "canceled": "ended",
    "expired": "ended",
}


def _expired(value: str | None) -> bool:
    if not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed <= datetime.now(UTC)


def _plan_catalog(catalog: dict[str, Any], product_id: str | None) -> dict[str, Any]:
    products = catalog.get("products") or []
    if not products:
        return catalog
    selected = product_id or catalog.get("default_product_id")
    return next((item for item in products if item.get("product_id") == selected), products[0])


def _assignment_state(view: Any, product: dict[str, Any]) -> tuple[bool, str]:
    """Use the configured assignment status for the marker, never a display alias."""
    if view is None or not view.plan_id:
        return False, "free"
    if _expired(view.expires_at):
        return False, "ended"
    store = product.get("assignment_store") or {}
    current = view.status in store.get("active_statuses", [])
    status = _DISPLAY_STATUS.get(view.status, "unknown")
    # A cancelled plan can remain current until its paid-through date.
    if (current and status == "ended") or (not current and status in {"active", "trialing"}):
        status = "unknown"
    return current, status


def _recorded_or_offered(recorded: Any, offered: Any) -> list[Any]:
    if recorded is not None:
        return [dict(item) for item in recorded]
    return list(offered or [])


def mark_current_plan(view: Any, catalog: dict[str, Any], plans: list[dict[str, Any]]) -> str | None:
    """Mark this customer's offer copies only. Activation and payment issues preclude a second purchase."""
    product = _plan_catalog(catalog, getattr(view, "product_id", None))
    current, status = _assignment_state(view, product)
    reason = {
        "pending": "Your plan is being activated.",
        "past_due": "Update your payment method in Plan & billing.",
    }.get(status)
    if reason:
        for plan in plans:
            if plan["plan_id"] == view.plan_id:
                plan.update(disabled=True, disabled_reason=reason)
    return view.plan_id if current else product.get("default_plan_id")


def my_subscription_response(view: Any, catalog: dict[str, Any], wallets: list[Any]) -> dict[str, Any]:
    """Display fields only: no provider, customer or subscription identifiers."""
    product = _plan_catalog(catalog, getattr(view, "product_id", None))
    plans = {plan["plan_id"]: plan for plan in product.get("plans") or []}
    default_plan_id = product.get("default_plan_id")
    _, status = _assignment_state(view, product)
    plan_id = getattr(view, "plan_id", None)
    free = view is None or not plan_id or plan_id == default_plan_id or status == "ended"
    response: dict[str, Any] = {
        "success": True,
        "on_free_plan": free,
        "plan_id": default_plan_id if free else plan_id,
        "name": None,
        "price_display": None,
        "status": "free" if free else status,
        "current_period_end": None,
        "cancel_at_period_end": None,
        "scheduled_change": None,
        "allowances": [],
    }
    plan = plans.get(response["plan_id"] or "") or {}
    if free:
        response["name"] = plan.get("label") or response["plan_id"]
        return response
    # A plan can be repriced under the same ID. Only a recorded price belongs to this customer.
    response["name"] = getattr(view, "plan_label", None) or plan.get("label") or response["plan_id"]
    price = view.plan_price
    if price:
        display = price.get("display")
        amount, currency, interval = price.get("amount_cents"), price.get("currency"), price.get("interval")
        if not display and isinstance(amount, int) and isinstance(currency, str) and interval:
            whole, cents = divmod(amount, 100)
            display = f"{currency.upper()} {whole}.{cents:02d}/{interval}"
        response["price_display"] = display or None
    units = {
        wallet.get("wallet_id"): wallet.get("unit")
        for wallet in wallets if isinstance(wallet, dict) and wallet.get("wallet_id")
    }
    response["allowances"] = [
        {
            "wallet_id": item.get("wallet_id") or "ai_tokens",
            "label": item.get("label"),
            "unit": units.get(item.get("wallet_id") or "ai_tokens") or "tokens",
            "amount": item.get("amount"),
            "cadence": item.get("cadence") or "monthly",
        }
        for item in _recorded_or_offered(getattr(view, "token_allowances", None), plan.get("token_allowances"))
        if isinstance(item, dict) and isinstance(item.get("amount"), int)
    ]
    response["current_period_end"] = view.expires_at
    response["cancel_at_period_end"] = view.cancel_at_period_end
    if view.scheduled_plan_id and view.scheduled_change_at:
        target = plans.get(view.scheduled_plan_id) or {}
        response["scheduled_change"] = {
            "plan_id": view.scheduled_plan_id,
            "name": target.get("label") or view.scheduled_plan_id,
            "effective_at": view.scheduled_change_at,
        }
    return response
