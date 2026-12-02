"""Verified, immutable inputs for revising a saved Factory design document."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.artifacts.summary_artifacts import _summary_bytes, verified_summary_payload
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


def document_revision_baseline(context: Any) -> DocumentRevisionBaseline | None:
    data = context_to_dict(context)
    raw = data.get("document_revision_baseline")
    if raw is None:
        request = data.get("refinement_request_meta")
        if (isinstance(request, dict) and request.get("build_family") == "design_docs"
                and isinstance(request.get("extra"), dict) and request["extra"].get("document_origin")):
            raise ValueError("Selected document revision is missing its admitted input snapshot")
        return None
    baseline = _validate(raw)
    binding = RunBuildBinding.model_validate(data.get("run_build_binding"))
    request = data.get("refinement_request_meta")
    if (binding.phase != "refinement" or binding.target_app_id != baseline.target_app_id
            or binding.build_registry_id != baseline.build_registry_id
            or data.get("user_id") != baseline.owner_user_id
            or data.get("workflow_sequence") not in {"design_patch", "design_revision", "app_surface_revision"}
            or not isinstance(request, dict) or request.get("build_family") != "design_docs"
            or request.get("build_record_id") != baseline.document.id):
        raise ValueError("Selected document snapshot belongs to a different request")
    return baseline


def _context_projection(document: BuildRecord, inputs: dict[str, BuildRecord]) -> dict[str, Any]:
    summary = verified_summary_payload(document)
    concept = verified_summary_payload(inputs["concept"]) if "concept" in inputs else {}
    theme = inputs.get("theme_capture")
    return {
        "concept_overview": concept.get("concept_overview"),
        "concept_blueprint": concept,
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
    return dict(baseline.context) if baseline else None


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
