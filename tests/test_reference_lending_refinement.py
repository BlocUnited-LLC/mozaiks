"""Provider-free review evidence tests. Neither generate an app nor grant a live run."""
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock, Mock

import pytest

from mozaiksai.control_plane.contracts import build_acceptance_evidence
from mozaiksai.core.artifacts.models import BuildRecord, canonical_bundle_archive_path
from mozaiksai.core.runtime.app.provenance import (
    AppProvenanceRuntime,
    build_default_app_provenance,
    dump_app_provenance_yaml,
)
from mozaiksai.core.semantics.archive import ArchiveEntry, build_deterministic_archive
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.source_revision import runtime_requirement
from scripts.reference_lending.fixture import APP_ID, build_fixture
from scripts.reference_lending.refinement import (
    NEW_HEADING,
    Selection,
    verify_copy_edit,
    verify_member_reload,
    verify_workbench_request,
)

PAGE = "ui/pages/custom/library.jsx"
LABEL = "Tool library"
REV = "a" * 40
IMAGE = "sha256:" + "b" * 64
ROOT = "av_" + "1" * 24


@pytest.fixture
def files():
    provenance = build_default_app_provenance().model_copy(
        update={"runtime": AppProvenanceRuntime(source="pinned", revision=REV)}
    )
    return {
        **build_fixture(),
        "provenance.yaml": dump_app_provenance_yaml(provenance),
        "requirements.txt": runtime_requirement(REV) + "\n",
    }


def selection(files, *, edited=False):
    name = "av_" + "2" * 24 if edited else ROOT
    binding = RunBuildBinding(
        phase="refinement" if edited else "genesis", build_id="build_" + name,
        build_registry_id="registry", target_app_id=APP_ID,
    )
    if edited:
        files = {**files, PAGE: files[PAGE].replace(LABEL, NEW_HEADING)}
    archive = build_deterministic_archive(
        ArchiveEntry(path=f"{name}/{path}", content=value.encode()) for path, value in files.items()
    )
    record = BuildRecord(
        id=name, app_id=APP_ID, build_family="app_bundle", build_key="app_bundle",
        lineage_root_id=ROOT, version_number=2 if edited else 1,
        parent_build_record_id=ROOT if edited else None,
        lifecycle_status="current", validation_status="passed", app_validation_status="passed",
        files_manifest=[{"path": canonical_bundle_archive_path(name), "sha256": sha256(archive).hexdigest(),
                         "content_type": "application/zip"}],
        commit_metadata={"author_user_id": "owner", "metadata": {
            **binding.model_dump(), "bundle_name": name, "app_bundle_acceptance": {"passed": True},
            "runtime_revision": {"status": "pinned", "revision": REV, "validator_image_id": IMAGE}, "applied_paths": [PAGE],
        }},
    )
    record.commit_metadata.metadata["acceptance"] = build_acceptance_evidence(
        record, accepted_by="owner", accepted_at=record.created_at.isoformat(), transition="studio_accept",
    )
    return Selection(binding, name, record, archive)


def verify(before, after):
    verify_copy_edit(before, after, owner="owner", runtime=REV, image_id=IMAGE, path=PAGE, old_heading=LABEL)


def test_only_the_heading_changed_in_a_newly_accepted_child(files):
    verify(selection(files), selection(files, edited=True))


@pytest.mark.parametrize("field,value", [
    ("app_id", "peer"), ("parent_build_record_id", "peer"), ("lineage_root_id", "peer"),
    ("lifecycle_status", "draft"), ("version_number", 1), ("app_validation_status", "pending"),
    ("canonical_inputs_version", {"theme": "replacement"}),
])
def test_wrong_build_or_unaccepted_draft(files, field, value):
    child = selection(files, edited=True)
    setattr(child.record, field, value)
    with pytest.raises(ValueError):
        verify(selection(files), child)


@pytest.mark.parametrize("field,value", [
    ("build_registry_id", "other"), ("build_id", "build_" + ROOT), ("runtime_revision", None),
    ("runtime_revision", {"status": "pinned", "revision": REV, "validator_image_id": "wrong"}),
    ("app_bundle_acceptance", None), ("acceptance", {}), ("applied_paths", [PAGE, "app.json"]), ("app_bundle_acceptance", {"passed": False}),
])
def test_invalid_or_missing_metadata(files, field, value):
    child = selection(files, edited=True)
    child.record.commit_metadata.metadata[field] = value
    with pytest.raises(ValueError):
        verify(selection(files), child)


def test_copied_approval_wrong_export_and_wrong_selection_are_rejected(files):
    before, after = selection(files), selection(files, edited=True)
    for invalid in (replace(after, download=before.download), replace(after, artifact_version_id="wrong")):
        with pytest.raises(ValueError):
            verify(before, invalid)
    after.record.commit_metadata.metadata["acceptance"] = before.record.commit_metadata.metadata["acceptance"]
    with pytest.raises(ValueError):
        verify(before, after)


@pytest.mark.parametrize("path", ["modules/borrowing/backend/repo.py", "data/contract.json", PAGE])
def test_rejects_other_changes_even_with_matching_zip_and_review_metadata(files, path):
    after = selection({**files, path: files[path] + "\n"}, edited=True)
    with pytest.raises(ValueError, match="heading"):
        verify(selection(files), after)


