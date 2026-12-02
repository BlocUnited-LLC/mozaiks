from __future__ import annotations

import hashlib
import json
import stat
import zipfile
from unittest.mock import AsyncMock

import pytest

from factory_app.refinement_harness.tools._context_graph import load_context_graph_for_tool
from factory_app.workflows._shared import artifact_bundle
from factory_app.workflows._shared.workflow_integration import canonical_workflow_file_map
from mozaiksai.core.app_context.models import GraphNodeType
from mozaiksai.core.artifacts.models import BuildRecord


@pytest.fixture
def workflow_record(tmp_path):
    registry = {
        "version": 3,
        "workflows": [{"id": "Draft"}, {"id": "Review", "dependencies": ["Draft"]}],
        "workflow_sequences": [{"id": "publish", "steps": [{"workflows": ["Draft"]}, {"workflows": ["Review"]}]}],
        "artifact_dependency_graph": {"draft": [], "review": ["draft"]},
    }
    content = json.dumps(registry, sort_keys=True, indent=2) + "\n"
    archive_path = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for name in ("Draft", "Review"):
            archive.writestr(f"{name}/orchestrator.yaml", f"workflow_name: {name}\n")
            archive.writestr(f"{name}/agents.yaml", f"agents:\n  - name: {name}Agent\n")
        archive.writestr("extended_orchestration/extension_registry.json", content)
    raw = archive_path.read_bytes()
    record = BuildRecord(
        id="workflow-build-1", app_id="target-app", build_family="workflow_bundle", build_key="pack",
        version_number=1, lineage_root_id="workflow-build-1", source_workflow="AgentGenerator", source_chat_id="chat-1",
        canonical_inputs_version={"design_docs": "design-build-1"},
        files_manifest=[{"path": "pack/pack.zip", "sha256": hashlib.sha256(raw).hexdigest(),
                         "size_bytes": len(raw), "content_type": "application/zip"}],
        commit_metadata={"metadata": {
            "artifact_path": str(archive_path), "workflow_registry": registry,
            "workflow_registry_sha256": hashlib.sha256(content.encode()).hexdigest(),
            "workflow_integration_metadata": {"workflows": [
                {"workflow_name": name, "capability_id": name.lower()} for name in ("Draft", "Review")
            ]},
        }},
    )
    return record, archive_path


def refresh_manifest(record, archive_path):
    raw = archive_path.read_bytes()
    record.files_manifest[0].size_bytes = len(raw)
    record.files_manifest[0].sha256 = hashlib.sha256(raw).hexdigest()


def test_preview_mounts_the_same_verified_registry_as_context_indexing(workflow_record):
    record, _ = workflow_record
    files = {"app.json": "{}"}
    artifact_bundle.add_preview_workflow_files(files, record, record.commit_metadata.metadata["workflow_integration_metadata"])
    assert files["workflows/extended_orchestration/extension_registry.json"] == canonical_workflow_file_map(record)["workflows/extended_orchestration/extension_registry.json"]


@pytest.mark.asyncio
async def test_appgenerator_hydrates_registry_only_from_pinned_archive(workflow_record):
    from factory_app.workflows._shared.workflow_integration import (
        hydrate_workflow_integration_context_from_latest_artifact,
    )

    record, _ = workflow_record
    context = {"artifact_version_refs": {"workflow_bundle": record.id}, "run_build_binding": {
        "target_app_id": record.app_id, "build_registry_id": "registry_fixture", "build_id": "build_1", "phase": "genesis",
    }}
    store = AsyncMock()
    store.get_build_record.return_value = record
    result = await hydrate_workflow_integration_context_from_latest_artifact(context, artifact_store=store)
    assert result["status"] == "hydrated"
    assert context["workflow_registry"] == record.commit_metadata.metadata["workflow_registry"]
    assert context["workflow_registry_source_artifact_version_id"] == record.id
    store.list_build_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_verified_workflow_build_archive_reaches_context_graph(workflow_record):
    record, _ = workflow_record
    store = AsyncMock()
    store.get_build_record.return_value = record
    loaded = await load_context_graph_for_tool(context={
        "app_id": "studio-host", "target_app_id": record.app_id, "build_record_id": record.id,
        "build_family": "workflow_bundle", "build_key": "pack",
    }, artifact_store=store, require_verified=True)
    assert loaded["present"] is True
    assert loaded["provenance"]["verified"] is True
    assert loaded["provenance"]["bundle_digest"] == "sha256:" + record.files_manifest[0].sha256
    assert "workflows/extended_orchestration/extension_registry.json" in loaded["file_map"]
    graph = loaded["graph"]
    assert {node.label for node in graph.nodes if node.node_type == GraphNodeType.WORKFLOW} == {"Draft", "Review"}
    assert {node.label for node in graph.nodes if node.node_type == GraphNodeType.AGENT} == {"DraftAgent", "ReviewAgent"}
    assert any(edge.metadata.get("relationship") == "workflow_dependency" for edge in graph.edges)
    assert any(edge.metadata.get("relationship") == "workflow_sequence_member" for edge in graph.edges)
    assert all(edge.artifact_version_id == record.id for edge in graph.edges)
    store.get_build_record.assert_awaited_once_with(app_id=record.app_id, build_record_id=record.id)
    store.list_build_records.assert_not_awaited()


