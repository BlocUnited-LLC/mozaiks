"""Real Docker validation of the existing disposable Reading List fixture parent."""

import os
from pathlib import Path

from portable_pair import require, save_pair, write_pair

from factory_app.app.modules.app_registry.backend.service import AppRegistryService
from factory_app.workflows.AppGenerator.tools.app_validation import (
    run_app_bundle_acceptance_gate,
    validate_app_build,
)
from mozaiksai.core.session.build_binding import ExpectedBuildBaseline
from mozaiksai.core.validation.compilation_inputs import record_build_binding


async def validate_parent(files, context):
    # No model/provider settings are needed. The validator resolves its immutable local image.
    require(os.environ.get("MOZAIKS_APP_RUNTIME_IMAGE_ID", "").startswith("sha256:"))
    acceptance = await run_app_bundle_acceptance_gate(files=dict(files), context_variables=context)
    require(acceptance.get("passed") is True and acceptance.get("app_runtime_smoke", {}).get("passed") is True)
    build = await validate_app_build(files=dict(files), context_variables=context,
                                     validation_strategy="docker", start_dev_server=False,
                                     timeout_seconds=45)
    require(build.get("validation_status") == "passed" and build.get("validation_strategy") == "docker")
    for key, value in {
        "app_bundle_acceptance_result": acceptance,
        "app_bundle_acceptance_status": "passed",
        "app_validation_status": "passed",
        "app_validation_strategy_used": "docker",
        "app_validation_result": build,
    }.items():
        context.set(key, value)


async def stage_pair(parent, *, store, host, owner, root):
    binding = record_build_binding(parent)
    registry = AppRegistryService()
    scope = {"build_registry_id": binding.build_registry_id, "owner_user_id": owner}
    initialized = await registry.update_build_status(
        **scope, status="review", artifact_version_id=parent.id,
        current_build_run={"build_id": binding.build_id, "phase": binding.phase, "artifact_version_id": parent.id},
    )
    require(initialized["success"])
    child_binding = await registry.begin_refinement_run(
        **scope, app_id=host, workflow_name="AppReview",
        expected_baseline=ExpectedBuildBaseline(build_id=binding.build_id, artifact_version_id=parent.id),
    )
    pair = await save_pair(store=store, parent_id=parent.id, owner=owner, host=host,
                           child_binding=child_binding, output_root=root)
    child_id = pair["child"]["id"]
    updated = await registry.update_build_status(
        **scope, status="review", artifact_version_id=child_id, expected_build_id=child_binding.build_id,
        current_build_run={"build_id": child_binding.build_id, "phase": child_binding.phase,
                           "artifact_version_id": child_id},
    )
    require(updated["success"])
    readback = await registry.get_app_record(**scope)
    require(readback["app"]["current_build_run"]["artifact_version_id"] == child_id)
    write_pair(Path(root) / "reading-artifact-pair.json", pair)
