"""Promotion installs one exact app/workflow pair as a standalone workspace."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests import test_studio_artifact_restore as restore
from tests import test_workflow_bundle_context_topology as pack
from tests.test_agentgenerator_generate_and_download_collection import _minimal_workflow_files

LOGO = b"\x89PNG\r\n\x1a\n\x00exact-binary-asset"


def _rewrite_archive(record, path, changes):
    with zipfile.ZipFile(path) as archive:
        files = {entry.filename: archive.read(entry) for entry in archive.infolist()}
    files.update(changes)
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    pack.refresh_manifest(record, path)


@pytest.fixture
def promotion(monkeypatch, tmp_path):
    workflow, workflow_path = pack.workflow_record.__wrapped__(tmp_path)
    workflow.app_id = "app_1"
    workflow.commit_metadata.author_user_id = "demo-user"
    workflow.commit_metadata.source_workflow = workflow.source_workflow
    workflow.commit_metadata.source_chat_id = workflow.source_chat_id
    workflow.commit_metadata.metadata.update(
        build_registry_id="appreg_1", target_app_id="app_1", build_id="prior-build", phase="genesis",
    )
    _rewrite_archive(workflow, workflow_path, {
        f"{name}/{file['filename']}": file["content"]
        for name in ("Draft", "Review") for file in _minimal_workflow_files(name)
    })
    _rewrite_archive(workflow, workflow_path, {"Draft/tools/credentials.py": "# Source code; no credential values.\n"})
    app_path = tmp_path / "app.zip"
    restore._write_bundle_zip(app_path, {
        "GeneratedApp/app.json": json.dumps({"appId": "app_1", "appName": "Review desk"}),
        "GeneratedApp/ui/index.js": "export function register() {}\n",
        "GeneratedApp/brand/logo.png": LOGO,
        "GeneratedApp/brand/vault-logo.png": LOGO,
        "GeneratedApp/.env.example": "# Names only\nAUTH_ENABLED=false\n",
        "GeneratedApp/.env.staging.example": "# Configure the host environment.\n",
        "GeneratedApp/.env.production.example": "# Configure the host environment.\n",
    })
    app = restore._version(artifact_version_id="app-promoted", zip_path=app_path)
    app.commit_metadata.author_user_id = "demo-user"
    app.canonical_inputs_version["workflow_bundle"] = workflow.id
    store = restore._PromoteStore(app)
    original_get = store.get_build_record

    async def get_record(*, app_id, build_record_id):
        if build_record_id == workflow.id:
            return workflow
        return await original_get(app_id=app_id, build_record_id=build_record_id)

    store.get_build_record = AsyncMock(side_effect=get_record)
    store.list_build_records = AsyncMock(side_effect=AssertionError("Promotion must not query latest workflows"))
    studio, client = restore._promote_client(monkeypatch, tmp_path / "factory", store)
    target = tmp_path / "workspaces/app_1/app-promoted"
    return SimpleNamespace(app=app, app_path=app_path, workflow=workflow, workflow_path=workflow_path,
        store=store, studio=studio, client=client, target=target, registry=studio._get_app_registry_service())


def _promote(promotion):
    return promotion.client.post(f"/api/studio/build/artifacts/{promotion.app.id}/promote?build_registry_id=appreg_1")


@pytest.mark.parametrize("lifecycle", ["draft", "current", "superseded", "stale"])
def test_promotion_loads_exact_historical_workflows_and_preserves_binary(promotion, monkeypatch, lifecycle):
    from mozaiksai.core.artifacts.models import BuildRecordStatus
    from mozaiksai.core.workflow.pack.config import load_global_pack_graph
    from mozaiksai.core.workflow.workflow_manager import UnifiedWorkflowManager

    promotion.workflow.lifecycle_status = BuildRecordStatus(lifecycle)
    original_app = promotion.app_path.read_bytes()
    original_pack = promotion.workflow_path.read_bytes()
    response = _promote(promotion)
    assert response.status_code == 200, response.text
    target = promotion.target
    assert response.json()["app_registry"]["app"]["bundle_path"] == str(target)
    assert (target / "app/brand/logo.png").read_bytes() == LOGO
    assert (target / "app/brand/vault-logo.png").read_bytes() == LOGO
    assert (target / "workflows/Draft/orchestrator.yaml").is_file()
    assert (target / "workflows/Review/agents.yaml").is_file()
    assert (target / "workflows/Draft/tools/credentials.py").is_file()
    assert (target / ".env.example").read_text() == "# Names only\nAUTH_ENABLED=false\n"
    assert not (target / "app/workflows").exists()
    graph = load_global_pack_graph(workflows_root=target / "workflows")
    assert {workflow.id for workflow in graph.workflows} == {"Draft", "Review"}
    monkeypatch.setattr(UnifiedWorkflowManager, "_instance", None)
    manager = UnifiedWorkflowManager(workflows_base_path=str(target / "workflows"))
    for name in ("Draft", "Review"):
        loaded = manager.get_workflow_info(name)
        assert loaded["status"] == "loaded", loaded["error"]
    assert promotion.app_path.read_bytes() == original_app
    assert promotion.workflow_path.read_bytes() == original_pack
    promotion.store.list_build_records.assert_not_awaited()


@pytest.mark.parametrize("fault", [
    "owner", "app_owner", "registry", "target", "missing", "id", "sha", "producer", "chat",
    "archived", "deleted", "failed", "binding", "unsafe", "overlap", "nested_workflows", "app_identity", "secret", "raw_env", "symlink",
])
def test_bad_pair_fails_before_any_target_or_registry_mutation(promotion, fault):
    from mozaiksai.core.artifacts.models import BuildRecordStatus, BuildRecordValidationStatus

    workflow = promotion.workflow
    if fault == "owner":
        workflow.commit_metadata.author_user_id = "foreign"
    elif fault == "app_owner":
        promotion.app.commit_metadata.author_user_id = "foreign"
    elif fault == "registry":
        workflow.commit_metadata.metadata["build_registry_id"] = "foreign"
    elif fault == "target":
        workflow.commit_metadata.metadata["target_app_id"] = "foreign"
    elif fault == "missing":
        promotion.app.canonical_inputs_version["workflow_bundle"] = "missing"
    elif fault == "id":
        workflow.id = "different-id"
    elif fault == "sha":
        workflow.files_manifest[0].sha256 = "0" * 64
    elif fault == "producer":
        workflow.source_workflow = "AnotherWorkflow"
    elif fault == "chat":
        workflow.commit_metadata.source_chat_id = "different-chat"
    elif fault in {"archived", "deleted"}:
        workflow.lifecycle_status = BuildRecordStatus(fault)
    elif fault == "failed":
        workflow.validation_status = BuildRecordValidationStatus.FAILED
    elif fault == "binding":
        workflow.commit_metadata.metadata.pop("build_id")
    elif fault == "unsafe":
        _rewrite_archive(workflow, promotion.workflow_path, {"Draft/../escape": "bad"})
    elif fault == "overlap":
        _rewrite_archive(promotion.app, promotion.app_path, {"GeneratedApp/workflows/Draft/agents.yaml": "wrong version"})
    elif fault == "nested_workflows":
        _rewrite_archive(promotion.app, promotion.app_path, {"GeneratedApp/app/workflows/Other/agents.yaml": "wrong root"})
    elif fault == "app_identity":
        _rewrite_archive(promotion.app, promotion.app_path, {"GeneratedApp/app.json": '{"appId":"foreign"}'})
    elif fault == "secret":
        _rewrite_archive(promotion.app, promotion.app_path, {"GeneratedApp/security/secrets.yaml": "api_key: raw-value"})
    elif fault == "raw_env":
        _rewrite_archive(promotion.app, promotion.app_path, {"GeneratedApp/.env": "PRIVATE_KEY=not-for-export"})
    else:
        with zipfile.ZipFile(promotion.workflow_path, "a") as archive:
            entry = zipfile.ZipInfo("Draft/tools/link.py")
            entry.create_system = 3
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(entry, "outside")
        pack.refresh_manifest(workflow, promotion.workflow_path)
    response = _promote(promotion)
    assert response.status_code in {400, 409, 422}, response.text
    assert not promotion.target.parent.parent.exists()
    assert promotion.registry.promote_calls == []
    assert promotion.store.updated_sessions == []
    promotion.store.list_build_records.assert_not_awaited()


@pytest.mark.parametrize("extra", ["workflows/Old/orchestrator.yaml", "app/old.txt", "workflows/Empty/"])
def test_existing_target_cannot_mix_other_files_or_empty_workflow_roots(promotion, extra):
    path = promotion.target / extra
    if extra.endswith("/"):
        path.mkdir(parents=True)
    else:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"preserve")
    response = _promote(promotion)
    assert response.status_code == 409, response.text
    assert not (promotion.target / "app/app.json").exists()
    assert not (promotion.target / "workflows/Draft").exists()
    assert path.is_dir() if extra.endswith("/") else path.read_bytes() == b"preserve"
    assert promotion.registry.promote_calls == []


def test_existing_exact_target_can_retry_without_rewriting(promotion, monkeypatch):
    from pathlib import Path

    assert _promote(promotion).status_code == 200
    promotion.registry.app["lifecycle_state"] = "review"
    monkeypatch.setattr(Path, "write_bytes", lambda *_: pytest.fail("Exact retry must not rewrite files"))
    assert _promote(promotion).status_code == 200


def test_strict_restore_rejects_planned_file_directory_conflict_before_mkdir(promotion, tmp_path):
    from fastapi import HTTPException

    archive = tmp_path / "conflict.zip"
    restore._write_bundle_zip(archive, {"app/ui/index.js": "one", "app/ui/index.js/child.jsx": "two"})
    with pytest.raises(HTTPException, match="file/directory path conflict"):
        promotion.studio._restore_bundle_to_target(
            bundle_bytes=archive.read_bytes(), target_dir=promotion.target, workspace_layout=True, exact_workspace=True,
        )
    assert not promotion.target.parent.parent.exists()


def test_canonical_declaratives_are_not_secret_values_because_of_entity_names(promotion, tmp_path):
    archive = tmp_path / "source-contracts.zip"
    entries = {
        "workflows/SecretReview/orchestrator.yaml": "workflow_name: SecretReview\n",
        "workflows/SecretReview/agents.yaml": "agents: []\n",
        "app/modules/credentials/module.yaml": "module:\n  id: credentials\nactions: []\n",
        "app/ui/pages/credentials.yaml": "page_type: static\n",
    }
    restore._write_bundle_zip(archive, entries)
    promotion.studio._restore_bundle_to_target(
        bundle_bytes=archive.read_bytes(), target_dir=promotion.target, workspace_layout=True, exact_workspace=True,
    )
    for name, content in entries.items():
        assert (promotion.target / name).read_text() == content


@pytest.mark.parametrize("name", [".env", ".env.not-an-example", "app/brand/private.key", "workflows/Draft/tools/private.pem"])
def test_raw_secret_paths_are_not_admitted_as_registered_declaratives(promotion, tmp_path, name):
    from fastapi import HTTPException

    archive = tmp_path / "raw-secret.zip"
    restore._write_bundle_zip(archive, {name: "must not be exported"})
    with pytest.raises(HTTPException):
        promotion.studio._restore_bundle_to_target(
            bundle_bytes=archive.read_bytes(), target_dir=promotion.target, workspace_layout=True, exact_workspace=True,
        )
    assert not promotion.target.parent.parent.exists()


def test_promotion_uses_both_verified_snapshots_before_target_writes(promotion, monkeypatch):
    from factory_app.workflows._shared import workflow_integration

    read = workflow_integration.read_verified_workflow_archive
    read_count = 0

    def read_once(record):
        nonlocal read_count
        read_count += 1
        return read(record)

    monkeypatch.setattr(workflow_integration, "read_verified_workflow_archive", read_once)
    write = promotion.studio._restore_bundle_to_target

    def change_sources_after_preflight(**kwargs):
        assert read_count == 1
        promotion.workflow_path.write_bytes(b"changed after verification")
        promotion.app_path.write_bytes(b"changed after verification")
        return write(**kwargs)

    monkeypatch.setattr(promotion.studio, "_restore_bundle_to_target", change_sources_after_preflight)
    response = _promote(promotion)
    assert response.status_code == 200, response.text
    assert read_count == 1
    assert (promotion.target / "app/brand/logo.png").read_bytes() == LOGO
    assert (promotion.target / "workflows/Draft/orchestrator.yaml").is_file()


@pytest.mark.parametrize("embedded", [False, True])
def test_approved_empty_generated_partition_preserves_app_owned_workflows(promotion, embedded):
    promotion.workflow.files_manifest = []
    promotion.workflow.commit_metadata.metadata.update(
        workflow_registry=None, workflow_registry_sha256=None,
        workflow_integration_metadata={"workflows": [], "primary_workflow": None},
        workflow_plan_review={"status": "approved"},
    )
    if embedded:
        _rewrite_archive(promotion.app, promotion.app_path, {
            f"GeneratedApp/workflows/Other/{file['filename']}": file["content"]
            for file in _minimal_workflow_files("Other")
        })
    response = _promote(promotion)
    assert response.status_code == 200, response.text
    assert (promotion.target / "app/brand/logo.png").read_bytes() == LOGO
    if embedded:
        assert (promotion.target / "workflows/Other/orchestrator.yaml").is_file()
    else:
        assert not (promotion.target / "workflows").exists()


def test_nonoverlapping_verified_app_workflow_remains_beside_pinned_generated_pack(promotion):
    _rewrite_archive(promotion.app, promotion.app_path, {
        f"GeneratedApp/workflows/Inbox/{file['filename']}": file["content"]
        for file in _minimal_workflow_files("Inbox")
    })
    response = _promote(promotion)
    assert response.status_code == 200, response.text
    for name in ("Inbox", "Draft", "Review"):
        assert (promotion.target / f"workflows/{name}/orchestrator.yaml").is_file()
    assert not (promotion.target / "app/workflows").exists()
@pytest.mark.skipif(os.name != "nt", reason="Windows junction behavior")
def test_promotion_refuses_a_target_junction_before_reading_or_writing(promotion, tmp_path):
    external = tmp_path / "outside"
    external.mkdir()
    marker = external / "owned.txt"
    marker.write_bytes(b"outside must remain unchanged")
    promotion.target.parent.mkdir(parents=True)
    result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(promotion.target), str(external)],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        pytest.skip("Junction creation is unavailable")
    try:
        response = _promote(promotion)
        assert response.status_code == 409, response.text
        assert marker.read_bytes() == b"outside must remain unchanged"
        assert list(external.iterdir()) == [marker]
        assert promotion.registry.promote_calls == []
    finally:
        promotion.target.rmdir()


def test_promotion_refuses_existing_target_symlink(promotion, tmp_path):
    external = tmp_path / "outside"
    external.mkdir()
    promotion.target.parent.mkdir(parents=True)
    try:
        promotion.target.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation is unavailable")
    try:
        response = _promote(promotion)
        assert response.status_code == 409, response.text
        assert list(external.iterdir()) == []
        assert promotion.registry.promote_calls == []
    finally:
        promotion.target.unlink()
