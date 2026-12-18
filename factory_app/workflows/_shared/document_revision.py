"""Verified, immutable inputs for revising a saved Factory design document."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.artifacts.summary_artifacts import _summary_bytes, verified_summary_payload
from mozaiksai.core.data.persistence.artifact_store import concept_build_input
from mozaiksai.core.session.build_binding import BuildIdentity, RunBuildBinding
from mozaiksai.core.workflow.context.context_utils import context_to_dict

_MAX_BYTES = 8 * 1024 * 1024
_PRODUCERS = {"concept": "ValueEngine", "theme_capture": "ThemeCapture"}


class DocumentRevisionBaseline(BaseModel):
    """A run input snapshot admitted by Studio before invalidation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["mozaiks.document_revision_baseline.v1"] = "mozaiks.document_revision_baseline.v1"
    owner_user_id: str
    build_registry_id: BuildIdentity
    target_app_id: BuildIdentity
    document: BuildRecord
    inputs: dict[str, BuildRecord]
    context: dict[str, Any]
    payload_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


def _digest(value: dict[str, Any]) -> str:
    raw = _summary_bytes({key: item for key, item in value.items() if key != "payload_sha256"})
    if len(raw) > _MAX_BYTES:
        raise ValueError("Selected document inputs exceed the 8 MiB snapshot limit")
    return hashlib.sha256(raw).hexdigest()


def _validate(raw: Any) -> DocumentRevisionBaseline:
    baseline = DocumentRevisionBaseline.model_validate(raw)
    if _digest(baseline.model_dump(mode="json", by_alias=True)) != baseline.payload_sha256:
        raise ValueError("Selected document input snapshot changed")
    document = baseline.document
    if (not baseline.owner_user_id or document.app_id != baseline.target_app_id
            or document.build_family != "design_docs" or document.build_key != "design_docs"
            or document.source_workflow != "DesignDocs" or not document.source_chat_id
            or document.commit_metadata.source_workflow != document.source_workflow
            or document.commit_metadata.source_chat_id != document.source_chat_id
            or document.commit_metadata.author_user_id != baseline.owner_user_id
            or document.lifecycle_status.value not in {"current", "draft", "superseded"}):
        raise ValueError("Selected document is outside this revision")
    verified_summary_payload(document)
    if set(baseline.inputs) != set(document.canonical_inputs_version):
        raise ValueError("Selected document input inventory changed")
    for family, record in baseline.inputs.items():
        if (family not in _PRODUCERS or record.id != document.canonical_inputs_version[family]
                or record.app_id != baseline.target_app_id or record.build_family != family
                or record.build_key != family or record.commit_metadata.author_user_id != baseline.owner_user_id
                or record.source_workflow != _PRODUCERS.get(family) or not record.source_chat_id
                or record.commit_metadata.source_workflow != record.source_workflow
                or record.commit_metadata.source_chat_id != record.source_chat_id
                or record.lifecycle_status.value not in {"current", "draft", "superseded"}):
            raise ValueError(f"Selected {family} input is outside this revision")
        verified_summary_payload(record)
    if "concept" not in baseline.inputs:
        raise ValueError("Selected design has no exact concept input")
    if baseline.context != _context_projection(document, baseline.inputs):
        raise ValueError("Selected document context differs from its recorded inputs")
    return baseline


async def capture_document_revision_baseline(
    document: BuildRecord, *, owner_user_id: str, build_registry_id: str, artifact_store: Any,
) -> dict[str, Any]:
    """Capture the selected record and its own input refs; never query latest."""
    inputs = {}
    for family, record_id in document.canonical_inputs_version.items():
        if family not in _PRODUCERS:
            raise ValueError(f"Unsupported selected design input {family!r}")
        record = await artifact_store.get_build_record(app_id=document.app_id, build_record_id=record_id)
        if record is None:
            raise ValueError(f"Selected design input {family!r} is unavailable")
        inputs[family] = record
    baseline = DocumentRevisionBaseline(
        owner_user_id=owner_user_id, build_registry_id=build_registry_id, target_app_id=document.app_id,
        document=document, inputs=inputs, context=_context_projection(document, inputs), payload_sha256="0" * 64,
    ).model_dump(mode="json", by_alias=True)
    baseline["payload_sha256"] = _digest(baseline)
    return _validate(baseline).model_dump(mode="json", by_alias=True)


