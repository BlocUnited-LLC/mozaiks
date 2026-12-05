"""An owner may grant one authenticated teammate access to one original record."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from bson import ObjectId

from .adapter import PersistencePrincipal, PersistenceScopeError
from .workflow_result import _MARKER

if TYPE_CHECKING:
    from .mongo import MongoPersistenceCollection

# Reuse the per-user metadata envelope already protected from module writes,
# projections, and aggregate stages, including on records created before opt-in.
GRANTEE_PATH = f"{_MARKER}.read_grantee"


def verified_reader(principal: PersistencePrincipal | None) -> dict[str, str] | None:
    if principal is None or principal.source != "authenticated":
        return None
    identity = (principal.tenant_id, principal.workspace_id, principal.user_id)
    if not all(type(part) is str and part.strip() for part in identity):
        return None
    assert principal.tenant_id is not None and principal.workspace_id is not None
    return {"tenant_id": principal.tenant_id, "workspace_id": principal.workspace_id, "user_id": principal.user_id}


async def set_read_grantee(target: MongoPersistenceCollection, record_id: str, reader_user_id: str | None) -> bool:
    policy = target._ownership
    principal = target._actor()
    if not policy or not policy.read_grant_record_key or not principal or principal.source != "authenticated":
        raise PersistenceScopeError("A read grant requires an authenticated owner and an opted-in collection")
    if type(record_id) is not str or not record_id.strip():
        raise ValueError("A record ID is required")
    if not target._collection.write_concern.acknowledged:
        raise PersistenceScopeError("Read grants require acknowledged storage")
    key = policy.read_grant_record_key
    selector: dict[str, Any] = {key: record_id}
    if key == "_id" and ObjectId.is_valid(record_id):
        selector[key] = {"$in": [record_id, ObjectId(record_id)]}
    if reader_user_id is None:
        # A legacy duplicate must never strand an earlier grant. Clearing the
        # owner's matching grants only narrows access, even for an ambiguous key.
        cleared = await target._collection.update_many(
            target._scoped_query(selector), {"$unset": {GRANTEE_PATH: ""}}, **target._options,
        )
        return bool(cleared.matched_count)
    # Legacy app-defined IDs can collide. Only an unambiguous owned row can be granted.
    cursor = target._collection.find(target._scoped_query(selector), {"_id": 1}, **target._options)
    rows = await cursor.limit(2).to_list(length=2)
    if len(rows) != 1:
        return False

    from mozaiksai.core.profile.identity import is_verified_workspace_member

    grantee = verified_reader(principal)
    if not grantee or type(reader_user_id) is not str or not reader_user_id.strip() or reader_user_id == principal.user_id:
        raise PersistenceScopeError("Choose a verified teammate in your current workspace")
    if not await is_verified_workspace_member(
        target._collection.database.client, app_id=target._app_id, user_id=reader_user_id,
        tenant_id=grantee["tenant_id"], workspace_id=grantee["workspace_id"],
    ):
        raise PersistenceScopeError("Choose a verified teammate in your current workspace")
    update = {"$set": {GRANTEE_PATH: {**grantee, "user_id": reader_user_id}}}

    if target._actor() != principal:
        raise PersistenceScopeError("Record sharing requires the original authenticated owner")
    query = target._scoped_query({**selector, "_id": rows[0]["_id"]})
    result = await target._collection.update_one(query, update, **target._options)
    return bool(result.matched_count == 1)
