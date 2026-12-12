"""Artifact-bound compiler inputs; candidate files never supply approval."""
from __future__ import annotations

import asyncio
import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict

from mozaiksai.core.artifacts.content_store import read_verified_artifact_bundle
from mozaiksai.core.artifacts.models import BuildRecord, resolve_canonical_bundle_entry
from mozaiksai.core.artifacts.store import get_artifact_store
from mozaiksai.core.artifacts.summary_artifacts import _summary_bytes, extract_summary_payload
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    resolve_design_access_policy,
    resolve_reviewed_pack_selection,
)
from mozaiksai.core.workflow.generator_support.module_entitlement_gates import (
    resolve_subscription_contract,
)

_MAX_COMPILATION_INPUT_BYTES = 8 * 1024 * 1024


class _InputReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    record_id: str
    sha256: str


class _CompilerInputs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    binding: RunBuildBinding
    app_build_plan: dict[str, Any]
    app_task_batch_items: list[dict[str, Any]]
    app_task_batch_results: dict[str, Any]
    design_docs: _InputReference
    subscription_contract: _InputReference | None = None


class _CompilationBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[2] = 2
    archive_sha256: str
    parent_record_id: str | None = None
    inputs: _CompilerInputs
    inputs_sha256: str


def _digest(value: Any) -> str:
    encoded = _summary_bytes(value)
    if len(encoded) > _MAX_COMPILATION_INPUT_BYTES:
        raise ValueError("Approved compilation inputs exceed the 8 MiB inline evidence limit")
    return hashlib.sha256(encoded).hexdigest()


def record_build_binding(record: BuildRecord) -> RunBuildBinding:
    """Validate the complete canonical binding carried by a saved artifact."""
    metadata = record.commit_metadata.metadata
    return RunBuildBinding.model_validate({key: metadata.get(key) for key in RunBuildBinding.model_fields})


async def _summary(store: Any, *, app_id: str, owner_user_id: str, family: str, record_id: str) -> tuple[BuildRecord, dict[str, Any], str]:
    record = await store.get_build_record(app_id=app_id, build_record_id=record_id)
    if record is None or (
        record.id != record_id or record.app_id != app_id or record.build_family != family
        or record.build_key != family or record.commit_metadata.author_user_id != owner_user_id
        or record.source_workflow != {"design_docs": "DesignDocs", "subscription_contract": "SubscriptionContractDesigner"}[family]
        or record.lifecycle_status.value not in {"current", "draft"}
    ):
        raise ValueError(f"Approved compilation {family} record is unavailable or out of scope")
    payload = extract_summary_payload(record)
    if not isinstance(payload, dict):
        raise ValueError(f"Approved compilation {family} summary is missing")
    encoded = _summary_bytes(payload)
    digest = hashlib.sha256(encoded).hexdigest()
    if len(record.files_manifest) != 1 or (
        record.files_manifest[0].path != f"{family}.json"
        or record.files_manifest[0].sha256 != digest
        or record.files_manifest[0].size_bytes != len(encoded)
    ):
        raise ValueError(f"Approved compilation {family} summary identity changed")
    return record, payload, digest


