"""Resolve the saved design and subscription inputs for Factory exports."""

from __future__ import annotations

from typing import Any

from factory_app.workflows._shared.platform.build_target import require_build_binding, stock_export
from factory_app.workflows._shared.theme_background import load_pinned_theme_capture
from factory_app.workflows.DesignDocs.tools.save_design_doc import verify_generator_design_inputs
from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload
from mozaiksai.core.workflow.generator_support.module_entitlement_gates import (
    resolve_subscription_contract,
)
from mozaiksai.core.workflow.pack.config import get_workflow_sequence, load_global_pack_graph

_PRODUCERS = {"design_docs": "DesignDocs", "subscription_contract": "SubscriptionContractDesigner"}


def verify_subscription_design_input(subscription: BuildRecord, design_id: str) -> None:
    """A verified subscription can only follow the immutable design it actually records."""
    if subscription.canonical_inputs_version.get("design_docs") != design_id:
        raise ValueError("The saved subscription did not use the pinned design; rerun SubscriptionContractDesigner from that design")


async def load_pinned_input_record(
    *, artifact_store: Any, family: str, record_id: str, app_id: str, user_id: str,
) -> BuildRecord:
    producer = _PRODUCERS[family]
    record: BuildRecord | None = await artifact_store.get_build_record(app_id=app_id, build_record_id=record_id)
    if (record is None or record.id != record_id or record.app_id != app_id
            or record.build_family != family or record.build_key != family
            or record.lifecycle_status not in {"draft", "current"} or not record.source_chat_id
            or record.source_workflow != producer or record.commit_metadata.source_workflow != producer
            or record.commit_metadata.source_chat_id != record.source_chat_id
            or record.commit_metadata.author_user_id != user_id):
        raise ValueError(f"The pinned {family} input is unavailable or outside this build")
    return record


async def export_input_versions(
    context: Any, *, workflow: str, app_id: str, user_id: str | None, artifact_store: Any,
    additional_families: tuple[str, ...] = (),
) -> dict[str, str]:
    from factory_app.workflows._shared.revision_app_source import app_contract_source_inputs
    from factory_app.workflows._shared.subscription_revision import subscription_revision_baseline
    from mozaiksai.core.artifacts import resolve_latest_artifact_version_refs

    revision = subscription_revision_baseline(context)
    app_inputs = await app_contract_source_inputs(context, artifact_store=artifact_store)

    predecessor_workflows: set[str] = set()
    sequence_id = context.get("workflow_sequence")
    if sequence_id:
        pack = load_global_pack_graph()
        sequence = get_workflow_sequence(pack, sequence_id) if pack else None
        if sequence and any(workflow in step.workflows for step in sequence.steps):
            for step in sequence.steps:
                if workflow in step.workflows:
                    break
                predecessor_workflows.update(step.workflows)

    selected_inputs = revision.app_inputs if revision else app_inputs
    current_families = list(additional_families) if selected_inputs is None else []
    owned = {family: selected_inputs[family] for family in additional_families
             if selected_inputs is not None and family in selected_inputs}
    if "theme_capture" in additional_families and (
        selected_inputs is None or context.get("workflow_sequence") == "theme_revision"
    ):
        theme = await load_pinned_theme_capture(context, artifact_store=artifact_store)
        if theme is not None:
            owned["theme_capture"] = theme.id
            if "theme_capture" in current_families:
                current_families.remove("theme_capture")
        elif stock_export(context) and "theme_capture" in current_families:
            # No current lookup for an optional input that this build did not supply.
            current_families.remove("theme_capture")
    for family, producer in _PRODUCERS.items():
        record_id = revision.design_record.id if family == "design_docs" and revision else context.get(f"{family}_artifact_version_id")
        if not record_id:
            if revision or producer in predecessor_workflows or stock_export(context):
                raise ValueError(f"Missing exact {family} input from the preceding {producer} stage")
            if app_inputs is not None:
                if family in app_inputs or (family == "subscription_contract" and resolve_subscription_contract(context) is not None):
                    raise ValueError(f"The selected app's {family} must be rebuilt from the revised design")
            else:
                current_families.append(family)
            continue
        binding = require_build_binding(context)
        if not user_id or app_id != binding.target_app_id:
            raise ValueError(f"The pinned {family} input is unavailable or outside this build")
        record = await load_pinned_input_record(
            artifact_store=artifact_store, family=family, record_id=record_id, app_id=app_id, user_id=user_id,
        )
        if family == "design_docs":
            if app_inputs is not None and record.parent_build_record_id != app_inputs["design_docs"]:
                raise ValueError("The revised design did not descend from the selected app's design")
            verify_generator_design_inputs(
                context, record, user_id=user_id,
                build_id=revision.input_binding.build_id if revision else binding.build_id,
            )
        else:
            if app_inputs is not None and record.parent_build_record_id != app_inputs.get("subscription_contract"):
                raise ValueError("The subscription did not descend from the selected app's subscription")
            if resolve_subscription_contract(context) != verified_summary_payload(record):
                raise ValueError("The subscription presented to the generator differs from its pinned input")
            if design_id := (revision.design_record.id if revision else context.get("design_docs_artifact_version_id")):
                verify_subscription_design_input(record, design_id)
        owned[family] = record.id
    current = await resolve_latest_artifact_version_refs(
        app_id=app_id, artifact_kinds=current_families, artifact_store=artifact_store,
    ) if current_families else {}
    return {**current, **owned}
