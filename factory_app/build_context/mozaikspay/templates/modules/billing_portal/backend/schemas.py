from __future__ import annotations

from dataclasses import dataclass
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
