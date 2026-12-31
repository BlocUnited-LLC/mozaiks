"""Framework-owned artifact persistence helpers.

This layer keeps factory/runtime code operating on named artifacts instead of
raw Mongo collection strings. It owns the canonical builder artifact collections
under the framework system database.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from .namespaces import SYSTEM_DATABASE, BuilderCollections
from .persistence_manager import AG2PersistenceManager

IndexSpec = tuple[Sequence[tuple[str, int]], dict[str, Any]]


def concept_build_input(concept: dict[str, Any]) -> dict[str, Any]:
    """Keep external reference text and evaluation fixtures out of generation prompts."""
    return {key: value for key, value in concept.items() if key not in {"market_evidence", "benchmark"}}


class BuilderArtifactStore:
    """Artifact-centric persistence wrapper for factory_app and related runtime flows."""

    def __init__(self, pm: AG2PersistenceManager | None = None) -> None:
        self._pm = pm or AG2PersistenceManager()

    async def _client(self):
        await self._pm.persistence._ensure_client()  # noqa: SLF001 - existing runtime pattern
        client = self._pm.persistence.client
        if client is None:
            raise RuntimeError("Mongo client not initialized")
        return client

    async def _collection(self, collection_name: str):
        client = await self._client()
        return client[SYSTEM_DATABASE][collection_name]

    async def _ensure_indexes(self, collection_name: str, specs: Iterable[IndexSpec]) -> None:
        coll = await self._collection(collection_name)
        try:
            existing = await coll.list_indexes().to_list(length=None)
            names = {item.get("name") for item in existing if isinstance(item, dict)}
        except Exception:
            names = set()
        for keys, kwargs in specs:
            name = kwargs.get("name")
            if name and name in names:
                continue
            await coll.create_index(list(keys), **kwargs)

    async def save_concept(
        self,
        *,
        app_id: str,
        concept_record: dict[str, Any],
        created_at: str | None = None,
    ) -> None:
        await self._ensure_indexes(
            BuilderCollections.CONCEPTS,
            [((("app_id", 1),), {"unique": True, "name": "concept_app"})],
        )
        coll = await self._collection(BuilderCollections.CONCEPTS)
        fields = dict(concept_record)
        # A replacement proposal always needs its own explicit benchmark approval.
        fields["benchmark"] = None
        blueprint = fields.get("Blueprint")
        if isinstance(blueprint, dict):
            # Factory data references read Blueprint directly. Store the selected
            # report beside it, replacing both atomically even on a fresh draft.
            fields["Blueprint"] = concept_build_input(blueprint)
            fields["market_evidence"] = blueprint.get("market_evidence")
        await coll.update_one(
            {"app_id": str(app_id)},
            {"$set": fields, "$setOnInsert": {"created_at": created_at or datetime.now(UTC).isoformat()}},
            upsert=True,
        )

    async def get_concept(self, *, app_id: str) -> dict[str, Any] | None:
        coll = await self._collection(BuilderCollections.CONCEPTS)
        doc = await coll.find_one({"app_id": str(app_id)})
        if not isinstance(doc, dict):
            return None
        doc.pop("_id", None)
        evidence = doc.pop("market_evidence", None)
        if evidence is not None:
            doc["Blueprint"] = {**doc["Blueprint"], "market_evidence": evidence}
        benchmark = doc.pop("benchmark", None)
        if benchmark is not None and doc.get("status") == "approved":
            doc["Blueprint"] = {**doc["Blueprint"], "benchmark": benchmark}
        return doc

    async def finish_concept_review(
        self, *, app_id: str, review_id: str, status: str, reviewed_by: str, feedback: str,
        benchmark: dict[str, Any] | None = None,
    ) -> bool:
        """Only the current pending concept proposal can receive this review."""
        if status not in {"approved", "changes_requested", "cancelled"}:
            raise ValueError("Invalid concept review status")
        if benchmark is not None and status != "approved":
            raise ValueError("A benchmark requires an approved concept")
        if not all(isinstance(value, str) and value.strip() for value in (app_id, review_id, reviewed_by)):
            raise ValueError("App, review, and reviewer identities are required")
        coll = await self._collection(BuilderCollections.CONCEPTS)
        result = await coll.update_one(
            {"app_id": app_id, "review_id": review_id, "review_owner_user_id": reviewed_by, "status": "draft"},
            {"$set": {"status": status, "benchmark": benchmark, "review_feedback": feedback, "reviewed_by": reviewed_by,
                      "reviewed_at": datetime.now(UTC).isoformat()}},
        )
        return bool(result.matched_count == 1)

    async def concept_peer_invites(self):
        """Short-lived invitations are private and never part of the owner's evidence projection."""
        return await self._collection(BuilderCollections.CONCEPT_PEER_INVITES)

    async def list_concept_observations(self, *, scope: dict[str, str]) -> list[dict[str, Any]]:
        """Keep owner evidence separate from concept snapshots and generation inputs."""
        coll = await self._collection(BuilderCollections.CONCEPT_OBSERVATIONS)
        projection = {"_id": 0, "id": 1, "observation": 1, "assessment": 1, "recorded_at": 1, "benchmark_result": 1,
                      "artifact_version_id": 1, "kind": 1, "question": 1}
        cursor = coll.find(scope, projection).sort([("recorded_at", 1), ("_id", 1)])
        rows: list[dict[str, Any]] = await cursor.to_list(length=None)
        return rows

    async def record_concept_observation(
        self, *, scope: dict[str, str], observation_id: str, observation: str, artifact_version_id: str,
        assessment: str | None = None, kind: str | None = None, question: str | None = None,
        benchmark_result: dict[str, Any] | None = None,
    ) -> bool:
        """Reserve a per-review idempotency key. A retry cannot change its content or origin."""
        from pymongo.errors import DuplicateKeyError

        coll = await self._collection(BuilderCollections.CONCEPT_OBSERVATIONS)
        await coll.create_index([("app_id", 1), ("review_id", 1)], name="concept_review_observations")
        key = {"_id": f"{scope['review_id']}:{observation_id}"}
        row: dict[str, Any] = {
            **scope, "id": observation_id, "artifact_version_id": artifact_version_id, "observation": observation,
        }
        if kind is not None or question is not None:
            if (kind != "peer_reply" or not question or not question.strip()
                    or assessment is not None or benchmark_result is not None):
                raise ValueError("Peer replies require a question and cannot assess a concept.")
            row.update(kind=kind, question=question)
        if assessment is not None:
            row["assessment"] = assessment
        if benchmark_result is not None:
            row["benchmark_result"] = benchmark_result
        try:
            await coll.update_one(key, {"$setOnInsert": {**row, "recorded_at": datetime.now(UTC).isoformat()}}, upsert=True)
        except DuplicateKeyError:
            # A concurrent identical upsert can win between match and insert.
            pass
        # A retry omitting an earlier assessment or measurement must still conflict.
        return await coll.find_one({
            **key, **row, "assessment": assessment, "kind": kind, "benchmark_result": benchmark_result,
        }, {"_id": 1}) is not None

    async def ensure_design_doc_indexes(self) -> None:
        await self._ensure_indexes(
            BuilderCollections.DESIGN_DOCUMENTS,
            [
                ((("app_id", 1), ("kind", 1)), {"unique": True, "name": "dd_app_kind"}),
            ],
        )

    async def ensure_data_contract_indexes(self) -> None:
        await self._ensure_indexes(
            BuilderCollections.DATA_CONTRACTS,
            [
                ((("app_id", 1), ("build_id", 1)), {"unique": True, "name": "dc_app_build"}),
                ((("app_id", 1), ("updated_at", -1)), {"name": "dc_app_updated"}),
            ],
        )

    async def ensure_workflow_export_indexes(self) -> None:
        await self._ensure_indexes(
            BuilderCollections.WORKFLOW_EXPORTS,
            [
                ((("app_id", 1), ("workflow_type", 1), ("created_at_utc", -1)), {"name": "wfe_app_type_created"}),
            ],
        )

    async def ensure_database_migration_indexes(self) -> None:
        await self._ensure_indexes(
            BuilderCollections.DATABASE_MIGRATIONS,
            [
                ((("app_id", 1), ("migration_id", 1)), {"unique": True, "name": "dbm_app_migration"}),
                ((("app_id", 1), ("build_id", 1), ("updated_at", -1)), {"name": "dbm_app_build_updated"}),
                ((("artifact_version_id", 1),), {"name": "dbm_artifact_version"}),
            ],
        )

    async def upsert_design_doc(
        self,
        *,
        app_id: str,
        user_id: str | None,
        kind: str,
        stage: str,
        content: str,
        source_workflow: str,
        source_chat_id: str | None,
        extra_fields: dict[str, Any] | None = None,
    ) -> None:
        await self.ensure_design_doc_indexes()
        coll = await self._collection(BuilderCollections.DESIGN_DOCUMENTS)
        now = datetime.now(UTC)
        set_fields: dict[str, Any] = {
            "app_id": app_id,
            "user_id": user_id,
            "kind": kind,
            "stage": stage,
            "content": content,
            "status": "succeeded",
            "source": {"workflow": source_workflow, "chat_id": source_chat_id},
            "updated_at": now,
        }
        if extra_fields:
            set_fields.update(extra_fields)

        await coll.update_one(
            {"app_id": app_id, "kind": kind},
            {
                "$set": set_fields,
                "$setOnInsert": {"created_at": now},
                "$push": {
                    "revisions": {
                        "$each": [
                            {
                                "stage": stage,
                                "content": content,
                                "workflow": source_workflow,
                                "chat_id": source_chat_id,
                                "created_at": now,
                            }
                        ],
                        "$slice": -5,
                    }
                },
            },
            upsert=True,
        )

    async def list_design_docs(self, *, app_id: str) -> list[dict[str, Any]]:
        coll = await self._collection(BuilderCollections.DESIGN_DOCUMENTS)
        cursor = coll.find({"app_id": str(app_id)}).limit(500)
        rows = await cursor.to_list(length=500)
        docs: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            doc = dict(row)
            doc.pop("_id", None)
            docs.append(doc)
        return docs

    async def mark_design_doc_status(
        self,
        *,
        app_id: str,
        user_id: str | None,
        stage: str,
        status: str,
        kinds: Sequence[str],
        error: str | None = None,
    ) -> None:
        await self.ensure_design_doc_indexes()
        coll = await self._collection(BuilderCollections.DESIGN_DOCUMENTS)
        now = datetime.now(UTC)
        for kind in kinds:
            update: dict[str, Any] = {
                "$set": {
                    "app_id": app_id,
                    "user_id": user_id,
                    "kind": kind,
                    "stage": stage,
                    "status": status,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            }
            if error:
                update["$set"]["error"] = error
            await coll.update_one({"app_id": app_id, "kind": kind}, update, upsert=True)

    async def save_data_contract(
        self,
        *,
        app_id: str,
        build_id: str,
        build_record_id: str | None = None,
        artifact_version_id: str | None = None,
        change_class: str | None,
        data_contract: dict[str, Any],
        user_id: str | None,
        source_workflow: str,
        source_chat_id: str | None,
    ) -> None:
        resolved_build_record_id = build_record_id if build_record_id is not None else artifact_version_id
        await self.ensure_data_contract_indexes()
        coll = await self._collection(BuilderCollections.DATA_CONTRACTS)
        now = datetime.now(UTC)
        await coll.update_one(
            {"app_id": app_id, "build_id": build_id},
            {
                "$set": {
                    "app_id": app_id,
                    "build_id": build_id,
                    "build_record_id": resolved_build_record_id,
                    "artifact_version_id": resolved_build_record_id,
                    "change_class": change_class,
                    "data_contract": data_contract,
                    "status": "succeeded",
                    "user_id": user_id,
                    "source": {"workflow": source_workflow, "chat_id": source_chat_id},
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )

    async def save_theme_capture(
        self,
        *,
        app_id: str,
        chat_id: str | None,
        app_url: str | None,
        identity: dict[str, Any],
        theme_config: dict[str, Any],
    ) -> None:
        coll = await self._collection(BuilderCollections.THEME_CAPTURES)
        now = datetime.now(UTC).isoformat()
        await coll.update_one(
            {"app_id": str(app_id)},
            {
                "$set": {
                    "app_id": str(app_id),
                    "chat_id": str(chat_id) if chat_id else None,
                    "app_url": app_url,
                    "identity": identity,
                    "theme_config": theme_config,
                    "artifact_version_id": None,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )

    async def has_theme_capture(self, *, app_id: str) -> bool:
        """Distinguish no capture from an unpinned capture or a failed projection read."""
        coll = await self._collection(BuilderCollections.THEME_CAPTURES)
        return await coll.find_one({"app_id": str(app_id)}, {"_id": 1}) is not None

    async def pin_theme_capture_asset(
        self, *, app_id: str, chat_id: str, theme_config: dict[str, Any], artifact_version_id: str,
    ) -> None:
        """Pin the summary only while this exact capture still owns the projection."""
        coll = await self._collection(BuilderCollections.THEME_CAPTURES)
        result = await coll.update_one(
            {"app_id": str(app_id), "chat_id": str(chat_id), "theme_config": theme_config},
            {"$set": {"artifact_version_id": artifact_version_id}},
        )
        if result.matched_count != 1:
            raise ValueError("The theme capture changed before its background was pinned")

    async def record_workflow_export(
        self,
        *,
        app_id: str,
        user_id: str | None,
        workflow_type: str,
        repo_url: str | None,
        job_id: str | None,
        meta: dict[str, Any] | None = None,
        extra_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        await self.ensure_workflow_export_indexes()
        now = datetime.now(UTC).isoformat()
        doc: dict[str, Any] = {
            "app_id": app_id,
            "appId": app_id,
            "user_id": user_id,
            "userId": user_id,
            "workflow_type": workflow_type,
            "workflowType": workflow_type,
            "repo_url": repo_url,
            "repoUrl": repo_url,
            "job_id": job_id,
            "jobId": job_id,
            "meta": meta or {},
            "created_at_utc": now,
            "createdAt": now,
            "updated_at_utc": now,
            "updatedAt": now,
        }
        if extra_fields:
            doc.update(extra_fields)
        coll = await self._collection(BuilderCollections.WORKFLOW_EXPORTS)
        await coll.insert_one(doc)
        return doc

    async def get_latest_workflow_export(self, *, app_id: str, workflow_type: str) -> dict[str, Any] | None:
        await self.ensure_workflow_export_indexes()
        coll = await self._collection(BuilderCollections.WORKFLOW_EXPORTS)
        cursor = coll.find({"app_id": app_id, "workflow_type": workflow_type}).sort("_id", -1).limit(1)
        docs = await cursor.to_list(length=1)
        return docs[0] if docs else None

    async def save_database_migration(
        self,
        *,
        app_id: str,
        build_id: str,
        build_record_id: str | None = None,
        artifact_version_id: str | None = None,
        change_class: str | None,
        migration: dict[str, Any],
        status: str,
        source_workflow: str,
        source_chat_id: str | None,
        generated_app_dir: str | None = None,
        bundle_relative_path: str | None = None,
    ) -> dict[str, Any]:
        resolved_build_record_id = build_record_id if build_record_id is not None else artifact_version_id
        await self.ensure_database_migration_indexes()
        coll = await self._collection(BuilderCollections.DATABASE_MIGRATIONS)
        now = datetime.now(UTC)
        migration_id = str(migration.get("migration_id") or "").strip()
        if not migration_id:
            raise ValueError("migration.migration_id is required")
        relative_path = bundle_relative_path or f"data/migrations/{migration_id}.json"
        doc: dict[str, Any] = {
            "app_id": app_id,
            "build_id": build_id,
            "migration_id": migration_id,
            "build_record_id": resolved_build_record_id,
            "artifact_version_id": resolved_build_record_id,
            "change_class": change_class,
            "status": status,
            "bundle_relative_path": relative_path,
            "generated_app_dir": generated_app_dir,
            "source": {"workflow": source_workflow, "chat_id": source_chat_id},
            "migration": migration,
            "updated_at": now,
        }
        await coll.update_one(
            {"app_id": app_id, "migration_id": migration_id},
            {"$set": doc, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        return doc


__all__ = ["BuilderArtifactStore", "concept_build_input"]

