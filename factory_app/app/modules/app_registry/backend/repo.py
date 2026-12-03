from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from types import EllipsisType
from typing import Any, cast
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE
from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
from mozaiksai.core.multitenant import build_app_scope_filter

from .policy import owner_filter
from .schemas import GenesisAcceptanceReceipt, GenesisImportClaim

IndexSpec = tuple[Sequence[tuple[str, int]], dict[str, Any]]
APP_REGISTRY_COLLECTION = "AppRegistryRecords"
BUILD_CONTINUE_STATES = frozenset({"draft", "building", "review", "configuring", "needs_revision"})
BUILD_RUN_HISTORY_LIMIT = 25
BUILD_RUN_COMPLETE_STATES = frozenset({"review", "active", "archived"})


class AppRegistryRepo:
    def __init__(self, pm: AG2PersistenceManager | None = None) -> None:
        self._pm = pm or AG2PersistenceManager()

    async def _client(self):
        await self._pm.persistence._ensure_client()  # noqa: SLF001
        client = self._pm.persistence.client
        if client is None:
            raise RuntimeError("Mongo client not initialized")
        return client

    async def _collection(self):
        client = await self._client()
        return client[SYSTEM_DATABASE][APP_REGISTRY_COLLECTION]

    async def get_owned_chat_binding(
        self, *, app_id: str, owner_user_id: str, chat_id: str
    ) -> dict[str, Any] | None:
        coll = await self._pm._coll()
        doc = await coll.find_one(
            {"_id": chat_id, **build_app_scope_filter(app_id), "user_id": owner_user_id},
            {"run_build_binding": 1},
        )
        return (doc.get("run_build_binding") or {}) if isinstance(doc, dict) else None

    async def get_owned_settings_session(
        self, *, app_id: str, owner_user_id: str, chat_id: str,
    ) -> dict[str, Any] | None:
        coll = await self._pm._coll()
        doc = await coll.find_one(
            {"_id": chat_id, **build_app_scope_filter(app_id), "user_id": owner_user_id},
            {"run_build_binding": 1, "trigger_meta.settings_selection": 1, "status": 1, "workflow_name": 1, "change_request_id": 1},
        )
        if not isinstance(doc, dict):
            return None
        if (doc.get("trigger_meta") or {}).get("settings_selection"):
            return doc
        from mozaiksai.core.session.build_binding import RunBuildBinding

        try:
            binding = RunBuildBinding.model_validate(doc.get("run_build_binding"))
        except ValueError:
            return None
        if binding.phase != "refinement":
            return None
        source = await coll.find_one({
            **build_app_scope_filter(app_id), "user_id": owner_user_id,
            **{f"run_build_binding.{key}": value for key, value in binding.model_dump(exclude={"refinement_model"}).items()},
            "trigger_meta.settings_selection": {"$exists": True},
        }, {"run_build_binding": 1, "trigger_meta.settings_selection": 1, "change_request_id": 1})
        if not isinstance(source, dict):
            return None
        # Selection can originate in an earlier stage; execution state belongs to the actual active chat.
        return {**source, "_id": doc["_id"], "run_build_binding": doc.get("run_build_binding"),
                "status": doc.get("status"), "workflow_name": doc.get("workflow_name"),
                "change_request_id": doc.get("change_request_id") or source.get("change_request_id")}

    async def get_owned_document_session(
        self, *, app_id: str, owner_user_id: str, chat_id: str,
    ) -> dict[str, Any] | None:
        """Project a chat's state and document origin within its exact owned run."""
        from mozaiksai.core.session.build_binding import RunBuildBinding

        coll = await self._pm._coll()
        scope = {**build_app_scope_filter(app_id), "user_id": owner_user_id}
        doc = await coll.find_one({"_id": chat_id, **scope}, {
            "run_build_binding": 1, "workflow_name": 1, "status": 1,
            "trigger_meta.document_origin": 1,
        })
        if not isinstance(doc, dict):
            return None
        if (doc.get("trigger_meta") or {}).get("document_origin"):
            return doc
        try:
            binding = RunBuildBinding.model_validate(doc.get("run_build_binding"))
        except ValueError:
            return doc
        if binding.phase != "refinement":
            return doc
        source = await coll.find_one({
            **scope,
            **{f"run_build_binding.{key}": value for key, value in binding.model_dump().items()},
            "trigger_meta.document_origin": {"$exists": True},
        }, {"trigger_meta.document_origin": 1})
        if isinstance(source, dict):
            doc["trigger_meta"] = source.get("trigger_meta") or {}
        return doc

    async def attach_owned_document_origin(
        self, *, app_id: str, owner_user_id: str, chat_id: str, workflow_id: str,
        binding: dict[str, Any], origin: dict[str, Any],
    ) -> bool:
        """Remember an explicitly resumed document only while that chat is unfinished."""
        coll = await self._pm._coll()
        query = {
            "_id": chat_id, **build_app_scope_filter(app_id), "user_id": owner_user_id,
            "status": 0, "workflow_name": workflow_id,
            **{f"run_build_binding.{key}": value for key, value in binding.items()},
        }
        if "refinement_model" not in binding:
            query["run_build_binding.refinement_model"] = {"$exists": False}
        result = await coll.update_one(query, {"$set": {"trigger_meta.document_origin": origin}})
        if result.matched_count == 1:
            return True
        return False

    async def ensure_indexes(self) -> None:
        coll = await self._collection()
        try:
            existing = await coll.list_indexes().to_list(length=None)
            names = {item.get("name") for item in existing if isinstance(item, dict)}
        except Exception:
            names = set()

        specs: Iterable[IndexSpec] = [
            ((("app_id", 1),), {"unique": True, "name": "app_registry_app_id_unique"}),
            ((("owner_user_id", 1), ("updated_at", -1)), {"name": "app_registry_owner_updated"}),
            ((("lifecycle_state", 1), ("updated_at", -1)), {"name": "app_registry_state_updated"}),
        ]
        for keys, kwargs in specs:
            name = kwargs.get("name")
            if name and name in names:
                continue
            await coll.create_index(list(keys), **kwargs)

    async def has_registered_target_app_id(self, *, app_ids: tuple[str, ...]) -> bool:
        """Check target IDs globally without exposing a different owner's row."""
        coll = await self._collection()
        return await coll.find_one({"app_id": {"$in": list(app_ids)}}, {"_id": 1}) is not None

    async def register_existing_app_record(
        self, *, owner_user_id: str, app_id: str, chat_app_id: str, name: str | None,
    ) -> dict[str, Any]:
        """Claim a fixed, loaded host target once without changing build state."""
        owner = owner_filter(owner_user_id)["owner_user_id"]
        if not app_id or app_id != chat_app_id:
            raise ValueError("Existing target must match its execution host")
        await self.ensure_indexes()
        coll = await self._collection()
        now = datetime.now(UTC)
        try:
            doc = await coll.find_one_and_update(
                {"app_id": app_id},
                {"$setOnInsert": {
                    "_id": f"appreg_{uuid4().hex}",
                    "app_id": app_id,
                    "chat_app_id": chat_app_id,
                    "owner_user_id": owner,
                    "name": name,
                    "name_source": "imported_app",
                    "name_status": "named" if name else "provisional",
                    "description": None,
                    "lifecycle_state": "draft",
                    "bundle_path": None,
                    "created_at": now,
                    "updated_at": now,
                }},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            # A concurrent claim may have won the unique app_id index.
            doc = await coll.find_one({"app_id": app_id})
        if not isinstance(doc, dict):
            raise RuntimeError("Existing app target could not be registered")
        if doc.get("owner_user_id") != owner or doc.get("chat_app_id") != chat_app_id:
            raise ValueError("Existing app target is already bound to a different owner or host")
        normalized = self._normalize_doc(doc)
        if normalized is None:
            raise RuntimeError("Existing app target could not be loaded")
        return normalized

    async def reserve_genesis_import(
        self, *, build_registry_id: str, owner_user_id: str, app_id: str,
        chat_app_id: str, claim: GenesisImportClaim,
    ) -> dict[str, Any] | None:
        """Atomically fence a first source import against normal Genesis start."""
        await self.ensure_indexes()
        coll = await self._collection()
        claim_doc = claim.model_dump(mode="json")
        now = datetime.now(UTC)
        doc = await coll.find_one_and_update(
            {
                "_id": build_registry_id,
                **owner_filter(owner_user_id),
                "app_id": app_id,
                "chat_app_id": chat_app_id,
                "lifecycle_state": "draft",
                "active_chat_id": None,
                "current_build_run": None,
                "artifact_version_id": None,
                "bundle_path": None,
                "genesis_import": {"$exists": False},
            },
            {"$set": {"genesis_import": claim_doc, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            doc = await coll.find_one({"_id": build_registry_id, **owner_filter(owner_user_id)})
            if not isinstance(doc, dict) or any((
                doc.get("app_id") != app_id,
                doc.get("chat_app_id") != chat_app_id,
                doc.get("lifecycle_state") != "draft",
                doc.get("active_chat_id") is not None,
                doc.get("current_build_run") is not None,
                doc.get("artifact_version_id") is not None,
                doc.get("bundle_path") is not None,
                doc.get("genesis_import") != claim_doc,
            )):
                return None
        return self._normalize_doc(doc)

    async def accept_genesis_import(
        self, *, build_registry_id: str, owner_user_id: str, app_id: str,
        chat_app_id: str, claim: GenesisImportClaim,
        receipt: GenesisAcceptanceReceipt,
    ) -> dict[str, Any] | None:
        """Commit one exact owner review without advancing the live build pointer."""
        if receipt.accepted_by != owner_user_id:
            return None
        await self.ensure_indexes()
        coll = await self._collection()
        claim_doc = claim.model_dump(mode="json")
        accepted = {**claim_doc, "status": "accepted", "acceptance": receipt.model_dump(mode="python")}
        now = datetime.now(UTC)
        doc = await coll.find_one_and_update(
            {
                "_id": build_registry_id, **owner_filter(owner_user_id),
                "app_id": app_id, "chat_app_id": chat_app_id,
                "lifecycle_state": "draft", "active_chat_id": None,
                "current_build_run": None, "artifact_version_id": None,
                "bundle_path": None, "genesis_import": claim_doc,
            },
            {"$set": {"genesis_import": accepted, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            doc = await coll.find_one({"_id": build_registry_id, **owner_filter(owner_user_id)})
            if not isinstance(doc, dict):
                return None
            existing = doc.get("genesis_import")
            try:
                existing_receipt = GenesisAcceptanceReceipt.model_validate(
                    existing.get("acceptance") if isinstance(existing, dict) else None
                )
            except ValueError:
                return None
            existing_accepted_at = existing_receipt.accepted_at
            requested_accepted_at = receipt.accepted_at
            if existing_accepted_at.tzinfo is None:
                existing_accepted_at = existing_accepted_at.replace(tzinfo=UTC)
            if requested_accepted_at.tzinfo is None:
                requested_accepted_at = requested_accepted_at.replace(tzinfo=UTC)
            same_receipt = (
                existing_receipt.model_dump(exclude={"accepted_at"})
                == receipt.model_dump(exclude={"accepted_at"})
                and abs((existing_accepted_at - requested_accepted_at).total_seconds()) < 0.001
            )
            if not isinstance(existing, dict) or any((
                doc.get("app_id") != app_id, doc.get("chat_app_id") != chat_app_id,
                existing.get("status") != "accepted",
                {key: existing.get(key) for key in claim_doc if key != "status"}
                != {key: value for key, value in claim_doc.items() if key != "status"},
                not same_receipt,
            )):
                return None
        return self._normalize_doc(doc)

    async def upsert_app_record(
        self,
        *,
        owner_user_id: str,
        name: str | None,
        description: str | None,
        lifecycle_state: str,
        app_id: str,
        chat_app_id: str | None = None,
        active_chat_id: str | None = None,
        active_workflow_id: str | None = None,
        name_source: str = "provisional",
        name_status: str = "provisional",
        build_context_profile: dict[str, Any] | None = None,
        current_build_run: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        query = {"app_id": app_id, **owner_filter(owner_user_id)}
        await self.ensure_indexes()
        coll = await self._collection()
        now = datetime.now(UTC)
        # Claim immutable ownership before merging lifecycle metadata. A failed
        # merge leaves an owned draft that the same owner can safely reopen.
        try:
            existing = await coll.find_one_and_update(
                query,
                {"$setOnInsert": {
                    "_id": f"appreg_{uuid4().hex}", "created_at": now,
                    "updated_at": now, "lifecycle_state": "draft",
                    "bundle_path": None, "description": None,
                }},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError as exc:
            existing = await coll.find_one(query)
            if existing is None:
                raise ValueError("App id is not available") from exc
        if existing is None:
            raise RuntimeError("App record ownership could not be established")
        if isinstance(existing.get("genesis_import"), dict) and existing["genesis_import"].get("status") == "reserved":
            raise ValueError("Registered app has a reserved Genesis import")
        build_registry_id = str(existing["_id"])
        existing_name_status = str((existing or {}).get("name_status") or "").strip()
        incoming_named = name_status == "named" and bool(name)
        set_fields: dict[str, Any] = {
            "lifecycle_state": lifecycle_state,
            "updated_at": now,
            "last_status_changed_at": now,
        }
        if incoming_named:
            set_fields["name"] = name
            set_fields["name_status"] = "named"
            set_fields["name_source"] = name_source
            set_fields["named_at"] = (existing or {}).get("named_at") or now
            if description is not None:
                set_fields["description"] = description
        elif existing_name_status != "named":
            set_fields["name"] = name
            set_fields["name_status"] = "provisional"
            set_fields["name_source"] = "provisional"
            if description is not None:
                set_fields["description"] = description
        if active_chat_id:
            set_fields["active_chat_id"] = active_chat_id
        if active_workflow_id:
            set_fields["active_workflow_id"] = active_workflow_id
        if chat_app_id:
            set_fields["chat_app_id"] = chat_app_id
        if build_context_profile:
            set_fields["build_context_profile"] = self._merge_build_context_profile(
                existing=(existing or {}).get("build_context_profile"),
                incoming=build_context_profile,
                now=now,
            )
        should_track_build_run = bool(current_build_run or existing.get("current_build_run"))
        if should_track_build_run:
            build_run = self._merge_build_run(
                existing_run=(existing or {}).get("current_build_run"),
                incoming=current_build_run,
                lifecycle_state=lifecycle_state,
                active_chat_id=active_chat_id,
                active_workflow_id=active_workflow_id,
                now=now,
            )
            set_fields["current_build_run"] = build_run
            set_fields["build_runs"] = self._upsert_build_run(
                (existing or {}).get("build_runs"),
                build_run,
            )
        doc = await coll.find_one_and_update(
            {
                "_id": build_registry_id,
                **owner_filter(owner_user_id),
                "genesis_import.status": {"$ne": "reserved"},
            },
            {"$set": set_fields},
            return_document=ReturnDocument.AFTER,
        )
        normalized = self._normalize_doc(doc)
        if normalized is None:
            raise RuntimeError("App record could not be loaded after upsert")
        return normalized

    async def update_concept_identity(
        self, *, owner_user_id: str, execution_app_id: str, build_registry_id: str,
        app_id: str, expected_build_id: str, name: str, description: str | None,
    ) -> dict[str, Any] | None:
        query = {
            "_id": build_registry_id, **owner_filter(owner_user_id), "app_id": app_id,
            "chat_app_id": execution_app_id, "current_build_run.build_id": expected_build_id,
        }
        coll = await self._collection()
        existing = await coll.find_one(query)
        if not existing:
            return None
        now = datetime.now(UTC)
        updates: dict[str, Any] = {}
        # Approval may name a generated draft, but cannot rename imported or
        # manually named apps or replace an existing explicit description.
        if existing.get("name_source") in {"provisional", "value_engine_concept"}:
            query["name_source"] = existing["name_source"]
            updates.update({
                "name": name, "name_status": "named", "name_source": "value_engine_concept",
                "named_at": existing.get("named_at") or now,
            })
        if description and not str(existing.get("description") or "").strip():
            query["description"] = existing.get("description")
            updates["description"] = description
        if not updates:
            return self._normalize_doc(existing)
        query["updated_at"] = existing.get("updated_at")
        updates["updated_at"] = now
        doc = await coll.find_one_and_update(
            query, {"$set": updates}, return_document=ReturnDocument.AFTER,
        )
        return self._normalize_doc(doc)

    async def update_lifecycle_state(
        self,
        *,
        build_registry_id: str,
        owner_user_id: str,
        lifecycle_state: str,
        bundle_path: str | None = None,
        artifact_version_id: str | None = None,
        workflow_sequence: str | None = None,
        active_chat_id: str | None = None,
        active_workflow_id: str | None = None,
        current_build_run: dict[str, Any] | None = None,
        expected_build_id: str | None = None,
        expected_artifact_version_id: str | None = None,
        expected_lifecycle_state: str | None = None,
        expected_active_chat_id: str | None | EllipsisType = ...,
        expected_state: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        query: dict[str, Any] = {
            "_id": build_registry_id,
            **owner_filter(owner_user_id),
            "genesis_import.status": {"$ne": "reserved"},
        }
        if expected_state is not None:
            # A recovery verifies a prior normalized read, including an explicitly absent artifact.
            # Existing callers retain their optional expected_* semantics.
            if (expected_state.get("build_registry_id") != build_registry_id
                    or expected_state.get("owner_user_id") != owner_user_id):
                return None
            observed_run = expected_state.get("current_build_run")
            observed_at = expected_state.get("updated_at")
            if isinstance(observed_at, str):
                try:
                    observed_at = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
                except ValueError:
                    return None
            if not isinstance(observed_run, dict) or not isinstance(observed_at, datetime):
                return None
            if ((expected_build_id is not None and expected_build_id != observed_run.get("build_id"))
                    or (expected_artifact_version_id is not None and expected_artifact_version_id != observed_run.get("artifact_version_id"))
                    or (expected_lifecycle_state is not None and expected_lifecycle_state != expected_state.get("lifecycle_state"))
                    or (expected_active_chat_id is not ... and expected_active_chat_id != expected_state.get("active_chat_id"))):
                return None
            for key in ("app_id", "chat_app_id", "lifecycle_state", "active_chat_id", "active_workflow_id"):
                query[key] = expected_state.get(key)
            for key in ("build_id", "phase", "status", "active_chat_id", "active_workflow_id", "artifact_version_id"):
                query["current_build_run." + key] = observed_run.get(key)
            query["updated_at"] = observed_at
        if expected_build_id is not None:
            query["current_build_run.build_id"] = expected_build_id
        if expected_artifact_version_id is not None:
            query["current_build_run.artifact_version_id"] = expected_artifact_version_id
        if expected_lifecycle_state is not None:
            query["lifecycle_state"] = expected_lifecycle_state
        # Explicit None matches a missing/null chat; omission leaves it unconstrained.
        if expected_active_chat_id is not ...:
            query["active_chat_id"] = expected_active_chat_id
        await self.ensure_indexes()
        coll = await self._collection()
        existing = await coll.find_one(query)
        if not existing:
            return None
        query["updated_at"] = existing.get("updated_at")
        now = datetime.now(UTC)
        update_fields: dict[str, Any] = {
            "lifecycle_state": lifecycle_state,
            "updated_at": now,
            "last_status_changed_at": now,
        }
        if bundle_path is not None:
            update_fields["bundle_path"] = bundle_path
        if active_chat_id:
            update_fields["active_chat_id"] = active_chat_id
        if active_workflow_id:
            update_fields["active_workflow_id"] = active_workflow_id
        should_track_build_run = bool(current_build_run or existing.get("current_build_run"))
        if should_track_build_run:
            build_run = self._merge_build_run(
                existing_run=existing.get("current_build_run"),
                incoming=current_build_run,
                lifecycle_state=lifecycle_state,
                workflow_sequence=workflow_sequence,
                active_chat_id=active_chat_id,
                active_workflow_id=active_workflow_id,
                artifact_version_id=artifact_version_id,
                bundle_path=bundle_path,
                now=now,
            )
            update_fields["current_build_run"] = build_run
            update_fields["build_runs"] = self._upsert_build_run(existing.get("build_runs"), build_run)
            if build_run["build_id"] != (existing.get("current_build_run") or {}).get("build_id"):
                update_fields["active_chat_id"] = build_run.get("active_chat_id")
                update_fields["active_workflow_id"] = build_run.get("active_workflow_id")
        doc = await coll.find_one_and_update(query, {"$set": update_fields}, return_document=ReturnDocument.AFTER)
        return self._normalize_doc(doc)

    async def list_apps_for_user(self, *, owner_user_id: str) -> list[dict[str, Any]]:
        query = owner_filter(owner_user_id)
        await self.ensure_indexes()
        coll = await self._collection()
        docs = await coll.find(query).sort("updated_at", -1).to_list(length=500)
        return [normalized for doc in docs if (normalized := self._normalize_doc(doc))]

    async def get_by_app_id(self, *, app_id: str, owner_user_id: str) -> dict[str, Any] | None:
        query = {"app_id": app_id, **owner_filter(owner_user_id)}
        await self.ensure_indexes()
        coll = await self._collection()
        doc = await coll.find_one(query)
        return self._normalize_doc(doc)

    async def get_by_build_registry_id(self, *, build_registry_id: str, owner_user_id: str) -> dict[str, Any] | None:
        query = {"_id": build_registry_id, **owner_filter(owner_user_id)}
        await self.ensure_indexes()
        coll = await self._collection()
        doc = await coll.find_one(query)
        return self._normalize_doc(doc)

    async def delete_app(self, *, build_registry_id: str, owner_user_id: str) -> bool:
        query = {"_id": build_registry_id, **owner_filter(owner_user_id)}
        coll = await self._collection()
        result = await coll.delete_one(query)
        return int(getattr(result, "deleted_count", 0) or 0) > 0

    @staticmethod
    def _normalize_doc(doc: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(doc, dict):
            return None
        normalized = cast(dict[str, Any], AppRegistryRepo._serialize_value(dict(doc)))
        normalized["build_registry_id"] = str(normalized.pop("_id"))
        return normalized

    @staticmethod
    def _merge_build_context_profile(
        *,
        existing: Any,
        incoming: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        profile = dict(existing) if isinstance(existing, dict) else {}
        profile.update(incoming)
        profile.setdefault("source", "factory_app")
        profile.setdefault("workflow_sequence", "build")
        profile.setdefault("captured_at", now)
        profile["updated_at"] = now
        return profile

    @staticmethod
    def _merge_build_run(
        *,
        existing_run: Any,
        incoming: dict[str, Any] | None,
        lifecycle_state: str,
        now: datetime,
        workflow_sequence: str | None = None,
        active_chat_id: str | None = None,
        active_workflow_id: str | None = None,
        artifact_version_id: str | None = None,
        bundle_path: str | None = None,
    ) -> dict[str, Any]:
        existing = dict(existing_run) if isinstance(existing_run, dict) else {}
        source = dict(incoming) if isinstance(incoming, dict) else {}
        build_id = source.get("build_id") or existing.get("build_id")
        if not build_id:
            raise ValueError("A build run requires its server-assigned build_id")
        if existing.get("build_id") != build_id:
            existing = {}

        def choose(*values: Any) -> str | None:
            for value in values:
                text = str(value or "").strip()
                if text:
                    return text
            return None

        run: dict[str, Any] = {
            "build_id": build_id,
            "phase": choose(source.get("phase"), existing.get("phase")),
            "workflow_sequence": choose(
                source.get("workflow_sequence"),
                workflow_sequence,
                existing.get("workflow_sequence"),
                "build",
            ),
            "status": lifecycle_state,
            "active_chat_id": choose(source.get("active_chat_id"), active_chat_id, existing.get("active_chat_id")),
            "active_workflow_id": choose(
                source.get("active_workflow_id"),
                active_workflow_id,
                existing.get("active_workflow_id"),
            ),
            "artifact_version_id": choose(
                source.get("artifact_version_id"),
                artifact_version_id,
                existing.get("artifact_version_id"),
            ),
            "bundle_path": choose(source.get("bundle_path"), bundle_path, existing.get("bundle_path")),
            "started_at": existing.get("started_at") or source.get("started_at") or now,
            "updated_at": now,
        }
        if lifecycle_state in BUILD_RUN_COMPLETE_STATES:
            run["completed_at"] = existing.get("completed_at") or source.get("completed_at") or now
        elif existing.get("completed_at"):
            run["completed_at"] = existing["completed_at"]
        return {key: value for key, value in run.items() if value is not None}

    @staticmethod
    def _upsert_build_run(existing_runs: Any, current_run: dict[str, Any]) -> list[dict[str, Any]]:
        build_id = str(current_run.get("build_id") or "").strip()
        runs = [dict(item) for item in existing_runs if isinstance(item, dict)] if isinstance(existing_runs, list) else []
        replaced = False
        for index, run in enumerate(runs):
            if build_id and str(run.get("build_id") or "").strip() == build_id:
                runs[index] = current_run
                replaced = True
                break
        if not replaced:
            runs.append(current_run)
        return runs[-BUILD_RUN_HISTORY_LIMIT:]

    @staticmethod
    def _serialize_value(value: Any) -> Any:
        if hasattr(value, "isoformat"):
            return value.isoformat()
        if isinstance(value, dict):
            return {key: AppRegistryRepo._serialize_value(item) for key, item in value.items()}
        if isinstance(value, list):
            return [AppRegistryRepo._serialize_value(item) for item in value]
        return value
