import hashlib
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from mozaiksai import source_revision
from mozaiksai.core.artifacts import BuildRecord
from mozaiksai.core.runtime.app.provenance import (
    AppProvenanceRuntime,
    build_default_app_provenance,
    dump_app_provenance_yaml,
    set_app_provenance_runtime,
)
from mozaiksai.hosts import studio
from mozaiksai.source_revision import (
    RUNTIME_REFUSAL_MESSAGES,
    RUNTIME_REFUSAL_REASONS,
    runtime_requirement,
)

PINNED = "f" * 40


def _pinned_provenance(revision: str = PINNED) -> str:
    return set_app_provenance_runtime(
        dump_app_provenance_yaml(build_default_app_provenance(app_kind="generated", created_mode="factory")),
        AppProvenanceRuntime(revision=revision, source="pinned"),
    )


def _write_archive(archive, *, provenance_revision: str = PINNED) -> bytes:
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Notes/app.json", '{"appId":"notes"}')
        bundle.writestr("Notes/config/shell.json", "{}")
        bundle.writestr("Notes/provenance.yaml", _pinned_provenance(provenance_revision))
        bundle.writestr("Notes/requirements.txt", runtime_requirement(provenance_revision) + "\nhttpx\n")
    return archive.read_bytes()


@pytest.fixture
def selected_app(monkeypatch, tmp_path):
    archive = tmp_path / "Notes.zip"
    _write_archive(archive)
    content = archive.read_bytes()
    record = {
        "build_registry_id": "reg_notes", "app_id": "notes", "chat_app_id": "factory",
        "current_build_run": {"build_id": "build_1", "artifact_version_id": "version_1"},
    }
    version = BuildRecord(
        _id="version_1", app_id="notes", build_family="app_bundle", build_key="app_bundle",
        version_number=1, lineage_root_id="version_1", validation_status="passed", app_validation_status="passed",
        files_manifest=[{"path": "Notes/Notes.zip", "sha256": hashlib.sha256(content).hexdigest(),
                         "size_bytes": len(content), "content_type": "application/zip"}],
        commit_metadata={"metadata": {
            "target_app_id": "notes", "build_registry_id": "reg_notes", "build_id": "build_1", "phase": "genesis",
            "bundle_name": "Notes", "artifact_path": str(archive),
            "runtime_revision": {"status": "pinned", "revision": PINNED},
        }},
    )
    monkeypatch.setattr(studio, "_dashboard_host_scope", lambda principal: ("factory", principal))
    monkeypatch.setattr(studio.app.state, "list_studio_app_bindings", None, raising=False)
    monkeypatch.setattr(studio.app.state, "resolve_studio_dashboard_app_id", None, raising=False)

    async def get_app_record(*, app_id, owner_user_id):
        return {"app": record if (app_id, owner_user_id) == ("notes", "owner") else None}

    monkeypatch.setattr(studio, "_get_app_registry_service", lambda: SimpleNamespace(get_app_record=get_app_record))
    read = AsyncMock(return_value=version)
    monkeypatch.setattr(studio, "get_artifact_store", lambda: SimpleNamespace(get_build_record=read))
    return record, version, archive, read


@pytest.mark.asyncio
async def test_owner_downloads_exact_appgenerator_archive(selected_app):
    _, _, archive, read = selected_app
    result = await studio.get_dashboard_app_launch("notes", principal="owner")
    assert result == {"status": "ready", "artifact_version_id": "version_1", "filename": "notes-version_1.zip"}
    response = await studio.download_dashboard_app_bundle("notes", result["artifact_version_id"], principal="owner")
    assert response.headers["Content-Disposition"] == 'attachment; filename="notes-version_1.zip"'
    assert response.body == archive.read_bytes()
    with zipfile.ZipFile(io.BytesIO(response.body)) as bundle:
        assert bundle.read("Notes/app.json") == b'{"appId":"notes"}'
    read.assert_awaited_with(app_id="notes", build_record_id="version_1")


