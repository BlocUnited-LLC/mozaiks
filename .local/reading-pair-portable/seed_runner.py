"""Real Docker validation of the existing disposable Reading List fixture parent."""

import os
from contextlib import contextmanager
from pathlib import Path

from portable_pair import require, save_pair, write_pair

from factory_app.app.modules.app_registry.backend.service import AppRegistryService
from factory_app.workflows.AppGenerator.tools.app_validation import (
    run_app_bundle_acceptance_gate,
    validate_app_build,
)
from mozaiksai.core.session.build_binding import ExpectedBuildBaseline
from mozaiksai.core.validation.compilation_inputs import record_build_binding

_REGISTRATION_PHASES = frozenset({
    "fixture_prepare", "parent_image", "parent_acceptance", "parent_build", "parent_save",
    "parent_preview_admission", "parent_chat_seed", "pair_parent_registry", "pair_binding",
    "pair_save", "pair_child_registry", "pair_handoff",
})


@contextmanager
def registration_phase(phase):
    require(phase in _REGISTRATION_PHASES)
    try:
        yield
    except Exception:
        print(f"reading_registration_failed={phase}", flush=True)
        raise


async def validate_parent(files, context):
    # No model/provider settings are needed. The validator resolves its immutable local image.
    with registration_phase("parent_image"):
        require(os.environ.get("MOZAIKS_APP_RUNTIME_IMAGE_ID", "").startswith("sha256:"))
    with registration_phase("parent_acceptance"):
        acceptance = await run_app_bundle_acceptance_gate(files=dict(files), context_variables=context)
        readiness = acceptance.get("validation_evidence") or {}
        known_gates = {"agent_backend", "app_runtime_load_worker", "app_runtime_smoke", "bundle_scan",
                       "functional_completeness", "module_implementation", "module_runtime_quality",
                       "module_wiring", "planned_completeness", "schema_quality", "workflow_integration"}
        for label in ("failed", "skipped"):
            for gate in sorted(set(readiness.get(label, [])) & known_gates):
                print(f"reading_parent_gate={label}:{gate}", flush=True)
        require(acceptance.get("passed") is True and acceptance.get("app_runtime_smoke", {}).get("passed") is True)
    with registration_phase("parent_build"):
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
    with registration_phase("pair_parent_registry"):
        binding = record_build_binding(parent)
        registry = AppRegistryService()
        scope = {"build_registry_id": binding.build_registry_id, "owner_user_id": owner}
        initialized = await registry.update_build_status(
            **scope, status="review", artifact_version_id=parent.id,
            current_build_run={"build_id": binding.build_id, "phase": binding.phase, "artifact_version_id": parent.id},
        )
        require(initialized["success"])
    with registration_phase("pair_binding"):
        child_binding = await registry.begin_refinement_run(
            **scope, app_id=host, workflow_name="AppReview",
            expected_baseline=ExpectedBuildBaseline(build_id=binding.build_id, artifact_version_id=parent.id),
        )
    with registration_phase("pair_save"):
        pair = await save_pair(store=store, parent_id=parent.id, owner=owner, host=host,
                               child_binding=child_binding, output_root=root)
    with registration_phase("pair_child_registry"):
        child_id = pair["child"]["id"]
        updated = await registry.update_build_status(
            **scope, status="review", artifact_version_id=child_id, expected_build_id=child_binding.build_id,
            current_build_run={"build_id": child_binding.build_id, "phase": child_binding.phase,
                               "artifact_version_id": child_id},
        )
        require(updated["success"])
        readback = await registry.get_app_record(**scope)
        require(readback["app"]["current_build_run"]["artifact_version_id"] == child_id)
    with registration_phase("pair_handoff"):
        write_pair(Path(root) / "reading-artifact-pair.json", pair)
