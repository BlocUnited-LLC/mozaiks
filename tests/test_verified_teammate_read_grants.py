from __future__ import annotations

import os
from dataclasses import replace
from uuid import uuid4

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

from mozaiksai.core.profile.identity import account_profile_collection, account_profile_id
from mozaiksai.core.runtime.persistence.adapter import PersistencePrincipal, PersistenceScopeError
from mozaiksai.core.runtime.persistence.intent_loader import (
    DataContractLoadError,
    validate_collection_ownership,
)
from mozaiksai.core.runtime.persistence.mongo import MongoPersistenceContext
from tests.test_runtime_persistence_ownership import contract


def grant_contract(**changes):
    return contract(**{
        "scope": "app", "read_grant": "verified_teammate",
        "fields": [{"name": name, "type": "string"} for name in ("task_id", "created_by", "title")],
        **changes,
    })


@pytest.mark.parametrize("changes", [
    {"read_grant": True}, {"read_grant": "any_user"}, {"scope": "platform"},
    {"tenancy": "per_workspace"}, {"owner_field": None},
])
def test_only_explicit_app_owned_private_collections_admit_a_teammate_grant(changes):
    row = grant_contract(**changes)["surfaces"][0]["collections"][0]
    with pytest.raises(DataContractLoadError, match="read_grant"):
        validate_collection_ownership(row, "tasks")


@pytest.mark.skipif(os.getenv("MOZAIKS_RUN_REAL_MONGO_TESTS") != "1", reason="requires local Mongo")
@pytest.mark.asyncio
async def test_original_record_read_grant_and_owner_only_mutations():
    app_id = f"test_grant_{uuid4().hex}"
    client = AsyncIOMotorClient(os.environ["MONGO_URI"], serverSelectionTimeoutMS=3000)
    owner = PersistencePrincipal("owner", tenant_id="team", workspace_id="workspace")
    teammate = replace(owner, user_id="teammate")
    outsider = replace(owner, user_id="other")
    profiles = account_profile_collection(client)

    def storage(actor, **changes):
        ctx = MongoPersistenceContext(
            app_id=app_id, client=client, database_name=app_id,
            principal=actor, data_contract=grant_contract(**changes),
        )
        return ctx.collection("tasks", "Task")

    try:
        mine, chosen, other = (storage(actor) for actor in (owner, teammate, outsider))
        await mine.insert_one({"task_id": "shared", "title": "original"})
        await mine.insert_one({"task_id": "private", "title": "second"})
        assert await chosen.count({}) == 0
        with pytest.raises(PersistenceScopeError):
            await mine.set_read_grantee("shared", teammate.user_id)
        for person in (teammate, outsider):
            await profiles.insert_one({
                "_id": account_profile_id(app_id, person.user_id), "app_id": app_id, "user_id": person.user_id,
                "verified_workspace": {"tenant_id": person.tenant_id, "workspace_id": person.workspace_id},
            })
        await profiles.insert_one({
            "_id": account_profile_id(app_id, "outside"), "app_id": app_id, "user_id": "outside",
            "verified_workspace": {"tenant_id": owner.tenant_id, "workspace_id": "different"},
        })
        with pytest.raises(PersistenceScopeError):
            await mine.set_read_grantee("shared", "outside")
        with pytest.raises(PersistenceScopeError):
            await storage(owner, read_grant=None).set_read_grantee("shared", teammate.user_id)
        assert await mine.set_read_grantee("shared", teammate.user_id)
        assert (await chosen.find_one({"task_id": "shared"}))["title"] == "original"
        assert [row["task_id"] for row in await chosen.find_many({})] == ["shared"]
        assert await chosen.count({}) == 1 and await chosen.count({"created_by": teammate.user_id}) == 0
        assert await chosen.aggregate([{"$project": {"_id": 0, "title": 1}}]) == [{"title": "original"}]
        assert await other.find_one({"task_id": "shared"}) is None
        assert await chosen.find_one({"task_id": "private"}) is None
        assert await storage(teammate, read_grant=None).count({}) == 0
        for actor in (
            replace(teammate, workspace_id="outside"), replace(teammate, tenant_id="outside"),
            replace(teammate, workspace_id=None), replace(teammate, source="development"),
        ):
            assert await storage(actor).count({}) == 0
        assert not await chosen.set_read_grantee("shared", outsider.user_id)
        assert not await chosen.set_read_grantee("shared", None)
        assert (await chosen.update_one({"task_id": "shared"}, {"$set": {"title": "changed"}})).matched_count == 0
        assert (await chosen.delete_one({"task_id": "shared"})).deleted_count == 0
        assert (await mine.update_one({"task_id": "shared"}, {"$set": {"title": "owner edit"}})).matched_count == 1
        assert (await chosen.find_one({"task_id": "shared"}))["title"] == "owner edit"
        assert await mine.set_read_grantee("shared", outsider.user_id)
        assert await chosen.count({}) == 0 and await other.count({}) == 1
        assert await mine.set_read_grantee("shared", None)
        assert await other.count({}) == 0 and await mine.count({}) == 2
        assert await mine.set_read_grantee("private", teammate.user_id)
        await mine.insert_one({"task_id": "private", "title": "ambiguous legacy key"})
        assert not await mine.set_read_grantee("private", outsider.user_id)
        assert await chosen.count({}) == 1
        assert await mine.set_read_grantee("private", None)
        assert await chosen.count({}) == 0
    finally:
        await profiles.delete_many({"app_id": app_id})
        await client.drop_database(app_id)
        client.close()
