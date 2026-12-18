"""One owner-authored question per invitation. Peers never receive the underlying concept."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from mozaiksai.core.auth import UserPrincipal
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.hosts.studio_value_engine import ValueEngineConcept

ResolveInvite = Callable[[dict[str, str], str], Awaitable[ValueEngineConcept]]


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: StrictStr = Field(min_length=1, max_length=500)


class Invitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: StrictStr = Field(pattern=r"^[a-zA-Z0-9_-]{43}$", repr=False)

    @property
    def key(self) -> str:
        return hashlib.sha256(self.token.encode()).hexdigest()


class Reply(Invitation):
    reply: StrictStr = Field(min_length=1, max_length=2000)

    @field_validator("reply")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a reply.")
        return value.strip()


def signed_in(principal: UserPrincipal) -> None:
    if not principal.is_authenticated or not principal.user_id:
        raise HTTPException(403, "Sign in to use peer feedback.")


def unavailable() -> HTTPException:
    return HTTPException(404, "This invitation is unavailable.")


async def issue(concept: ValueEngineConcept, request: Question) -> dict[str, str]:
    if not concept.can_record:
        raise unavailable()
    invites = await BuilderArtifactStore().concept_peer_invites()
    await invites.create_index("expires_at", expireAfterSeconds=0, name="peer_invite_expiry")
    token = Invitation(token=secrets.token_urlsafe(32))
    expires_at = datetime.now(UTC) + timedelta(days=7)
    await invites.insert_one({
        "_id": token.key, "scope": concept.evidence_scope(), "artifact_version_id": concept.artifact_version_id,
        "expires_at": expires_at, "question": request.question, "observation_id": uuid4().hex,
    })
    return {"token": token.token, "expires_at": expires_at.isoformat()}


async def revoke(concept: ValueEngineConcept, request: Invitation) -> dict[str, bool]:
    invites = await BuilderArtifactStore().concept_peer_invites()
    result = await invites.delete_one({
        "_id": request.key, "scope": concept.evidence_scope(), "artifact_version_id": concept.artifact_version_id,
        "receipt": None,
    })
    if not result.deleted_count:
        raise unavailable()
    return {"success": True}


async def respond(
    principal: UserPrincipal, host_app_id: str, request: Invitation, resolve: ResolveInvite,
) -> dict[str, str | bool]:
    signed_in(principal)
    store = BuilderArtifactStore()
    invites = await store.concept_peer_invites()
    # Only an identical retry by the original respondent may finish a claimed write.
    # Never store a user ID, bearer token, or a second copy of the response here.
    receipt = None
    if isinstance(request, Reply):
        content = json.dumps([principal.user_id, request.reply]).encode()
        receipt = hmac.digest(request.token.encode(), content, "sha256").hex()
    query: dict[str, object] = {
        "_id": request.key, "scope.host_app_id": host_app_id, "scope.owner_user_id": {"$ne": principal.user_id},
        "receipt": {"$in": [None, receipt]} if receipt else None,
    }
    row = await invites.find_one({**query, "expires_at": {"$gt": datetime.now(UTC)}})
    if not row or not principal.validate_app_id(host_app_id):
        raise unavailable()
    try:
        concept = await resolve(row["scope"], row["artifact_version_id"])
    except HTTPException:
        raise unavailable() from None
    if (not concept.can_record or row["scope"] != concept.evidence_scope()
            or row["artifact_version_id"] != concept.artifact_version_id):
        raise unavailable()
    # Revocation, expiry and competing claims may race with the concept check.
    query.update(expires_at={"$gt": datetime.now(UTC)}, scope=row["scope"],
                 artifact_version_id=concept.artifact_version_id, observation_id=row["observation_id"])
    if not isinstance(request, Reply):
        if not await invites.find_one(query, {"_id": 1}):
            raise unavailable()
        return {"question": row["question"]}
    result = await invites.update_one(query, {"$set": {"receipt": receipt}})
    if not result.matched_count:
        raise unavailable()
    if not await store.record_concept_observation(
        scope=concept.evidence_scope(), observation_id=row["observation_id"], observation=request.reply,
        artifact_version_id=concept.artifact_version_id, kind="peer_reply", question=row["question"],
    ):
        raise unavailable()
    return {"success": True}
