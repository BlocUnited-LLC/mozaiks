"""Targeted subscriber delivery through the loaded app's notification contracts."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from smtplib import SMTPRecipientsRefused, SMTPResponseException
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints
from pymongo.errors import DuplicateKeyError

from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE
from mozaiksai.core.profile.identity import account_profile_collection, account_profile_id
from mozaiksai.core.runtime.composition.module_event_router import ModuleEventRouter

Identity = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=256, pattern=r"^\S+$")]
Stage = Literal["price_change", "switch_confirmed", "cancel_confirmed", "consent_confirmed", "superseded"]
_STAGE_ORDER = {"price_change": 0, "consent_confirmed": 1, "switch_confirmed": 2, "cancel_confirmed": 3, "superseded": 4}
_EVENT = "hosted.billing.subscription.notice"


class SubscriberNotice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_id: Identity
    user_id: Identity
    tenant_id: Identity | None = None
    workspace_id: Identity | None = None
    subscription_id: Identity
    revision: int = Field(strict=True, ge=0, le=2**63 - 1)
    stage: Stage
    subject: str = Field(strict=True, min_length=1, max_length=256, pattern=r"^[^\r\n]*\S[^\r\n]*$")
    body: str = Field(strict=True, min_length=1, max_length=12000, pattern=r"\S")
    review_id: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
    email_required: StrictBool = False

    def envelope(self, event_id: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "stage": self.stage, "revision": self.revision, "user_id": self.user_id,
            "subject": self.subject, "body": self.body,
        }
        if self.stage == "price_change":
            payload["review_id"] = self.review_id
        return {
            "id": event_id, "type": _EVENT,
            "tenant": {"app_id": self.app_id, "tenant_id": self.tenant_id, "workspace_id": self.workspace_id},
            "payload": payload,
        }


class StaleNotice(ValueError):
    """An older revision, a changed recipient, or conflicting content lost the delivery fence."""


class NoticeUnavailable(RuntimeError):
    """A durable notification could not be confirmed."""


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def _email_adapter(root: Path | None) -> Any:
    if not root or not os.getenv("SMTP_HOST") or not os.getenv("SMTP_FROM"):
        return None
    path = (root / "services/adapters/notifications/email.py").resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("app_notification_email", path)
    if spec is None or spec.loader is None:
        return None
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    return adapter.send_email


async def _email(command: SubscriberNotice, profile: dict[str, Any], root: Path | None) -> str:
    if profile.get("email_verified") is not True or not profile.get("email"):
        return "unavailable"
    body = command.body
    try:
        send = _email_adapter(root)
        if not send:
            return "unavailable"
        if command.stage == "price_change":
            # Only the deployed app's configured origin may receive a review link.
            origin = urlsplit(os.getenv("MOZAIKS_APP_URL", ""))
            if (origin.scheme != "https" or not origin.hostname or origin.username or origin.password
                    or origin.query or origin.fragment or origin.path not in {"", "/"} or "\\" in origin.netloc):
                return "unavailable"
            body += f"\n\nReview your options, change plan or cancel subscription:\nhttps://{origin.netloc}/billing?review_id={command.review_id}"
    except Exception:
        return "failed"
    try:
        accepted = await send(to=profile["email"], subject=command.subject, body=body)
        return "delivered" if accepted is True else "failed"
    except (SMTPResponseException, SMTPRecipientsRefused, ValueError, ConnectionRefusedError):
        return "failed"
    except Exception:
        # An interrupted SMTP acknowledgement may already have delivered the
        # message. Reconciliation must settle it before another send.
        return "pending"


async def _advance(heads: Any, command: SubscriberNotice, group: str, event_id: str, payload_hash: str) -> None:
    """Atomically fence older revisions and mutually exclusive subscriber decisions."""
    subject = _digest(command.user_id, command.tenant_id, command.workspace_id)
    next_head = {
        "_id": group, "event_id": event_id, "subject": subject, "review_id": command.review_id,
        "revision": command.revision, "stage": command.stage, "payload_hash": payload_hash,
    }
    for _ in range(4):
        previous = await heads.find_one({"_id": group})
        if not previous:
            try:
                await heads.insert_one(next_head)
                return
            except DuplicateKeyError:
                continue
        if previous["subject"] != subject or previous["revision"] > command.revision:
            raise StaleNotice
        if previous["event_id"] == event_id:
            if previous["payload_hash"] != payload_hash:
                raise StaleNotice
            return
        if previous["revision"] == command.revision and (
            previous["review_id"] != command.review_id or _STAGE_ORDER[previous["stage"]] >= _STAGE_ORDER[command.stage]
        ):
            raise StaleNotice
        result = await heads.replace_one({"_id": group, "event_id": previous["event_id"]}, next_head)
        if result.matched_count:
            return
    raise NoticeUnavailable


async def deliver_subscriber_notice(
    command: SubscriberNotice, *, client: Any, router: ModuleEventRouter, root: Path | None,
) -> dict[str, Any]:
    """The authenticated billing sender resolves the purchased assignment and its contact."""
    profile = await account_profile_collection(client).find_one({
        "_id": account_profile_id(command.app_id, command.user_id),
        "app_id": command.app_id, "user_id": command.user_id,
    }, {"email": 1, "email_verified": 1, "verified_workspace": 1}, collation={"locale": "simple"})
    if not profile or (command.tenant_id or command.workspace_id) and (
        not command.workspace_id or not command.tenant_id or profile.get("verified_workspace") != {
            "workspace_id": command.workspace_id, "tenant_id": command.tenant_id,
        }
    ):
        raise StaleNotice
    group = _digest(command.app_id, command.subscription_id)
    event_id = _digest(group, command.revision, command.stage)
    payload_hash = _digest(command.model_dump())
    heads = client[SYSTEM_DATABASE]["SubscriberNoticeHeads"]
    receipts = client[SYSTEM_DATABASE]["SubscriberNoticeReceipts"]
    alerts = client["mozaiks"]["platform_notifications"]
    await _advance(heads, command, group, event_id, payload_hash)
    try:
        await receipts.insert_one({
            "_id": event_id, "group": group, "revision": command.revision, "stage": command.stage,
            "payload_hash": payload_hash, "created_at": datetime.now(UTC), "attempts": 0,
            "email": "unavailable",
        })
        replayed = False
    except DuplicateKeyError:
        replayed = True
    receipt = await receipts.find_one({"_id": event_id, "payload_hash": payload_hash})
    if not receipt:
        raise StaleNotice
    await receipts.update_one({"_id": event_id}, {"$inc": {"attempts": 1}, "$set": {"last_attempt": datetime.now(UTC)}})
    # Retain the historical notice, but retire the original review link even
    # when the replacement cannot yet be delivered.
    retired = {"$unset": {"context.review_id": ""}, "$set": {"context.superseded": True, "status": "read"}}
    earlier = [stage for stage, rank in _STAGE_ORDER.items() if rank < _STAGE_ORDER[command.stage]]
    old = {"group": group, "$or": [
        {"revision": {"$lt": command.revision}},
        {"revision": command.revision, "stage": {"$in": earlier}},
    ]}
    old_events = await receipts.distinct("_id", old)
    if old_events:
        await alerts.update_many({"app_id": command.app_id, "event_type": _EVENT, "source_event_id": {"$in": old_events}}, retired)
    current = {"_id": group, "event_id": event_id}
    if not await heads.find_one(current):
        raise StaleNotice
    if not receipt.get("notice_id"):
        if not await router.deliver_direct_notification(
            module_id="billing_portal", notification_id="subscriber_notice", event_type=_EVENT,
            envelope=command.envelope(event_id),
        ):
            raise NoticeUnavailable
        stored = await alerts.find_one({
            "app_id": command.app_id, "event_type": _EVENT, "source_event_id": event_id,
            "module_id": "billing_portal", "rule_id": "subscriber_notice", "audience.user_ids": [command.user_id],
            "tenant_id": command.tenant_id, "workspace_id": command.workspace_id,
            "title": command.subject, "body": command.body,
        })
        if not stored:
            raise NoticeUnavailable
        receipt["notice_id"] = stored["notification_id"]
        await receipts.update_one({"_id": event_id}, {"$set": {"notice_id": receipt["notice_id"]}})
    if not await heads.find_one(current):
        await alerts.update_one({"_id": receipt["notice_id"]}, retired)
        raise StaleNotice
    claimed = await receipts.update_one(
        {"_id": event_id, "email": {"$in": ["failed", "unavailable"]}},
        {"$set": {"email": "pending"}},
    )
    if claimed.matched_count:
        if not await heads.find_one(current):
            raise StaleNotice
        outcome = await _email(command, profile, root)
        await receipts.update_one({"_id": event_id}, {"$set": {"email": outcome}})
    result = await receipts.find_one({"_id": event_id})
    return {"notice_id": receipt["notice_id"], "in_app": "delivered", "email": result["email"], "replayed": replayed}
