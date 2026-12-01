"""Completed Factory events carry the exact validated app/workflow workspace."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from factory_app.workflows._shared.platform import build_lifecycle as hooks
from mozaiksai.core.artifacts.models import BuildRecordStatus, BuildRecordValidationStatus
from mozaiksai.core.session.build_binding import RunBuildBinding
from tests import test_studio_workflow_promotion as workspace


@pytest.fixture
def completed(monkeypatch, tmp_path):
    from mozaiksai.core import artifacts

    promotion = workspace.promotion.__wrapped__(monkeypatch, tmp_path)
    binding = RunBuildBinding(
        target_app_id="app_1", build_id="build_1", build_registry_id="appreg_1", phase="refinement",
    )
    context = {
        "app_id": "factory", "user_id": "demo-user", "chat_id": "chat_1", "execution_id": "exec_1",
        **binding.model_dump(), "journey_key": None, "journey_instance_id": None,
        "journey_position": None, "journey_total_steps": None,
        "registry_record": {"name": "Review desk", "current_build_run": {
            "build_id": binding.build_id, "artifact_version_id": promotion.app.id,
            "bundle_path": str(promotion.app_path),
        }},
    }
    root = tmp_path / "generated"
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(root))
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: promotion.store)
    return SimpleNamespace(source=promotion, binding=binding, context=context, root=root)


@pytest.mark.parametrize("lifecycle", [BuildRecordStatus.DRAFT, BuildRecordStatus.CURRENT])
def test_completed_snapshot_is_exact_immutable_and_idempotent(completed, monkeypatch, lifecycle):
    source = completed.source
    source.app.lifecycle_status = lifecycle
    original = (source.app_path.read_bytes(), source.workflow_path.read_bytes())
    records = (source.app.model_dump(), source.workflow.model_dump())

    result = asyncio.run(hooks.get_build_artifacts(context=completed.context))
    archive = Path(result["bundlePath"])
    data = archive.read_bytes()
    assert archive == completed.root / "apps/app_1/build_1/workspace_exports" / f"{hashlib.sha256(data).hexdigest()}.zip"
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        assert bundle.read("app/brand/logo.png") == workspace.LOGO
        assert bundle.read("workflows/Draft/agents.yaml")
        assert bundle.read("workflows/Review/orchestrator.yaml")
        assert "workflows/extended_orchestration/extension_registry.json" in bundle.namelist()
        assert not any(name.startswith("app/workflows/") for name in bundle.namelist())
    assert result["artifactVersionId"] == source.app.id
    assert result["exportDownloadUrl"].startswith(f"/api/studio/build/artifacts/{source.app.id}/download?")

    def unexpected_write(*args, **kwargs):
        raise AssertionError("Exact retry must reuse the immutable archive")

    monkeypatch.setattr(hooks.tempfile, "mkstemp", unexpected_write)
    assert asyncio.run(hooks.get_build_artifacts(context=completed.context)) == result
    assert original == (source.app_path.read_bytes(), source.workflow_path.read_bytes())
    assert records == (source.app.model_dump(), source.workflow.model_dump())
    assert list(archive.parent.iterdir()) == [archive]
    assert not (completed.root / "workspaces").exists()
    source.store.list_build_records.assert_not_awaited()
    assert source.store.updated_sessions == []
    assert source.registry.promote_calls == []


def test_completed_media_child_keeps_its_exact_parent_workflow_pin(completed):
    source = completed.source
    source.app.source_workflow = "AppMediaGenerator"
    source.app.source_chat_id = "media-chat"
    source.app.commit_metadata.source_workflow = "AppMediaGenerator"
    source.app.commit_metadata.source_chat_id = "media-chat"
    source.app.lifecycle_status = BuildRecordStatus.DRAFT
    result = asyncio.run(hooks.get_build_artifacts(context=completed.context))
    with zipfile.ZipFile(result["bundlePath"]) as archive:
        assert archive.read("workflows/Draft/agents.yaml")
        assert archive.read("app/brand/logo.png") == workspace.LOGO
    assert source.app.canonical_inputs_version["workflow_bundle"] == source.workflow.id


@pytest.mark.parametrize("fault", [
    "app_validation", "app_lifecycle", "app_owner", "app_producer", "app_sha", "phase", "build",
    "pin_missing", "pin_owner", "pin_sha", "pin_registry", "pin_lifecycle", "pin_producer",
])
def test_invalid_completed_pair_never_publishes_or_falls_back_to_raw_app(completed, fault):
    source = completed.source
    if fault == "app_validation":
        source.app.validation_status = BuildRecordValidationStatus.FAILED
    elif fault == "app_lifecycle":
        source.app.lifecycle_status = BuildRecordStatus.SUPERSEDED
    elif fault == "app_owner":
        source.app.commit_metadata.author_user_id = "foreign"
    elif fault == "app_producer":
        source.app.commit_metadata.source_workflow = "Foreign"
    elif fault == "app_sha":
        source.app.files_manifest[0].sha256 = "0" * 64
    elif fault in {"phase", "build"}:
        completed.context["phase" if fault == "phase" else "build_id"] = "genesis" if fault == "phase" else "other-build"
        if fault == "build":
            completed.context["registry_record"]["current_build_run"]["build_id"] = "other-build"
    elif fault == "pin_missing":
        source.app.canonical_inputs_version["workflow_bundle"] = "missing"
    elif fault == "pin_owner":
        source.workflow.commit_metadata.author_user_id = "foreign"
    elif fault == "pin_sha":
        source.workflow.files_manifest[0].sha256 = "0" * 64
    elif fault == "pin_registry":
        source.workflow.commit_metadata.metadata["build_registry_id"] = "foreign"
    elif fault == "pin_lifecycle":
        source.workflow.lifecycle_status = BuildRecordStatus.ARCHIVED
    else:
        source.workflow.commit_metadata.source_workflow = "Foreign"
    with pytest.raises(ValueError):
        asyncio.run(hooks.get_build_artifacts(context=completed.context))
    assert not completed.root.exists()
    source.store.list_build_records.assert_not_awaited()
    assert source.registry.promote_calls == []


def test_completion_event_uses_derived_archive_and_review_state_only(completed, monkeypatch):
    registry = AsyncMock()
    registry.update_build_status.return_value = {"success": True}
    events = AsyncMock(return_value="completion_1")
    monkeypatch.setattr(hooks, "_resolve_build_event_context", AsyncMock(return_value=completed.context))
    monkeypatch.setattr(hooks, "_app_registry_service", lambda: registry)
    monkeypatch.setattr(hooks, "_should_emit_build_completed", lambda **kwargs: True)
    monkeypatch.setattr(hooks, "upsert_outbox_event", events)
    monkeypatch.setattr(hooks, "_spawn_delivery", lambda **kwargs: None)
    monkeypatch.setattr(hooks, "_emit_telemetry", lambda **kwargs: None)

    for _ in range(2):
        assert asyncio.run(hooks.emit_build_completed(app_id="factory", workflow_name="AppMediaGenerator")) == "completion_1"
    payloads = [call.kwargs["payload"] for call in events.call_args_list]
    assert payloads[0]["artifacts"] == payloads[1]["artifacts"]
    assert payloads[0]["idempotencyKey"] == payloads[1]["idempotencyKey"]
    assert Path(payloads[0]["artifacts"]["bundlePath"]).is_file()
    assert payloads[0]["artifacts"]["bundlePath"] != str(completed.source.app_path)
    assert payloads[0]["status"] == "completed"
    for call in registry.update_build_status.call_args_list:
        assert call.kwargs["status"] == "review"
        assert call.kwargs["expected_build_id"] == completed.binding.build_id
        assert call.kwargs["expected_artifact_version_id"] == completed.source.app.id
    assert completed.source.registry.promote_calls == []


def test_artifact_replacement_during_staging_blocks_completion_event(completed, monkeypatch):
    registry = AsyncMock()
    registry.update_build_status.return_value = {"success": False}
    events = AsyncMock()
    monkeypatch.setattr(hooks, "_resolve_build_event_context", AsyncMock(return_value=completed.context))
    monkeypatch.setattr(hooks, "_app_registry_service", lambda: registry)
    monkeypatch.setattr(hooks, "_should_emit_build_completed", lambda **kwargs: True)
    monkeypatch.setattr(hooks, "upsert_outbox_event", events)
    with pytest.raises(ValueError, match="disappeared"):
        asyncio.run(hooks.emit_build_completed(app_id="factory", workflow_name="AppMediaGenerator"))
    events.assert_not_awaited()
    assert registry.update_build_status.call_args.kwargs["expected_artifact_version_id"] == completed.source.app.id


def test_tampered_content_address_is_preserved_and_denied(completed):
    archive = Path(asyncio.run(hooks.get_build_artifacts(context=completed.context))["bundlePath"])
    archive.write_bytes(b"existing canary")
    with pytest.raises(ValueError, match="content address"):
        asyncio.run(hooks.get_build_artifacts(context=completed.context))
    assert archive.read_bytes() == b"existing canary"
    assert list(archive.parent.iterdir()) == [archive]


def test_staging_never_writes_into_active_app(completed, monkeypatch, tmp_path):
    from mozaiksai.core.workflow import paths

    active = tmp_path / "active-app"
    monkeypatch.setattr(paths, "resolve_active_app_root", lambda: active)
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(active / "generated"))
    with pytest.raises(ValueError, match="outside the active app"):
        asyncio.run(hooks.get_build_artifacts(context=completed.context))
    assert not active.exists()


@pytest.mark.parametrize("placement", ["root", "ancestor", "descendant"])
def test_staging_rejects_junctions_before_touching_external_directory(completed, monkeypatch, tmp_path, placement):
    if os.name != "nt":
        pytest.skip("Windows junction containment")
    external = tmp_path / "external"
    external.mkdir()
    (external / "canary.txt").write_bytes(b"preserve")
    junction = tmp_path / "junction"
    if placement == "root":
        root = junction
    elif placement == "ancestor":
        root = junction / "generated"
    else:
        root = completed.root
        junction = root / "apps/app_1"
    junction.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(external)], check=True, capture_output=True)
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(root))
    try:
        with pytest.raises(ValueError, match="link or reparse"):
            asyncio.run(hooks.get_build_artifacts(context=completed.context))
        assert {path.name for path in external.iterdir()} == {"canary.txt"}
        assert (external / "canary.txt").read_bytes() == b"preserve"
    finally:
        # Unlink this exact junction only; never recurse through its target.
        junction.rmdir()


def test_failed_atomic_publication_removes_only_own_tempfile(completed, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("link publication unavailable")

    monkeypatch.setattr(hooks.os, "link", unavailable)
    with pytest.raises(OSError, match="publication unavailable"):
        asyncio.run(hooks.get_build_artifacts(context=completed.context))
    assert not list(completed.root.rglob("*.zip"))