async def capture_app_design_revision_baseline(
    app: BuildRecord, *, owner_user_id: str, build_registry_id: str, artifact_store: Any,
) -> dict[str, Any]:
    """Restore the accepted app's design and its recorded inputs for contract changes."""
    from factory_app.workflows._shared.revision_app_source import is_accepted_revision_source

    metadata = app.commit_metadata.metadata
    design_id = app.canonical_inputs_version.get("design_docs")
    if (not design_id or not is_accepted_revision_source(app) or app.commit_metadata.author_user_id != owner_user_id
            or metadata.get("target_app_id") != app.app_id or metadata.get("build_registry_id") != build_registry_id):
        raise ValueError("Expected an accepted app and its design from this owner's build")
    document = await artifact_store.get_build_record(app_id=app.app_id, build_record_id=design_id)
    if document is None or document.id != design_id or document.app_id != app.app_id:
        raise ValueError("The accepted app's recorded design is unavailable")
    # Both dependent outputs will be regenerated. Their recorded parents must
    # belong to this design before their ids can be used as the new lineage.
    for family, producer in (("subscription_contract", "SubscriptionContractDesigner"), ("workflow_bundle", "AgentGenerator")):
        record_id = app.canonical_inputs_version.get(family)
        if not record_id:
            continue
        record = await artifact_store.get_build_record(app_id=app.app_id, build_record_id=record_id)
        if (record is None or record.id != record_id or record.app_id != app.app_id or record.build_family != family
                or record.commit_metadata.author_user_id != owner_user_id or record.source_workflow != producer
                or record.lifecycle_status in {"archived", "deleted"} or record.canonical_inputs_version.get("design_docs") != document.id):
            raise ValueError(f"The selected app's {family} does not belong to its recorded design")
        if family == "subscription_contract":
            verified_summary_payload(record)
            concept_id = record.canonical_inputs_version.get("concept")
            if concept_id and concept_id != document.canonical_inputs_version.get("concept"):
                raise ValueError("The selected subscription belongs to a different concept")
        elif record.canonical_inputs_version.get("subscription_contract") != app.canonical_inputs_version.get("subscription_contract"):
            raise ValueError("The selected workflow bundle belongs to a different subscription")
    return await capture_document_revision_baseline(
        document, owner_user_id=owner_user_id, build_registry_id=build_registry_id, artifact_store=artifact_store,
    )


def document_revision_baseline(context: Any) -> DocumentRevisionBaseline | None:
    data = context_to_dict(context)
    raw = data.get("document_revision_baseline")
    request = data.get("refinement_request_meta") or {}
    if not isinstance(request, dict):
        raise ValueError("Invalid document revision request")
    app_contract_revision = (data.get("workflow_sequence") in {"app_surface_revision", "design_revision"}
                             and request.get("build_family") == "app_bundle"
                             and (data.get("change_intent") or {}).get("requires_app_contract_revision") is True)
    if raw is None:
        if app_contract_revision or (request.get("build_family") == "design_docs"
                and isinstance(request.get("extra"), dict) and request["extra"].get("document_origin")):
            raise ValueError("Selected document revision is missing its admitted input snapshot")
        return None
    baseline = _validate(raw)
    binding = RunBuildBinding.model_validate(data.get("run_build_binding"))
    document_id = request.get("build_record_id") if request.get("build_family") == "design_docs" else None
    if app_contract_revision:
        # Studio takes these refs from the selected app record, before invalidation.
        document_id = (request.get("extra", {}).get("canonical_inputs_version") or {}).get("design_docs")
    if (binding.phase != "refinement" or binding.target_app_id != baseline.target_app_id
            or binding.build_registry_id != baseline.build_registry_id
            or data.get("user_id") != baseline.owner_user_id
            or data.get("workflow_sequence") not in {"design_patch", "design_revision", "app_surface_revision"}
            or document_id != baseline.document.id):
        raise ValueError("Selected document snapshot belongs to a different request")
    return baseline


def _context_projection(document: BuildRecord, inputs: dict[str, BuildRecord]) -> dict[str, Any]:
    summary = verified_summary_payload(document)
    concept = verified_summary_payload(inputs["concept"]) if "concept" in inputs else {}
    theme = inputs.get("theme_capture")
    return {
        "concept_overview": concept.get("concept_overview"),
        "concept_blueprint": concept_build_input(concept),
        "captured_theme_config": verified_summary_payload(theme).get("theme_config") if theme else None,
        "frontend_design_document": summary.get("frontend_markdown"),
        "backend_design_document": summary.get("backend_markdown"),
        "database_design_document": summary.get("database_markdown"),
        "experience_spec": summary.get("experience_spec"),
        "design_surface_map": summary.get("surface_map"),
        "data_contract": summary.get("data_contract"),
    }


def document_revision_context(context: Any) -> dict[str, Any] | None:
    baseline = document_revision_baseline(context)
    if baseline is None:
        return None
    selected = dict(baseline.context)
    policy = verified_summary_payload(baseline.document).get("access_policy")
    if policy is not None:
        selected["access_policy"] = policy
    return selected


def inject_document_revision_context(agent: Any, messages: list[dict[str, Any]]) -> None:
    """Override current data-reference prose with the admitted version's evidence."""
    from factory_app.workflows._shared.hook_utils import update_agent_section

    projection = document_revision_context(agent.context_variables)
    if projection is None:
        return
    encoded = json.dumps(projection, sort_keys=True, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 256_000:
        raise ValueError("Selected document prompt exceeds the 256 KiB context limit")
    update_agent_section(agent, "[SELECTED DOCUMENT REVISION]", "\n".join([
        "Revise the saved design below using refinement_request. These are the selected version's exact inputs.",
        "Use this evidence for the baseline; preserve unrequested behavior and carry changes through the typed design bundle.",
        "Current data-reference values do not replace this selected baseline. Retain existing permissions unless explicitly reviewed.",
        encoded,
    ]))
