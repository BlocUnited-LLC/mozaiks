"""AppGenerator's auto-tool. Feed trusted build and UI evidence into the same repair policy."""

import asyncio
import os
from typing import Any

from factory_app.workflows._shared.theme_background import read_theme_background_assets
from factory_app.workflows.AppGenerator.tools import app_validation as gate
from factory_app.workflows.AppGenerator.tools.build_diagnostics import build_failure_diagnostics
from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair
from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest
from mozaiksai.core.runtime.app.paths import APP_DATA_CONTRACT_PATH, APP_JOURNEY_CATALOG_PATH


def browser_checks_enabled() -> bool:
    return os.getenv("MOZAIKS_APP_BROWSER_CHECKS", "").strip().lower() in {"1", "true", "yes", "on"}


async def validate_studio_build(
    AppValidationRequest: dict[str, Any],
    agent_message: str | None = None,
    context_variables: Any | None = None,
) -> dict[str, Any]:
    result = await gate.validate_app_bundle_from_request(
        AppValidationRequest, agent_message=agent_message, context_variables=context_variables,
    )
    result = await finish_studio_validation(result, context_variables)
    # Report the auto-tool outcome separately from the failed gate evidence.
    # The gate has already assigned recovery or repair if this failure can progress.
    if result.get("status") == "failed" and gate._context_get(context_variables, "app_validation_ends_run") is False:
        return {**result, "status": "pending", "message": "Validation is waiting for an automatic correction."}
    return result


def _matches_snapshot(context: Any, digest: str | None) -> bool:
    try:
        return bool(digest) and artifact_snapshot_digest(context, gate._context_get(context, "generated_files")) == digest
    except (TypeError, ValueError):
        return False


async def verified_bundle_assets(context: Any, files: dict[str, str]) -> dict[str, bytes]:
    """Stage the same retained and captured bytes for browser checks and export."""
    assets: dict[str, bytes] = {}
    if gate.revision_baseline_required(context):
        assets, evidence = await gate.revision_asset_evidence(context, files)
        if evidence != gate._context_get(context, "revision_asset_evidence"):
            raise ValueError("revision source assets differ from accepted evidence")
    for path, data in (await read_theme_background_assets(context, files)).items():
        if (path in assets and assets[path] != data) or path in files:
            raise ValueError("The approved background conflicts with a source asset")
        assets[path] = data
    return assets


async def _observe_ui(
    context: Any, files: dict[str, str], image: str | None, acceptance: dict[str, Any],
) -> dict[str, Any]:
    digest = acceptance.get("snapshot_digest")
    if image and _matches_snapshot(context, digest):
        try:
            from factory_app.workflows.AppGenerator.tools.browser_validation import (
                check_generated_ui,
            )

            assets = await verified_bundle_assets(context, files)
            bundle: dict[str, str | bytes] = {**files, **assets}
            observation = await check_generated_ui(files=bundle, image_id=image, context_variables=context)
            if observation["status"] in {"passed", "not_applicable"} and _matches_snapshot(context, digest):
                try:
                    from factory_app.workflows.AppGenerator.tools.journey_validation import (
                        check_plan_controls,
                    )

                    # Evidence for MozaiksPay builds: every pricing and billing control answers.
                    async with asyncio.timeout(300):
                        plan_controls = await check_plan_controls(bundle, image, context)
                    if plan_controls["status"] != "not_applicable":
                        observation["plan_controls"] = plan_controls
                except Exception:
                    observation["plan_controls"] = {"status": "unverified"}
            if (observation["status"] in {"passed", "not_applicable"}
                    and (APP_JOURNEY_CATALOG_PATH in bundle or APP_DATA_CONTRACT_PATH in bundle)
                    and _matches_snapshot(context, digest)):
                try:
                    from factory_app.workflows.AppGenerator.tools.journey_validation import (
                        observe_journeys,
                    )

                    # Bound the complete cold run including preview startup. Advisory
                    # instrumentation must never turn a passing gate into a repair.
                    async with asyncio.timeout(900):
                        observation["journeys"] = await observe_journeys(bundle, image, context, acceptance)
                except Exception:
                    observation["journeys"] = {"status": "unverified"}
            if _matches_snapshot(context, digest):
                return {**observation, "snapshot_digest": digest, "image_id": image}
        except Exception:
            # Browser setup and teardown errors can contain host details. They
            # have no generated source owner and must never become repair text.
            pass
    return {"status": "unverified", "checks": 0, "message": "Browser verification unavailable or snapshot changed."}


async def verify_export_snapshot(context: Any, files: dict[str, str], acceptance: dict[str, Any]) -> None:
    """Export adds scaffolding and binds appId. Never reuse a receipt across snapshots."""
    if not browser_checks_enabled():
        return
    validation = gate._context_get(context, "app_validation_result", {})
    receipt = validation.get("generated_ui_browser") or {}
    digest = acceptance.get("snapshot_digest")
    if (
        validation.get("validation_status") != "passed"
        or receipt.get("status") not in {"passed", "not_applicable"}
        or receipt.get("snapshot_digest") == digest
    ):
        return
    validation["generated_ui_browser"] = await _observe_ui(context, files, validation.get("sandbox_image_id"), acceptance)
    gate._persist_validation_context(context_variables=context, result=validation)


async def finish_studio_validation(result: dict[str, Any], context: Any) -> dict[str, Any]:
    """Extend only a settled materialized validation. Preserve earlier gate failures verbatim."""
    acceptance = result.get("app_bundle_acceptance_result") or {}
    validation = result.get("app_validation_result") or {}
    if not acceptance.get("passed") or validation.get(gate.INFRASTRUCTURE_FAILURE):
        return result
    files = gate._context_get(context, "generated_files", {})
    digest = acceptance.get("snapshot_digest")
    if validation.get("validation_status") == "failed":
        if validation.get("parsed_errors") or not _matches_snapshot(context, digest):
            return result
        diagnostics = build_failure_diagnostics(validation, files)
        if not diagnostics:
            return result
    elif result.get("status") == "success" and browser_checks_enabled():
        gate._context_set(context, "integration_tests_passed", False)
        gate._context_set(context, "app_validation_status", "pending")
        image = validation.get("sandbox_image_id")
        browser = await _observe_ui(context, files, image, acceptance)
        validation["generated_ui_browser"] = browser
        if browser["status"] in {"passed", "not_applicable"}:
            gate._persist_validation_context(context_variables=context, result=validation)
            gate._context_set(context, "integration_tests_passed", True)
            return result
        path = browser.get("file") if browser["status"] == "failed" else None
        message = browser.get("message") or "Browser check did not complete."
        if not path or path not in files:
            validation[gate.INFRASTRUCTURE_FAILURE] = True
            diagnostics = [{"error": message}]
        else:
            diagnostics = [{"path": path, "error": f"{path}: {message}"}]
        validation.update(success=False, validation_status="failed", errors=[diagnostics[0]["error"]])
    else:
        return result

    repair = prepare_bundle_repair(
        {"passed": False, "diagnostics": diagnostics}, context,
        select_repairs=not validation.get(gate.INFRASTRUCTURE_FAILURE),
    )
    validation["bundle_repair"] = repair
    gate._persist_validation_context(context_variables=context, result=validation)
    integration = gate._context_get(context, "integration_test_result", {})
    gate._context_set(context, "integration_test_result", {**integration, "passed": False, "bundle_repair": repair})
    gate._context_set(context, "integration_tests_passed", False)
    gate._record_validation_outcome(context, files=files, acceptance=acceptance, validation=validation, passed=False)
    result.update(status="failed", integration_tests_passed=False, bundle_repair=repair)
    return result