@pytest.mark.asyncio
async def test_launch_authorizes_metadata_and_rechecks_owner_on_download(selected_app):
    *_, read = selected_app
    for app_id, actor in [("notes", "second_owner"), ("other_app", "owner")]:
        with pytest.raises(HTTPException) as summary:
            await studio.get_dashboard_app_launch(app_id, principal=actor)
        with pytest.raises(HTTPException) as download:
            await studio.download_dashboard_app_bundle(app_id, "version_1", principal=actor)
        assert summary.value.status_code == download.value.status_code == 404
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_previous_artifact_is_unavailable_during_a_new_build(selected_app):
    record, _, _, read = selected_app
    record.update(artifact_version_id="version_1", current_build_run={"build_id": "new_run"})
    assert await studio.get_dashboard_app_launch("notes", principal="owner") == {"status": "no_build"}
    with pytest.raises(HTTPException) as download:
        await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert download.value.status_code == 409
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["registry", "run", "foreign_target", "import", "retired", "family"])
async def test_launch_rejects_noncurrent_or_unrelated_artifact(selected_app, changed):
    record, version, _, _ = selected_app
    if changed == "registry":
        record["build_registry_id"] = "other_registry"
    elif changed == "run":
        record["current_build_run"]["build_id"] = "later_build"
    elif changed == "foreign_target":
        version.commit_metadata.metadata["target_app_id"] = "other_app"
    elif changed == "import":
        version.commit_metadata.metadata["bundle_mode"] = "brownfield_genesis_import"
    elif changed == "retired":
        version.lifecycle_status = "archived"
    else:
        version.build_family = "workflow_bundle"
    with pytest.raises(HTTPException) as download:
        await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert download.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(("validation", "whole_app"), [("failed", "passed"), ("passed", "skipped")])
async def test_launch_requires_both_validations(selected_app, validation, whole_app):
    _, version, _, _ = selected_app
    version.validation_status = validation
    version.app_validation_status = whole_app
    assert await studio.get_dashboard_app_launch("notes", principal="owner") == {"status": "validation_required"}
    with pytest.raises(HTTPException) as download:
        await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert download.value.status_code == 409


@pytest.mark.asyncio
async def test_download_checks_displayed_version_and_exact_content(selected_app):
    _, _, archive, _ = selected_app
    with pytest.raises(HTTPException) as changed:
        await studio.download_dashboard_app_bundle("notes", "old_version", principal="owner")
    assert changed.value.status_code == 409
    archive.write_bytes(b"replaced")
    with pytest.raises(HTTPException) as corrupt:
        await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert corrupt.value.status_code == 409


@pytest.mark.asyncio
async def test_launch_exports_archives_above_the_default_review_read_limit(selected_app):
    _, version, archive, _ = selected_app
    with zipfile.ZipFile(archive, "a", compression=zipfile.ZIP_STORED) as bundle:
        for index in range(5):
            bundle.writestr(f"Notes/assets/image-{index}.png", bytes(6_500_000))
    entry = version.files_manifest[0]
    entry.size_bytes = archive.stat().st_size
    with archive.open("rb") as source:
        entry.sha256 = hashlib.file_digest(source, "sha256").hexdigest()
    assert 32_000_000 < entry.size_bytes < studio.APP_BUNDLE_MAX_TOTAL_BYTES
    assert (await studio.get_dashboard_app_launch("notes", principal="owner"))["status"] == "ready"
    response = await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert hashlib.sha256(response.body).hexdigest() == entry.sha256
    with pytest.raises(HTTPException) as ordinary_review:
        await studio._verified_app_bundle(version)
    assert ordinary_review.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["no_digest", "oversize", "no_content", "ambiguous_reference"])
async def test_launch_does_not_advertise_a_known_unexportable_archive(selected_app, defect):
    _, version, _, _ = selected_app
    if defect == "no_digest":
        version.files_manifest[0].sha256 = None
    elif defect == "oversize":
        version.files_manifest[0].size_bytes = studio.APP_BUNDLE_MAX_TOTAL_BYTES + 1
    elif defect == "no_content":
        del version.commit_metadata.metadata["artifact_path"]
    else:
        version.commit_metadata.metadata.update(content_digest="a" * 64, content_ref="other")
    with pytest.raises(HTTPException) as unavailable:
        await studio.get_dashboard_app_launch("notes", principal="owner")
    with pytest.raises(HTTPException) as download:
        await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert unavailable.value.status_code == download.value.status_code == 409


