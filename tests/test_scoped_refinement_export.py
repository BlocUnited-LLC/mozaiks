"""Direct, selected-file Workbench edits use their own verified runtime at export."""

from __future__ import annotations

import io
import zipfile
from unittest.mock import Mock

import pytest

from factory_app.workflows.AppGenerator.tools import app_runtime_smoke, app_validation
from mozaiksai import source_revision
from mozaiksai.core.validation.generated_app import validate_generated_app_candidate
from tests import test_workspace_handler_refinement as refinement
from tests.test_app_acceptance_isolation import _observed_pass
from tests.test_studio_app_launch import _pinned_provenance

IMAGE = "sha256:" + "a" * 64
OTHER_IMAGE = "sha256:" + "b" * 64
REVISION = "f" * 40


@pytest.mark.parametrize("case", [
    "match", "image_label", "observer_image", "load_image", "build_image", "old_source",
    "older_pin", "missing_pin", "missing_image", "missing_build_image", "unverified_load", "e2b",
])
def test_workbench_edit_accept_and_download(monkeypatch, tmp_path, case):
    """Use the real Studio/harness path with scripted edits and contained-validator receipts."""
    strategy = "e2b" if case == "e2b" else "docker"
    monkeypatch.setenv("MOZAIKS_APP_VALIDATION_STRATEGY", strategy)
    monkeypatch.setenv("MOZAIKS_APP_RUNTIME_IMAGE_ID", IMAGE)
    inspect = Mock(return_value="e" * 40 if case == "image_label" else REVISION)
    monkeypatch.setattr(source_revision, "image_runtime_revision", inspect)

    page = refinement.PAGE
    baseline = refinement._baseline(app_id="app_1")
    pin = "d" * 40 if case == "older_pin" else REVISION
    if case != "missing_pin":
        baseline["provenance.yaml"] = _pinned_provenance(pin)
        baseline["requirements.txt"] = source_revision.runtime_requirement(pin) + "\n"
    monkeypatch.setattr(refinement, "_baseline", lambda **_: baseline)
    edited = baseline[page] + "\n// owner edit\n"
    flow = refinement._studio_flow(monkeypatch, tmp_path, outputs=[{page: edited}])
    parent = flow.store.records["parent"].commit_metadata.metadata
    parent["runtime_revision"] = {"status": "pinned", "revision": REVISION, "validator_image_id": OTHER_IMAGE}

    async def acceptance(*, files, **kwargs):
        assert files == {**baseline, page: edited}
        observed = baseline if case == "old_source" else files
        image = OTHER_IMAGE if case == "observer_image" else IMAGE
        smoke = app_runtime_smoke.apply_generated_acceptance_scope(_observed_pass(observed, image), observed, image)
        assert smoke["passed"] is True
        return {
            "status": "passed", "passed": True, "app_runtime_smoke": smoke,
            "app_runtime_load": {
                "worker_containment_verified": case != "unverified_load",
                "validator_image_id": OTHER_IMAGE if case == "load_image" else image,
                "source_content_sha256": smoke["source_content_sha256"],
            },
        }

    monkeypatch.setattr(app_validation, "run_app_bundle_acceptance_gate", acceptance)

    async def sandbox(**kwargs):
        assert kwargs["resolved_files"] == {**baseline, page: edited}
        assert kwargs["strategy"] == strategy
        if case == "missing_image":
            monkeypatch.delenv("MOZAIKS_APP_RUNTIME_IMAGE_ID")
        result = {
            "validation_strategy": strategy, "validation_status": "passed",
            "sandbox_provider": strategy, "sandbox_terminated": True,
        }
        if strategy == "docker" and case != "missing_build_image":
            result["sandbox_image_id"] = OTHER_IMAGE if case == "build_image" else IMAGE
        return result

    monkeypatch.setattr(app_validation, "_run_sandbox_validation", sandbox)
    flow.validate.side_effect = validate_generated_app_candidate
    response = flow.client.post("/api/workflows/trigger", json={
        "build_registry_id": "appreg_1", "trigger_source": "refinement",
        "trigger_payload": {
            "refinement_request": {
                "artifact_kind": "app_bundle", "artifact_key": "app_bundle", "artifact_version_id": "parent",
                "raw_user_request": "Update the board", "source_surface": "app_workbench",
            },
            "coding_request": {"files": {page: baseline[page]}},
        },
    })
    assert response.status_code == 200, response.text
    coding = response.json()["coding_worker"]
    assert coding["status"] == "validated", coding.get("error")
    child_id = coding["metadata"]["build_record_id"]
    accepted = flow.accept(child_id)
    assert accepted.status_code == 200, accepted.text
    download = flow.client.get(
        f"/api/studio/build/artifacts/{child_id}/download", params={"build_registry_id": "appreg_1"},
    )
    metadata = flow.store.records[child_id].commit_metadata.metadata
    if case in {"match", "e2b"}:
        assert download.status_code == 200, download.text
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            prefix = metadata["bundle_name"] + "/"
            assert {p.removeprefix(prefix): archive.read(p).decode() for p in archive.namelist()} == {
                **baseline, page: edited,
            }
        assert metadata["runtime_revision"] == {"status": "pinned", "revision": REVISION, "validator_image_id": IMAGE}
    else:
        assert download.status_code == 409
        code = "RUNTIME_REVISION_UNKNOWN" if case == "missing_pin" else "RUNTIME_REVISION_MISMATCH"
        assert code in download.json()["detail"]
        assert metadata["runtime_revision"]["status"] == "refused"
        assert metadata["runtime_revision"]["code"] == code
    if case in {"match", "e2b", "image_label"}:
        inspect.assert_called_once_with(IMAGE)
    assert parent["runtime_revision"]["validator_image_id"] == OTHER_IMAGE
    assert flow.store.current() == [child_id]
    flow.launch.assert_not_awaited()
    flow.provider.execute.assert_awaited_once()
    flow.validate.assert_awaited_once()
