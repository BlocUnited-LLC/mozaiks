"""Finish one protected, free Studio restart. Requires a transaction-capable system database."""

import hashlib
import json
from datetime import UTC, datetime

from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from mozaiksai.core.artifacts.models import BuildRecord, ChangeRequestDoc
from mozaiksai.core.dashboard.actions import OverviewUnavailable
from mozaiksai.core.data.models import WorkflowStatus
from mozaiksai.core.session.overview import OverviewCompletion, receipt_key
from mozaiksai.core.session.persistence import SessionStateStore


def _digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _change(proof):
    return {"_id": proof.decision_id, "app_id": proof.scope.binding.target_app_id,
            "created_by_user_id": proof.scope.owner_user_id}


def _receipt(proof, raw, route):
    return {
        "attempt_id": proof.attempt_id,
        "proof": _digest([proof.identity, proof.binding.model_dump(mode="json")]),
        "result": _digest(ChangeRequestDoc.model_validate({**raw, "router_decision": route}).model_dump(mode="json")),
    }


async def rebuild_evidence(scope, load):
    """Recompute the exact export graph from the original build, including an explicit absence."""
    from factory_app.workflows._shared.rebuild_provenance import verify_rebuild_inputs

    try:
        proof = await verify_rebuild_inputs(
            binding=scope.binding, owner=scope.owner_user_id, source_chat_id=scope.source_chat_id,
            artifact_version_id=scope.artifact_version_id, load=load,
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise OverviewUnavailable from exc
    return {"refs": dict(proof.refs), "absent": list(proof.absent), "sha256": proof.sha256}


def applicable_families(families, evidence):
    present = evidence["refs"].keys()
    absent = evidence["absent"]
    if (absent not in ([], ["theme_capture"]) or present & set(absent)
            or len(set(families)) != len(families) or set(families) != present | set(absent)):
        raise OverviewUnavailable
    return [name for name in families if name in present]


async def capture_impact(source, families, load):
    """Verify the stored selection before staging and on every eligibility read."""
    from mozaiksai.hosts.studio import _baseline_state

    change, scope = source.change, source.scope
    if (not change or not change.impact_set.requires_rebuild or "app_bundle" not in families
            or change.app_id != scope.binding.target_app_id or change.build_family != "app_bundle"
            or change.build_record_id != scope.artifact_version_id):
        raise OverviewUnavailable
    records = {}

    async def exact(*, app_id, build_record_id):
        row = await load(app_id=app_id, build_record_id=build_record_id)
        records[build_record_id] = row
        return row

    evidence = await rebuild_evidence(scope, exact)
    families = applicable_families(families, evidence)
    refs = evidence["refs"]
    pinned = change.refinement_request.extra.get("canonical_inputs_version")
    if (change.router_decision.get("overview_inputs") != evidence
            or change.impact_set.affected_declarative_families != families
            or not isinstance(pinned, dict) or "app_bundle" in pinned
            or {**pinned, "app_bundle": scope.artifact_version_id} != refs):
        raise OverviewUnavailable
    baselines = {}
    for family in families:
        key = refs.get(family)
        if not isinstance(key, str) or not key.strip():
            raise OverviewUnavailable
        record = records.get(key)
        if (record is None or record.id != key or record.app_id != change.app_id or record.build_family != family
                or record.commit_metadata.author_user_id != scope.owner_user_id
                or record.commit_metadata.metadata.get("target_app_id") != change.app_id
                or record.commit_metadata.metadata.get("build_registry_id") != scope.binding.build_registry_id
                or record.lifecycle_status in ("archived", "deleted")
                or (record.lifecycle_status == "draft"
                    and record.commit_metadata.metadata.get("bundle_mode") == "brownfield_genesis_import")):
            raise OverviewUnavailable
        baselines[family] = _baseline_state(record)
        if family == "app_bundle" and (
            record.build_key != change.build_key or record.canonical_inputs_version != pinned
            or baselines[family] != source.baseline_state
        ):
            raise OverviewUnavailable
    return json.dumps(baselines, sort_keys=True, separators=(",", ":"), allow_nan=False)


class OverviewArtifacts:
    """The receipt and all effects share one majority commit. Never use the latest build."""

    def __init__(self, database):
        self.db = database

    async def finished(self, proof: OverviewCompletion) -> bool:
        changes = self.db["ChangeRequests"].with_options(read_concern=ReadConcern("majority"))
        raw = await changes.find_one(_change(proof))
        if raw is None:
            raise OverviewUnavailable
        route = dict(raw["router_decision"])
        if "overview_completion" not in route:
            return False
        saved = route.pop("overview_completion")
        if saved != _receipt(proof, raw, route):
            raise OverviewUnavailable
        return True

    async def _lock(self, session, collection, query, attempt):
        # Mongo snapshot reads alone do not prevent concurrent replacement of
        # an authority row. Take a write conflict on each one in this transaction.
        coll = self.db[collection]
        row = await coll.find_one_and_update(
            {**query, "_overview_fence": {"$exists": False}}, {"$set": {"_overview_fence": attempt}},
            session=session,
        )
        if row is None:
            raise OverviewUnavailable
        result = await coll.update_one(
            {"_id": row["_id"], "_overview_fence": attempt}, {"$unset": {"_overview_fence": ""}}, session=session,
        )
        if result.matched_count != 1:
            raise OverviewUnavailable
        return row

    async def _fence(self, session, proof):
        identity, scope = proof.identity, proof.scope
        if (identity["scope"] != scope.model_dump(mode="json") or identity["attempt_id"] != proof.attempt_id
                or identity["decision_id"] != proof.decision_id or identity["chat_id"] != proof.chat_id
                or identity["action_id"] != "confirm_recommended_workflow"
                or identity["workflow_id"] != "ValueEngine" or identity["journey_id"] != "full_rebuild"
                or identity["original"]["is_full_restart"] is not True):
            raise OverviewUnavailable
        app, owner, target = scope.host_app_id, scope.owner_user_id, scope.binding.target_app_id
        sid = SessionStateStore.session_id_for_scope(app, owner, target)
        binding, workflow = proof.binding, identity["workflow_id"]
        key = receipt_key(proof.decision_id)
        row = await self._lock(session, "SessionRouterState", {
            "_id": sid, "app_id": app, "user_id": owner, "target_app_id": target,
            "current_chat_id": proof.chat_id, "current_workflow_id": workflow,
            "active_revision_id": scope.revision_id, "active_change_request_id": proof.decision_id,
            "journey_key": identity["journey_id"], "journey_registry_digest": identity["registry_digest"],
            "pending_transition_id": None, "pending_harness_decision": None,
            "overview_guard": {"phase": "finalizing", "attempt_id": proof.attempt_id},
            key + ".phase": "published", key + ".completed": {"$exists": False},
        }, proof.attempt_id)
        record = row["overview_receipts"][key.split(".")[1]]
        if (not row.get("overview_epoch") or not row.get("journey_instance_id")
                or record["identity"] != identity or record["binding"] != binding.model_dump(mode="json")
                or binding.build_registry_id != scope.binding.build_registry_id or binding.target_app_id != target
                or binding.phase != "refinement" or binding.build_id == scope.binding.build_id):
            raise OverviewUnavailable
        await self._lock(session, "AppRegistryRecords", {
            "_id": binding.build_registry_id, "app_id": target, "chat_app_id": app, "owner_user_id": owner,
            "genesis_import.status": {"$ne": "reserved"}, "lifecycle_state": "building",
            "current_build_run.build_id": binding.build_id, "current_build_run.phase": binding.phase,
            "current_build_run.status": "building", "active_chat_id": proof.chat_id,
            "current_build_run.active_chat_id": proof.chat_id, "active_workflow_id": workflow,
            "current_build_run.active_workflow_id": workflow,
        }, proof.attempt_id)
        owned = {"app_id": app, "user_id": owner}
        await self._lock(session, "ChatSessions", {
            **owned, "_id": scope.advisor_chat_id, "project_registry_id": binding.build_registry_id,
            "workflow_name": "StudioAdvisor", "status": int(WorkflowStatus.IN_PROGRESS),
        }, proof.attempt_id)
        await self._lock(session, "ChatSessions", {
            **owned, "_id": scope.source_chat_id, "run_build_binding": scope.binding.model_dump(mode="json"),
        }, proof.attempt_id)
        launched = await self._lock(session, "ChatSessions", {
            **owned, "_id": proof.chat_id, "workflow_name": workflow, "session_router_session_id": sid,
            "change_request_id": proof.decision_id, "revision_id": scope.revision_id,
            "trigger_meta.overview_attempt_id": proof.attempt_id, "trigger_meta.action_id": identity["action_id"],
            "trigger_meta.journey_id": identity["journey_id"], "trigger_meta.trigger_source": "refinement",
            "trigger_meta.resolved_workflow_id": workflow, "trigger_meta.requested_workflow_id": workflow,
            "trigger_meta.rerouted_by_dependency": False, "run_build_binding": record["binding"],
            **{k: row[k] for k in ("journey_key", "journey_instance_id", "journey_position", "journey_total_steps")},
            **{"trigger_meta." + k: v for k, v in identity["original"]["retry"].items()},
        }, proof.attempt_id)
        return launched["trigger_meta"]

    async def _commit(self, session, proof):
        from mozaiksai.hosts.studio import _baseline_state

        changes = self.db["ChangeRequests"]
        raw = await changes.find_one(_change(proof), session=session)
        if not raw:
            raise OverviewUnavailable
        change = ChangeRequestDoc.model_validate(raw)
        route = dict(change.router_decision)
        if "overview_completion" in route:
            saved = route.pop("overview_completion")
            if saved != _receipt(proof, raw, route):
                raise OverviewUnavailable
            return
        original = proof.identity["original"]
        if (_digest(change.model_dump(mode="json")) != original["change_sha256"]
                or route["execution_mode"] != "harness_decision" or not change.impact_set.requires_rebuild
                or change.build_record_id != proof.scope.artifact_version_id
                or change.impact_set.model_dump(mode="json") != original["impact_set"]):
            raise OverviewUnavailable
        versions = self.db["ArtifactVersions"]

        async def exact(*, app_id, build_record_id):
            row = await versions.find_one({"_id": build_record_id, "app_id": app_id}, session=session)
            return BuildRecord.model_validate(row) if row else None

        # Verify before the first write, in this transaction. The immutable
        # change digest covers the evidence, including optional theme absence.
        evidence = await rebuild_evidence(proof.scope, exact)
        if (route.get("overview_inputs") != evidence or original["affected_refs"] != evidence["refs"]
                or set(change.impact_set.affected_declarative_families) != set(evidence["refs"])):
            raise OverviewUnavailable
        meta = await self._fence(session, proof)
        now = datetime.now(UTC)
        refs = original["affected_refs"]
        baselines = json.loads(proof.scope.review_baselines)
        if (not refs or refs.get(change.build_family) != change.build_record_id
                or set(refs) != set(baselines) or route["baseline_state"] != baselines.get(change.build_family)):
            raise OverviewUnavailable
        for kind, artifact in refs.items():
            query = {
                "_id": artifact, "app_id": change.app_id, "build_family": kind,
                "commit_metadata.author_user_id": proof.scope.owner_user_id,
                "commit_metadata.metadata.target_app_id": change.app_id,
                "commit_metadata.metadata.build_registry_id": proof.binding.build_registry_id,
                "lifecycle_status": {"$nin": ["archived", "deleted"]},
            }
            raw_version = await versions.find_one(query, session=session)
            if not raw_version:
                raise OverviewUnavailable
            version = BuildRecord.model_validate(raw_version)
            baseline = baselines[kind]
            if (baseline != _baseline_state(version)
                    or (kind == change.build_family and (
                        change.build_key != version.build_key
                        or change.refinement_request.extra["canonical_inputs_version"] != version.canonical_inputs_version
                    ))
                    or (version.lifecycle_status == "draft"
                        and version.commit_metadata.metadata.get("bundle_mode") == "brownfield_genesis_import")):
                raise OverviewUnavailable
            result = await versions.update_one(query, {"$set": {
                "lifecycle_status": "stale", "stale_at": now, "updated_at": now,
                "invalidation_reason": f"change_request:{proof.decision_id}", "invalidated_by_build_record_id": None,
            }}, session=session)
            if result.matched_count != 1:
                raise OverviewUnavailable
        route.update(execution_mode="workflow", requested_workflow_id=meta["requested_workflow_id"],
                     workflow_id=meta["resolved_workflow_id"], workflow_sequence=meta["journey_id"],
                     is_full_restart=True, rerouted_by_dependency=False)
        route["overview_completion"] = _receipt(proof, raw, route)
        result = await changes.update_one(
            {**_change(proof), "router_decision": raw["router_decision"]},
            {"$set": {"router_decision": route}}, session=session,
        )
        if result.matched_count != 1:
            raise OverviewUnavailable

    async def finish_once(self, proof: OverviewCompletion) -> bool:
        # Reconciliation retries the same completion only. Never allocate from here.
        async with await self.db.client.start_session() as session:
            async with session.start_transaction(
                read_concern=ReadConcern("snapshot"), write_concern=WriteConcern("majority"),
            ):
                await self._commit(session, proof)
        return await self.finished(proof)