def _reseal(version, content: bytes) -> None:
    """Record the replaced archive's identity so only the runtime check can refuse it."""
    entry = version.files_manifest[0]
    entry.sha256, entry.size_bytes = hashlib.sha256(content).hexdigest(), len(content)


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [
    {"status": "refused", "code": "RUNTIME_REVISION_DIRTY", "detail": "uncommitted packaged changes: C:/src/x.py"},
    None,
])
async def test_unpinned_build_names_why_it_cannot_be_downloaded(selected_app, record):
    _, version, _, _ = selected_app
    if record is None:  # a build saved before runtime pinning
        del version.commit_metadata.metadata["runtime_revision"]
    else:
        version.commit_metadata.metadata["runtime_revision"] = record
    code = record["code"] if record else "RUNTIME_REVISION_UNKNOWN"
    # A build made before pinning says so, instead of advice about how Studio runs.
    message = RUNTIME_REFUSAL_MESSAGES[code] if record else RUNTIME_REFUSAL_REASONS["built_before_pinning"][1]
    launch = await studio.get_dashboard_app_launch("notes", principal="owner")
    assert launch == {
        "status": "runtime_unavailable", "artifact_version_id": "version_1", "filename": "notes-version_1.zip",
        "runtime": {"code": code, "message": message, "retryable": False},
    }
    with pytest.raises(HTTPException) as download:
        await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert download.value.status_code == 409
    assert download.value.detail == f"{message} ({code})"
    assert "C:/src" not in str(launch) and "C:/src" not in download.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("record,message", [
    ({"status": "refused", "code": "RUNTIME_REVISION_UNKNOWN", "detail": "no Git checkout", "reason": "no_revision_record"},
     RUNTIME_REFUSAL_REASONS["no_revision_record"][1]),
    ({"status": "refused", "code": "RUNTIME_REVISION_MISMATCH", "detail": "the app test image records no Mozaiks commit"},
     RUNTIME_REFUSAL_MESSAGES["RUNTIME_REVISION_MISMATCH"]),
    # An unknown reason for a code falls back to a plain UNKNOWN refusal, never a crash.
    ({"status": "refused", "code": "RUNTIME_REVISION_DIRTY", "detail": "x", "reason": "github_error"},
     RUNTIME_REFUSAL_MESSAGES["RUNTIME_REVISION_UNKNOWN"]),
])
async def test_recorded_refusal_reason_reaches_the_launch_page(selected_app, record, message):
    _, version, _, _ = selected_app
    version.commit_metadata.metadata["runtime_revision"] = record
    launch = await studio.get_dashboard_app_launch("notes", principal="owner")
    assert launch["status"] == "runtime_unavailable"
    assert launch["runtime"]["message"] == message


@pytest.mark.asyncio
async def test_unpublished_pin_can_be_checked_again(selected_app, monkeypatch):
    status = {"code": 404, "comparison": None}
    asked: list[str] = []
    now = [0.0]

    async def mainline_status(url, *, transport=None):
        assert url == f"https://api.github.com/repos/BlocUnited-LLC/mozaiks/compare/main...{PINNED}"
        asked.append(url)
        return status["code"], status["comparison"]

    monkeypatch.setattr(source_revision, "_mainline_status", mainline_status)
    monkeypatch.setattr(source_revision, "_clock", lambda: now[0])
    launch = await studio.get_dashboard_app_launch("notes", principal="owner")
    assert launch["status"] == "runtime_unavailable"
    assert launch["runtime"] == {
        "code": "RUNTIME_REVISION_UNPUBLISHED",
        "message": RUNTIME_REFUSAL_MESSAGES["RUNTIME_REVISION_UNPUBLISHED"], "retryable": True,
    }
    with pytest.raises(HTTPException) as download:
        await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert download.value.status_code == 409 and "(RUNTIME_REVISION_UNPUBLISHED)" in download.value.detail
    # Within a minute the refusal is repeated without asking GitHub again.
    assert len(asked) == 1
    # A commit GitHub serves only from a fork, or from a branch never merged, is still refused.
    status.update(code=200, comparison="diverged")
    now[0] = 61.0
    assert (await studio.get_dashboard_app_launch("notes", principal="owner"))["runtime"]["code"] == (
        "RUNTIME_REVISION_UNPUBLISHED"
    )
    status.update(code=200, comparison="behind")
    now[0] = 122.0
    assert (await studio.get_dashboard_app_launch("notes", principal="owner"))["status"] == "ready"
    assert len(asked) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["other_revision", "no_requirements_pin"])
async def test_download_requires_the_archive_to_install_the_recorded_revision(selected_app, defect):
    _, version, archive, _ = selected_app
    if defect == "other_revision":
        content = _write_archive(archive, provenance_revision="e" * 40)
    else:
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("Notes/app.json", '{"appId":"notes"}')
            bundle.writestr("Notes/provenance.yaml", _pinned_provenance())
            bundle.writestr("Notes/requirements.txt", "mozaiks==0.2.0\n")
        content = archive.read_bytes()
    _reseal(version, content)
    assert (await studio.get_dashboard_app_launch("notes", principal="owner"))["status"] == "ready"
    with pytest.raises(HTTPException) as download:
        await studio.download_dashboard_app_bundle("notes", "version_1", principal="owner")
    assert download.value.status_code == 409
    assert download.value.detail.endswith("(RUNTIME_REVISION_UNKNOWN)")