@pytest.mark.asyncio
async def test_same_loan_reload_and_heading_are_both_required(monkeypatch, tmp_path):
    from scripts.reference_lending import browser

    check = AsyncMock()
    monkeypatch.setattr(browser, "check_reload", check)
    page, wait = Mock(), AsyncMock()
    page.get_by_role.return_value.wait_for = wait
    row = {"requester_user_id": "member", "status": "approved", "borrow_request_id": "req", "updated_at": "v2"}
    args = dict(base="http://127.0.0.1:8000", member_id="member", screenshot=tmp_path / "after.png",
                approved_sha256=browser.row_sha256(row))
    with pytest.raises(ValueError):
        await verify_member_reload(page, approved={**row, "updated_at": "v3"}, **args)
    with pytest.raises(ValueError):
        await verify_member_reload(page, approved=row, **{**args, "member_id": "other-member"})
    check.assert_not_called()
    await verify_member_reload(page, approved=row, **args)
    check.assert_awaited_once_with(page, args["base"], "member", "member", row, args["screenshot"])
    page.get_by_role.assert_called_once_with("heading", name=NEW_HEADING, exact=True)
    wait.assert_awaited_once_with(state="visible", timeout=10_000)
    check.side_effect = ValueError("empty preview database")
    with pytest.raises(ValueError, match="empty preview"):
        await verify_member_reload(page, approved=row, **args)


@pytest.fixture
def intercepted(files):
    return dict(
        before=selection(files), owner="owner", runtime=REV, image_id=IMAGE, path=PAGE, old_heading=LABEL,
        studio_origin="http://127.0.0.1:8000", studio_app_id="mozaiks-factory",
        method="POST", url="http://127.0.0.1:8000/api/workflows/trigger",
        body={
            "app_id": "mozaiks-factory", "user_id": "owner", "build_registry_id": "registry",
            "trigger_source": "refinement", "context_variables": {},
            "trigger_payload": {
                "refinement_request": {
                    "artifact_kind": "app_bundle", "artifact_key": "app_bundle", "artifact_version_id": ROOT,
                    "source_surface": "app_workbench", "refinement_model": "openai",
                    "raw_user_request": 'Change only the visible heading on the selected page to '
                                        '"Neighbourhood tool library". Leave everything else unchanged.',
                },
                "coding_request": {"files": {PAGE: files[PAGE]}},
            },
        },
    )


def test_workbench_explicit_choice_or_independently_verified_default(intercepted):
    verify_workbench_request(**intercepted)
    del intercepted["body"]["trigger_payload"]["refinement_request"]["refinement_model"]
    for default in (None, "gemini"):
        with pytest.raises(ValueError):
            verify_workbench_request(**intercepted, verified_default=default)
    verify_workbench_request(**intercepted, verified_default="openai")


@pytest.mark.parametrize("location,change", [
    ("", {"method": "GET"}), ("", {"url": "http://127.0.0.1:8001/api/workflows/trigger"}),
    ("body", {"app_id": APP_ID}), ("body", {"user_id": "other"}), ("body", {"build_registry_id": "other"}),
    ("body", {"workflow_id": "AppGenerator"}), ("body", {"retry_failed": False}),
    ("body", {"context_variables": {"target_app_id": APP_ID}}),
    ("body.trigger_payload", {"harness_action": {"action_id": "run_recommended_workflow"}}),
    ("body.trigger_payload", {"coding_request": {}}),
    ("body.trigger_payload.coding_request", {"files": {PAGE: "different"}}),
    ("body.trigger_payload.coding_request.files", {"app.json": "{}"}),
    ("body.trigger_payload.refinement_request", {"artifact_version_id": "av_" + "2" * 24}),
    ("body.trigger_payload.refinement_request", {"raw_user_request": "Change all pages"}),
    ("body.trigger_payload.refinement_request", {"refinement_model": "gemini"}),
    ("body.trigger_payload.refinement_request", {"extra": {}}),
])
def test_workbench_rejects_changed_scope_routing_or_identity(intercepted, location, change):
    target = intercepted
    for key in filter(None, location.split(".")):
        target = target[key]
    target.update(change)
    with pytest.raises(ValueError):
        verify_workbench_request(**intercepted, verified_default="openai")


def test_workbench_requires_the_current_accepted_parent(intercepted):
    intercepted["before"].record.lifecycle_status = "draft"
    with pytest.raises(ValueError, match="owner-approved"):
        verify_workbench_request(**intercepted)


@pytest.mark.asyncio
async def test_studio_export_refuses_child_without_recorded_runtime_even_if_zip_pinned(files):
    from fastapi import HTTPException

    from mozaiksai.hosts.studio import _app_bundle_download

    child = selection(files, edited=True)
    child.verified_files("owner", REV, IMAGE)
    del child.record.commit_metadata.metadata["runtime_revision"]
    with pytest.raises(HTTPException) as exc:
        await _app_bundle_download(child.record, target_app_id=APP_ID, artifact_version_id=child.artifact_version_id)
    assert exc.value.status_code == 409
    assert "RUNTIME_REVISION_UNKNOWN" in exc.value.detail