async def _context_from_inputs(
    inputs: _CompilerInputs, *, store: Any, owner_user_id: str, capability_packs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from factory_app.workflows.AppGenerator.tools.task_integrity import settled_task_snapshot

    design, payload, digest = await _summary(
        store, app_id=inputs.binding.target_app_id, owner_user_id=owner_user_id,
        family="design_docs", record_id=inputs.design_docs.record_id,
    )
    if digest != inputs.design_docs.sha256 or design.source_workflow != "DesignDocs":
        raise ValueError("Approved compilation DesignDocs identity changed")
    context = {
        "run_build_binding": inputs.binding.model_dump(),
        "app_build_plan": deepcopy(inputs.app_build_plan),
        "app_task_batch_items": deepcopy(inputs.app_task_batch_items),
        "app_task_batch_results": deepcopy(inputs.app_task_batch_results),
        "app_task_batch_status": "completed",
        "data_contract": deepcopy(payload.get("data_contract")),
        "design_surface_map": deepcopy(payload.get("surface_map")),
        "design_docs_artifact": design.model_dump(mode="json", by_alias=True),
    }
    if capability_packs is not None:
        context["capability_packs"] = deepcopy(capability_packs)
    settled_task_snapshot(context)
    # The existing owner verifies policy review and exact design/data identity.
    resolve_design_access_policy(context)
    from factory_app.workflows._shared.pack_selection import (
        validate_reviewed_pack_choices,
        validate_subscription_write_path,
    )

    validate_reviewed_pack_choices(context, inputs.app_build_plan.get("capability_packs") or [])
    if capability_packs is not None:
        validate_reviewed_pack_choices(context, capability_packs, recorded=True)
    if inputs.subscription_contract is not None:
        _, contract, digest = await _summary(
            store, app_id=inputs.binding.target_app_id, owner_user_id=owner_user_id,
            family="subscription_contract", record_id=inputs.subscription_contract.record_id,
        )
        if digest != inputs.subscription_contract.sha256:
            raise ValueError("Approved compilation subscription identity changed")
        context["subscription_contract"] = contract
    validate_subscription_write_path(context, context.get("subscription_contract"))
    return context


async def capture_app_compilation_inputs(
    context: Any, *, owner_user_id: str, archive_sha256: str, artifact_store: Any,
) -> dict[str, Any] | None:
    """Freeze actual approved input references at successful Factory registration.

    This is a trusted lifecycle operation, never an upload/model tool. Missing
    authority refuses transformed packs; there is no latest-record lookup.
    """
    if context is None:
        return None
    plan = detach(context.get("app_build_plan"))
    contract = resolve_subscription_contract(context)
    if not isinstance(plan, dict):
        return None
    projected = detach(context.get("design_docs_build_artifact")) or detach(context.get("design_docs_artifact"))
    summary = extract_summary_payload(projected) if isinstance(projected, dict) else None
    experience = summary.get("experience_spec") if isinstance(summary, dict) else None
    # A page-only app still needs its reviewed route gates replayed on refinement.
    # This only selects validation: the exact stored record and review are verified below.
    page_review = isinstance(summary, dict) and isinstance(summary.get("access_policy_review"), dict) and bool(
        isinstance(experience, dict) and experience.get("pages")
    )
    pack_inputs = (context.get("data_contract") is not None or contract is not None) and bool(
        plan.get("capability_packs") or resolve_reviewed_pack_selection(context)
    )
    if not pack_inputs and not page_review:
        return None
    if context.get("app_plan_outcome") != "ready":
        raise ValueError("Approved compilation requires the validated ready AppBuildPlan")
    from factory_app.workflows.AppGenerator.tools.task_integrity import settled_task_snapshot

    task_items, task_results = settled_task_snapshot(context)
    binding = RunBuildBinding.model_validate(detach(context.get("run_build_binding")))
    if not isinstance(projected, dict) or not projected.get("_id"):
        raise ValueError("Approved compilation requires the exact bound DesignDocs record")
    design, payload, digest = await _summary(
        artifact_store, app_id=binding.target_app_id, owner_user_id=owner_user_id,
        family="design_docs", record_id=projected["_id"],
    )
    if extract_summary_payload(projected) != payload or any(
        detach(context.get(key)) != payload.get(field)
        for key, field in (("data_contract", "data_contract"), ("design_surface_map", "surface_map"))
    ):
        raise ValueError("Approved compilation context differs from its bound DesignDocs")
    subscription = None
    if contract is not None:
        projected_contract = detach(context.get("subscription_contract_artifact")) or {}
        record_id = context.get("subscription_contract_artifact_version_id") or projected_contract.get("_id")
        if not record_id:
            raise ValueError("Approved compilation requires the exact subscription record")
        _, saved_contract, contract_digest = await _summary(
            artifact_store, app_id=binding.target_app_id, owner_user_id=owner_user_id,
            family="subscription_contract", record_id=record_id,
        )
        if contract != saved_contract:
            raise ValueError("Approved compilation subscription differs from its bound record")
        subscription = _InputReference(record_id=record_id, sha256=contract_digest)
    inputs = _CompilerInputs(
        binding=binding, app_build_plan=plan,
        app_task_batch_items=task_items, app_task_batch_results=task_results,
        design_docs=_InputReference(record_id=design.id, sha256=digest), subscription_contract=subscription,
    )
    from factory_app.workflows.AppGenerator.tools.generate_and_download import (
        _selected_capability_packs,
    )

    await _context_from_inputs(
        inputs, store=artifact_store, owner_user_id=owner_user_id,
        capability_packs=_selected_capability_packs(context),
    )
    return _CompilationBinding(
        archive_sha256=archive_sha256, inputs=inputs, inputs_sha256=_digest(inputs.model_dump(mode="json")),
    ).model_dump(mode="json")


_RESOLVER_KEY = object()


@dataclass(frozen=True, init=False)
class ApprovedAppCompilation:
    """Opaque immutable validation input, issued only by the scoped resolver."""

    _context_json: bytes
    _binding_json: str | None
    _record_id: str
    _app_id: str

    def __init__(self, *, key: object, context: dict[str, Any], binding: _CompilationBinding | None, record: BuildRecord):
        if key is not _RESOLVER_KEY:
            raise TypeError("ApprovedAppCompilation must be obtained through resolve_app_compilation_inputs")
        object.__setattr__(self, "_context_json", _summary_bytes(context))
        object.__setattr__(self, "_binding_json", binding.model_dump_json() if binding else None)
        object.__setattr__(self, "_record_id", record.id)
        object.__setattr__(self, "_app_id", record.app_id)

    def context_for(self, app_id: str) -> dict[str, Any]:
        if app_id != self._app_id:
            raise ValueError("Approved compilation belongs to a different app")
        return cast(dict[str, Any], json.loads(self._context_json))

    def for_child(self, archive_sha256: str) -> dict[str, Any] | None:
        if self._binding_json is None:
            # Workflow-only refinements inherit their reference in canonical_inputs_version.
            return None
        binding = _CompilationBinding.model_validate_json(self._binding_json)
        return binding.model_copy(update={
            "archive_sha256": archive_sha256, "parent_record_id": self._record_id,
        }).model_dump(mode="json")


async def resolve_pinned_workflow_bundle(
    app_record: BuildRecord, *, app_id: str, owner_user_id: str, build_registry_id: str, artifact_store: Any,
) -> tuple[BuildRecord, dict[str, Any]] | None:
    """Resolve the selected app's immutable workflow input within its owner's build."""
    from factory_app.workflows._shared.workflow_integration import (
        workflow_integration_metadata_from_artifact,
    )

    workflow_ref = app_record.canonical_inputs_version.get("workflow_bundle")
    if workflow_ref is None:
        return None
    app_binding = record_build_binding(app_record)
    if (not owner_user_id or app_record.app_id != app_id or app_record.build_family != "app_bundle"
            or app_record.commit_metadata.author_user_id != owner_user_id or app_binding.target_app_id != app_id
            or app_binding.build_registry_id != build_registry_id):
        raise ValueError("Workflow input belongs to a different app or owner")
    workflow = await artifact_store.get_build_record(app_id=app_id, build_record_id=workflow_ref)
    if (workflow is None or workflow.id != workflow_ref or workflow.app_id != app_id
            or workflow.commit_metadata.author_user_id != owner_user_id):
        raise ValueError(f"Approved workflow bundle {workflow_ref!r} is missing or out of scope")
    workflow_binding = record_build_binding(workflow)
    if workflow_binding.target_app_id != app_id or workflow_binding.build_registry_id != build_registry_id:
        raise ValueError(f"Approved workflow bundle {workflow_ref!r} is outside the owned build")
    metadata = await asyncio.to_thread(workflow_integration_metadata_from_artifact, workflow)
    if metadata is None:
        raise ValueError(f"Approved workflow bundle {workflow_ref!r} has no verifiable integration metadata")
    return workflow, metadata


async def resolve_app_compilation_inputs(
    *, app_id: str, build_record_id: str, owner_user_id: str, build_registry_id: str,
    artifact_store: Any = None,
) -> ApprovedAppCompilation | None:
    """Resolve saved authority with exact app/owner/registry/archive/input lineage.

    The host supplies authenticated ownership and registry scope. Returning
    None leaves old/unbound bundles on strict static-template validation.
    Unverifiable reviewed sources are invalid compilation inputs.
    """
    from factory_app.workflows._shared.artifact_bundle import APP_BUNDLE_MAX_TOTAL_BYTES
    from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
        ManagedCapabilityTemplateError,
    )
    from mozaiksai.core.session.build_context import BuildContextError

    store = artifact_store or get_artifact_store()
    record: BuildRecord | None = await store.get_build_record(app_id=app_id, build_record_id=build_record_id)
    if record is None:
        raise ValueError("Approved compilation bundle or parent is missing")
    selected = record
    if selected.id != build_record_id:
        raise ValueError("Approved compilation returned a different build record")
    workflow_ref = selected.canonical_inputs_version.get("workflow_bundle")
    first: _CompilationBinding | None = None
    seen: set[str] = set()
    while record is not None:
        if record.id in seen or len(seen) >= 100:
            raise ValueError("Approved compilation lineage is cyclic or exceeds its bound")
        seen.add(record.id)
        raw = record.commit_metadata.metadata.get("compilation_inputs")
        if raw is None and first is None and workflow_ref is None:
            return None
        if isinstance(raw, dict) and raw.get("version") == 1:
            raise ValueError("Approved compilation version 1 lacks immutable task evidence; a new Factory build is required")
        binding = record_build_binding(record)
        if (
            record.app_id != app_id or record.build_family != "app_bundle" or record.build_key != "app_bundle"
            or record.lineage_root_id != selected.lineage_root_id
            or record.commit_metadata.author_user_id != owner_user_id or not owner_user_id
            or binding.target_app_id != app_id or binding.build_registry_id != build_registry_id
        ):
            raise ValueError("Approved compilation bundle is outside the owned build")
        if record.canonical_inputs_version.get("workflow_bundle") != workflow_ref:
            raise ValueError("Approved compilation workflow input changed across refinement lineage")
        if raw is None and first is None:
            context = {"capability_packs": deepcopy(selected.commit_metadata.metadata.get("capability_packs") or [])}
            break
        saved = _CompilationBinding.model_validate(raw)
        if (
            saved.archive_sha256 != resolve_canonical_bundle_entry(record).sha256
            or saved.inputs_sha256 != _digest(saved.inputs.model_dump(mode="json"))
            or (first is not None and saved.inputs != first.inputs)
            or record.commit_metadata.metadata.get("capability_packs") != selected.commit_metadata.metadata.get("capability_packs")
            or record.canonical_inputs_version.get("design_docs") != saved.inputs.design_docs.record_id
            or (saved.inputs.subscription_contract is not None and record.canonical_inputs_version.get("subscription_contract")
                != saved.inputs.subscription_contract.record_id)
        ):
            raise ValueError("Approved compilation archive, inputs or lineage identity changed")
        first = first or saved
        if saved.parent_record_id is None:
            if record.source_workflow != "AppGenerator" or saved.inputs.binding != binding:
                raise ValueError("Approved compilation origin is not the bound Factory save")
            try:
                context = await _context_from_inputs(
                    saved.inputs, store=store, owner_user_id=owner_user_id,
                    capability_packs=deepcopy(selected.commit_metadata.metadata.get("capability_packs") or []),
                )
            except (ManagedCapabilityTemplateError, BuildContextError) as exc:
                raise ValueError("Approved compilation pack sources could not be verified. Renew DesignDocs review.") from exc
            break
        if saved.parent_record_id != record.parent_build_record_id:
            raise ValueError("Approved compilation parent differs from bundle lineage")
        record = await store.get_build_record(app_id=app_id, build_record_id=saved.parent_record_id)
        if record is not None and record.id != saved.parent_record_id:
            raise ValueError("Approved compilation returned a different parent record")
    else:
        raise ValueError("Approved compilation bundle or parent is missing")

    pinned = await resolve_pinned_workflow_bundle(
        selected, app_id=app_id, owner_user_id=owner_user_id, build_registry_id=build_registry_id, artifact_store=store,
    )
    if pinned is not None:
        workflow, metadata = pinned
        context["artifact_version_refs"] = {"workflow_bundle": workflow.id}
        context["workflow_integration_metadata"] = metadata
    await read_verified_artifact_bundle(selected, max_bytes=APP_BUNDLE_MAX_TOTAL_BYTES)
    return ApprovedAppCompilation(key=_RESOLVER_KEY, context=context, binding=first, record=selected)
