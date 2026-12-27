"""Owner observations on one exact ValueEngine proposal, independent of approval."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictStr, computed_field, field_validator

from factory_app.app.modules.app_registry.backend.service import (
    owns_value_idea_claim,
    value_idea_chat_id,
)
from factory_app.workflows._shared.benchmarks import BenchmarkSpec, owner_result
from factory_app.workflows.ValueEngine.validation import (
    Assessment,
    ValidationStep,
    validate_plan,
    validation_next_step,
)
from mozaiksai.core.artifacts import BuildRecord
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.core.session.build_binding import BuildIdentity, RunBuildBinding

OPEN_VALUE_IDEA = "open_saved_value_idea"


class SavedValueIdea(BaseModel):
    """Owner-authorized draft before the workflow produces a concept artifact."""

    dashboard_app_id: BuildIdentity
    host_app_id: BuildIdentity
    target_app_id: BuildIdentity
    build_registry_id: BuildIdentity
    description: str
    revision: str
    started: bool

    @classmethod
    def from_record(
        cls, record: dict[str, Any], *, dashboard_app_id: str, user_id: str,
        tenant_id: str | None, workspace_id: str | None,
    ) -> SavedValueIdea | None:
        brief = record.get("description")
        if brief is not None and not isinstance(brief, str):
            return None
        description = (brief or "").strip()
        if (record.get("owner_user_id") != user_id or not record.get("chat_app_id")
                or record.get("name_source") == "imported_app"
                or record.get("genesis_import") or record.get("artifact_version_id") or record.get("bundle_path")
                or record.get("tenant_id") and record["tenant_id"] != tenant_id
                or record.get("workspace_id") and record["workspace_id"] != workspace_id):
            return None
        chat_id = value_idea_chat_id(record)
        started = owns_value_idea_claim(record, chat_id)
        if not started and (record.get("active_chat_id") or record.get("current_build_run")
                            or record.get("lifecycle_state") != "draft"):
            return None
        key = [dashboard_app_id, chat_id, tenant_id, workspace_id, description]
        return cls(
            dashboard_app_id=dashboard_app_id, host_app_id=record["chat_app_id"],
            target_app_id=record["app_id"], build_registry_id=record["build_registry_id"],
            description=description, revision=hashlib.sha256(json.dumps(key).encode()).hexdigest(), started=started,
        )

    async def published(self, record: dict[str, Any]) -> bool:
        """Only the session allocated for this exact draft can satisfy a retry."""
        from mozaiksai.core.session.launcher import _PERSISTENCE_MANAGER

        sessions = await _PERSISTENCE_MANAGER._coll()
        existing = await sessions.find_one({"_id": value_idea_chat_id(record)}, {
            "app_id": 1, "user_id": 1, "status": 1, "workflow_name": 1, "trigger_meta": 1,
            "run_build_binding": 1, "saved_idea": 1, "session_router_session_id": 1,
        })
        if existing is None:
            return False
        meta = existing.get("trigger_meta") or {}
        changed = HTTPException(409, "The original Value Engine conversation changed. Reopen this app.")
        if (not self.started or existing.get("app_id") != self.host_app_id
                or existing.get("user_id") != record["owner_user_id"] or existing.get("status") != 0
                or existing.get("workflow_name") != "ValueEngine" or existing.get("saved_idea") != (self.description or None)
                or meta.get("action_id") != OPEN_VALUE_IDEA or meta.get("saved_idea_revision") != self.revision):
            raise changed
        if not existing.get("run_build_binding"):
            return False
        try:
            binding = RunBuildBinding.model_validate(existing["run_build_binding"])
        except ValueError as exc:
            raise changed from exc
        if (binding.build_registry_id != self.build_registry_id or binding.target_app_id != self.target_app_id
                or binding.phase != "genesis" or binding.build_id != record["current_build_run"]["build_id"]):
            raise changed
        return bool(existing.get("session_router_session_id"))


class OwnerMeasurement(BaseModel):
    """The owner supplies observations only. Scoring and provenance stay server-side."""

    model_config = ConfigDict(extra="forbid", strict=True)
    protocol_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    value: int = Field(ge=0, le=1_000_000)
    correct: bool


class RecordObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: BuildIdentity
    review_id: BuildIdentity
    chat_id: BuildIdentity
    build_registry_id: BuildIdentity
    target_app_id: BuildIdentity
    observation: StrictStr = Field(min_length=1, max_length=4000)
    assessment: Assessment | None = None
    measurement: OwnerMeasurement | None = None

    @field_validator("observation")
    @classmethod
    def require_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter an observation")
        return value.strip()


class ValueEngineConcept(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dashboard_app_id: BuildIdentity
    host_app_id: BuildIdentity
    target_app_id: BuildIdentity
    build_registry_id: BuildIdentity
    build_id: BuildIdentity
    owner_user_id: str
    chat_id: BuildIdentity
    artifact_version_id: BuildIdentity
    review_id: BuildIdentity
    concept: dict[str, Any]
    observations: list[dict[str, Any]] = Field(default_factory=list)
    can_record: bool

    @computed_field
    def next_step(self) -> ValidationStep:
        return validation_next_step(self.concept.get("validation_plan"), self.observations)

    @computed_field
    def benchmark_protocol_id(self) -> str | None:
        if self.concept.get("status") == "approved" and self.concept.get("benchmark") is not None:
            spec: BenchmarkSpec = BenchmarkSpec.model_validate(self.concept["benchmark"])
            return spec.fingerprint
        return None

    def evidence_scope(self) -> dict[str, str]:
        # Review creates a second immutable build record. Share observations only
        # across those two versions of the same proposal, never across redrafts.
        return {
            "app_id": self.target_app_id, "owner_user_id": self.owner_user_id,
            "host_app_id": self.host_app_id, "dashboard_app_id": self.dashboard_app_id,
            "build_registry_id": self.build_registry_id, "build_id": self.build_id,
            "chat_id": self.chat_id, "review_id": self.review_id,
        }

    async def record(self, request: RecordObservation) -> None:
        if not self.can_record or (
            request.review_id, request.chat_id, request.build_registry_id, request.target_app_id
        ) != (self.review_id, self.chat_id, self.build_registry_id, self.target_app_id):
            raise HTTPException(status_code=409, detail="The concept changed. Reopen it before recording a result.")
        if request.assessment is not None and not self.concept.get("validation_plan"):
            raise HTTPException(status_code=409, detail="This concept has no test criteria to assess.")
        benchmark_result = None
        if measurement := request.measurement:
            if measurement.protocol_id != self.benchmark_protocol_id:
                raise HTTPException(status_code=409, detail="Reopen this concept to check its approved benchmark.")
            benchmark_result = owner_result(
                BenchmarkSpec.model_validate(self.concept["benchmark"]),
                fingerprint=measurement.protocol_id, value=measurement.value, correct=measurement.correct,
            )
        store = BuilderArtifactStore()
        if not await store.record_concept_observation(
            scope=self.evidence_scope(), observation_id=request.id, observation=request.observation,
            artifact_version_id=self.artifact_version_id, assessment=request.assessment, benchmark_result=benchmark_result,
        ):
            raise HTTPException(status_code=409, detail="This observation was already recorded with different content.")
        self.observations = await store.list_concept_observations(scope=self.evidence_scope())


async def authorized_concept(
    *, record: dict[str, Any], version: BuildRecord, dashboard_app_id: str,
    source: dict[str, Any] | None, binding: RunBuildBinding | None,
) -> ValueEngineConcept:
    unavailable = HTTPException(status_code=404, detail="Saved concept unavailable")
    if (binding is None or not source or source.get("workflow_name") != "ValueEngine"
            or version.build_family != "concept" or version.build_key != "concept"
            or version.source_workflow != "ValueEngine" or not version.source_chat_id
            or version.commit_metadata.source_chat_id != version.source_chat_id
            or version.commit_metadata.source_workflow != version.source_workflow
            or version.commit_metadata.author_user_id != record["owner_user_id"]
            or version.lifecycle_status == "deleted"):
        raise unavailable
    try:
        concept = verified_summary_payload(version)
        if (concept.get("app_id") != binding.target_app_id or not concept.get("review_id")
                or concept.get("build_id", binding.build_id) != binding.build_id
                or concept.get("build_registry_id", binding.build_registry_id) != binding.build_registry_id):
            raise unavailable
        if concept.get("validation_plan") is not None:
            validate_plan(concept["validation_plan"])
        if "benchmark" in concept:
            if concept.get("status") != "approved":
                raise unavailable
            BenchmarkSpec.model_validate(concept["benchmark"])
        result = ValueEngineConcept(
            dashboard_app_id=dashboard_app_id, host_app_id=record["chat_app_id"],
            target_app_id=binding.target_app_id, build_registry_id=binding.build_registry_id,
            build_id=binding.build_id, owner_user_id=record["owner_user_id"],
            chat_id=version.source_chat_id, artifact_version_id=version.id,
            review_id=concept["review_id"], concept=concept, can_record=False,
        )
    except ValueError as exc:
        raise unavailable from exc
    store = BuilderArtifactStore()
    current = await store.get_concept(app_id=binding.target_app_id)
    result.can_record = bool(
        record.get("lifecycle_state") != "archived" and source.get("status") in {0, 1}
        and version.lifecycle_status in {"current", "draft"} and version.validation_status != "failed"
        and concept.get("status") in {"draft", "approved"} and current
        and current.get("review_id") == result.review_id
        and current.get("review_owner_user_id") == result.owner_user_id
        and current.get("status") == concept["status"]
        and (current.get("Blueprint") or {}).get("validation_plan") == concept.get("validation_plan")
        and (current.get("Blueprint") or {}).get("comparison") == concept.get("comparison")
        and (current.get("Blueprint") or {}).get("opportunity_review") == concept.get("opportunity_review")
        and (current.get("Blueprint") or {}).get("market_evidence") == concept.get("market_evidence")
        and (current.get("Blueprint") or {}).get("benchmark") == concept.get("benchmark")
    )
    result.observations = await store.list_concept_observations(scope=result.evidence_scope())
    return result
