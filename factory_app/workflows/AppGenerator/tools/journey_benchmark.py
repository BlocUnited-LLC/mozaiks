"""Advisory scoring of an approved Value Engine task in the existing sealed preview."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from factory_app.workflows._shared.benchmarks import BenchmarkSpec, compare_results, factory_result
from factory_app.workflows._shared.document_revision import capture_document_revision_baseline
from factory_app.workflows._shared.platform.build_target import require_build_binding
from factory_app.workflows.AppGenerator.tools.record_checks import RecordChecks
from mozaiksai.core.artifacts import get_artifact_store
from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload


async def _approved(context: Any, previous: BuildRecord | None) -> tuple[str, BenchmarkSpec] | None:
    """Resolve the immutable design's own concept. Never select a newer idea or parse model text."""
    binding = require_build_binding(context)
    owner = context.get("user_id")
    design_id = context.get("design_docs_artifact_version_id")
    if not design_id and previous:
        design_id = previous.canonical_inputs_version.get("design_docs")
    if not owner or not design_id:
        return None
    store = get_artifact_store()
    design = await store.get_build_record(app_id=binding.target_app_id, build_record_id=design_id)
    if (not design or design.id != design_id or design.app_id != binding.target_app_id
            or not design.canonical_inputs_version.get("concept")):
        return None
    snapshot = await capture_document_revision_baseline(
        design, owner_user_id=owner, build_registry_id=binding.build_registry_id, artifact_store=store,
    )
    concept = BuildRecord.model_validate(snapshot["inputs"]["concept"])
    summary = verified_summary_payload(concept)
    if (summary.get("status") != "approved" or not summary.get("review_id")
            or summary.get("app_id") != binding.target_app_id or not summary.get("build_id")
            or summary.get("build_registry_id") != binding.build_registry_id
            or binding.phase == "genesis" and summary["build_id"] != binding.build_id
            or not summary.get("benchmark")):
        return None
    spec = BenchmarkSpec.model_validate(summary["benchmark"])
    return (concept.id, spec) if spec.journey_id else None


def _prior_result(
    previous: BuildRecord, baseline: dict[str, Any], image: str, key: str,
) -> dict[str, Any] | None:
    """The accepted source was loaded by read_revision_source and re-indexed from its archive."""
    validation = previous.commit_metadata.metadata.get("app_validation_result") or {}
    browser = validation.get("generated_ui_browser") or {}
    journeys = browser.get("journeys") or {}
    trial = journeys.get("benchmark")
    if (not isinstance(trial, dict) or previous.id != baseline.get("record_id")
            or validation.get("validation_status") != "passed"
            or browser.get("image_id") != image or browser.get("status") not in {"passed", "not_applicable"}
            or journeys.get("check_source") != "generated" or key not in journeys.get("passed", ())
            or trial.get("journey_id") != key or trial.get("correct") is not True
            or journeys.get("archive_sha256") != baseline.get("archive_sha256")
            or journeys.get("build_id") != baseline.get("build_id") or trial.get("build_id") != journeys.get("build_id")):
        return None
    return trial


async def attach_benchmark(
    context: Any, result: dict[str, Any], action_counts: dict[str, int], *,
    image: str, previous: BuildRecord | None, matched: bool, compiled: RecordChecks | None,
) -> None:
    """Compare only host-compiled record trials. No model, extra preview or release authority."""
    try:
        async with asyncio.timeout(5):
            approved = await _approved(context, previous)
        if not approved:
            return
        binding = require_build_binding(context)
        if result.get("build_id", binding.build_id) != binding.build_id:
            return
        concept_id, spec = approved
        selector = spec.journey_id
        if not selector:
            return
        key = compiled.benchmark_journey(selector) if compiled else None
        correct = None
        if key and result.get("check_source") == "generated":
            if key in action_counts and key in result["passed"]:
                correct = True
            elif key in result["failed"]:
                correct = False
        trial = factory_result(spec, build_id=binding.build_id, journey_id=key or selector,
                               actions=action_counts.get(key) if key else None, correct=correct)
        trial["concept_record_id"] = concept_id
        if key != selector:
            trial["selector"] = selector
        if previous:
            prior = _prior_result(previous, result["baseline"], image, key) if matched and key else None
            trial["comparison"] = compare_results(spec, candidate=trial, baseline=prior)
        result.update(build_id=binding.build_id, benchmark=trial)
    except Exception:
        # An unavailable advisory input cannot suppress the existing journey evidence.
        logging.getLogger(__name__).warning("APP_GENERATOR_BENCHMARK_UNAVAILABLE")