@pytest.mark.parametrize("path", [
    "../escape.py", "Undeclared/orchestrator.yaml", "Draft/../escape.py", "Draft/AGENTS.yaml",
    "extended_orchestration/other.json",
])
def test_workflow_mount_rejects_paths_outside_declared_contract(workflow_record, path):
    record, archive_path = workflow_record
    with zipfile.ZipFile(archive_path, "a") as archive:
        archive.writestr(path, "untrusted bytes")
    refresh_manifest(record, archive_path)
    with pytest.raises(ValueError):
        canonical_workflow_file_map(record)


def test_workflow_mount_rejects_symlink_and_archive_digest_change(workflow_record):
    record, archive_path = workflow_record
    with zipfile.ZipFile(archive_path, "a") as archive:
        link = zipfile.ZipInfo("Draft/link.py")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "../../escape.py")
    with pytest.raises(ValueError, match="digest"):
        canonical_workflow_file_map(record)
    refresh_manifest(record, archive_path)
    with pytest.raises(ValueError, match="workspace files"):
        canonical_workflow_file_map(record)


@pytest.mark.parametrize("damage", ["missing_digest", "wrong_digest", "different_document", "unknown_workflow", "missing_orchestrator"])
def test_workflow_mount_rejects_registry_or_catalog_mismatch(workflow_record, damage):
    record, archive_path = workflow_record
    metadata = record.commit_metadata.metadata
    if damage == "missing_digest":
        metadata.pop("workflow_registry_sha256")
    elif damage == "wrong_digest":
        metadata["workflow_registry_sha256"] = "a" * 64
    elif damage == "different_document":
        metadata["workflow_registry"]["pack_name"] = "different"
    elif damage == "unknown_workflow":
        metadata["workflow_registry"]["workflows"].append({"id": "Missing"})
    else:
        metadata["workflow_integration_metadata"]["workflows"].append({"workflow_name": "Missing", "capability_id": "missing"})
        metadata["workflow_registry"]["workflows"].append({"id": "Missing"})
    with pytest.raises(ValueError):
        canonical_workflow_file_map(record)


@pytest.mark.parametrize("limit", ["APP_BUNDLE_MAX_FILES", "APP_BUNDLE_MAX_FILE_BYTES", "APP_BUNDLE_MAX_TOTAL_BYTES"])
def test_workflow_mount_uses_existing_archive_resource_bounds(workflow_record, monkeypatch, limit):
    record, _ = workflow_record
    monkeypatch.setattr(artifact_bundle, limit, 1)
    with pytest.raises(ValueError):
        canonical_workflow_file_map(record)


def test_workflow_mount_keeps_binary_preview_assets_out_of_source_context(workflow_record):
    record, archive_path = workflow_record
    binary = b"\x89PNG\r\n\x1a\n\x00"
    with zipfile.ZipFile(archive_path, "a") as archive:
        archive.writestr("Draft/ui/preview.png", binary)
    refresh_manifest(record, archive_path)
    assert "workflows/Draft/ui/preview.png" not in canonical_workflow_file_map(record)
    assert canonical_workflow_file_map(record, include_binary=True)["workflows/Draft/ui/preview.png"] == binary
