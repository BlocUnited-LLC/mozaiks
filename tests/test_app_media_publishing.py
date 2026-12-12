"""Media publication preserves source bytes and fails closed at build ownership boundaries."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree

import pytest
import yaml

from factory_app.workflows._shared import media_draft
from factory_app.workflows._shared.artifact_bundle import read_artifact_bundle
from factory_app.workflows._shared.platform import current_build
from factory_app.workflows.AppMediaGenerator.tools import publish_app_media as publisher
from mozaiksai.core.artifacts.models import BuildRecord, resolve_canonical_bundle_entry
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge, _wrap_tool_with_context
from mozaiksai.core.workflow.context.authority import build_context_authority_policy
from mozaiksai.core.workflow.context.schema import load_context_variables_config


class _Context(dict):
    def set(self, key, value):
        self[key] = value


def _planned(asset_id, *, source="generated"):
    return {"asset_id": asset_id, "kind": "illustration", "source": source, "brief": "App image", "path": None}


@pytest.fixture
def media_build(monkeypatch, tmp_path):
    generated_root = tmp_path / "generated"
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(generated_root))
    binding = {"build_registry_id": "project_1", "target_app_id": "target_1", "build_id": "build_1", "phase": "genesis"}
    context = _Context(run_build_binding=binding, artifact_version_id="parent", workflow_sequence="build")
    parent_files = {
        "app.json": '{"appId":"target_1","name":"Test app"}\r\n',
        "config/asset_manifest.json": json.dumps({"version": "1.0", "assets": [_planned("hero"), _planned("photo", source="uploaded")]}),
        "ui/assets/keep.webp": b"\x00\xfforiginal image bytes",
    }
    workspace = tmp_path / "original" / "app"
    workspace.mkdir(parents=True)
    archive_path = workspace.parent / "bundle.zip"
    artifacts = {}
    registry_record = {
        "app_id": "target_1", "chat_app_id": "factory-host", "owner_user_id": "owner_1",
        "current_build_run": {"build_id": "build_1", "phase": "genesis", "artifact_version_id": "parent"},
    }
    state = SimpleNamespace(context=context, parent_files=parent_files, registry_record=registry_record, artifacts=artifacts, generated_root=generated_root)

    def save_parent():
        with zipfile.ZipFile(archive_path, "w") as archive:
            for path, content in parent_files.items():
                archive.writestr(f"bundle/{path}", content)
        raw = archive_path.read_bytes()
        parent = BuildRecord(
            id="parent", app_id="target_1", build_family="app_bundle", build_key="app_bundle",
            version_number=1, lineage_root_id="parent", lifecycle_status="draft",
            validation_status="passed", app_validation_status="passed", app_validation_strategy="docker",
            sandbox_session_id="parent-sandbox", sandbox_provider="docker",
            files_manifest=[{"path": "bundle/bundle.zip", "sha256": hashlib.sha256(raw).hexdigest(), "content_type": "application/zip"}],
            commit_metadata={"author_user_id": "owner_1", "metadata": {
                **binding, "bundle_name": "bundle", "artifact_path": str(archive_path), "workspace_dir": str(workspace),
                "acceptance": {"record_id": "parent"}, "accepted_file_manifest": [{"path": "app.json"}],
                "app_bundle_acceptance": {"snapshot_digest": "parent-snapshot", "status": "passed", "passed": True},
                "validation_evidence": {"completed": ["parent"]},
                "capability_packs": [{"id": "owned-pack", "version": "1"}],
            }},
        )
        artifacts[parent.id] = parent
        state.parent = parent
        state.original_archive = raw
        return parent

    async def get_record(*, owner_user_id, build_registry_id):
        return {"app": registry_record if owner_user_id == registry_record["owner_user_id"] and build_registry_id == "project_1" else None}

    async def get_artifact(*, app_id, build_record_id):
        artifact = artifacts.get(build_record_id)
        return artifact if artifact and artifact.app_id == app_id else None

    async def create_record(**kwargs):
        record_id = f"child_{len(artifacts)}"
        record = BuildRecord(id=record_id, version_number=len(artifacts) + 1, lineage_root_id="parent", **kwargs)
        artifacts[record_id] = record
        return record

    async def update_status(**kwargs):
        current = registry_record["current_build_run"]
        if current["build_id"] != kwargs["expected_build_id"] or current["artifact_version_id"] != kwargs["expected_artifact_version_id"]:
            return {"success": False}
        current.update(kwargs["current_build_run"])
        return {"success": True, "app": registry_record}

    registry = SimpleNamespace(get_app_record=AsyncMock(side_effect=get_record), update_build_status=AsyncMock(side_effect=update_status))
    store = SimpleNamespace(get_build_record=AsyncMock(side_effect=get_artifact), create_build_record=AsyncMock(side_effect=create_record))
    media = SimpleNamespace(
        list_generated_assets_for_chat=AsyncMock(return_value=[SimpleNamespace(
            asset_id="media_1", media_type="image/webp", model="test-model",
            generation_params={"task_batch_id": "app_media_jobs", "task_id": "hero"},
        )]),
        get_asset_content=AsyncMock(return_value=b"RIFF...WEBPnew image"),
    )
    monkeypatch.setattr(current_build, "AppRegistryService", lambda: registry)
    monkeypatch.setattr(current_build, "get_artifact_store", lambda: store)
    monkeypatch.setattr(publisher, "AppRegistryService", lambda: registry)
    monkeypatch.setattr(publisher, "get_artifact_store", lambda: store)
    monkeypatch.setattr(media_draft, "get_artifact_store", lambda: store)
    monkeypatch.setattr(media_draft, "get_artifact_content_store", lambda: SimpleNamespace(backend_name="local"))
    monkeypatch.setattr(publisher, "get_media_asset_store", lambda: media)
    monkeypatch.setattr(publisher, "active_workflow_tool_run", lambda: ("AppMediaGenerator", "factory-host", "chat_1", "owner_1"))
    validation = AsyncMock(return_value={
        "validation_status": "passed", "validation_strategy": "docker",
        "app_bundle_acceptance_result": {"status": "passed", "passed": True, "snapshot_digest": "fresh-snapshot", "validation_evidence": {"completed": ["fresh"]}},
        "app_validation_result": {"validation_status": "passed", "validation_strategy": "docker"},
    })
    monkeypatch.setattr(publisher, "validate_generated_app_candidate", validation)
    state.registry, state.store, state.media, state.save_parent = registry, store, media, save_parent
    state.validation = validation
    save_parent()
    return state


@pytest.mark.asyncio
async def test_studio_text_only_media_leaves_decorative_slot_and_publishes_upload_placeholder(media_build, monkeypatch):
    from importlib import import_module

    from factory_app.workflows.AppMediaGenerator.tools.compose_media_jobs import compose_media_jobs
    from mozaiksai.core.media.ag2 import prepare_llm_config_for_media
    from mozaiksai.core.session.build_binding import refinement_model_config
    from mozaiksai.core.workflow.execution.network_graph import (
        compile_transition_rules_to_graph,
        resolve_next_agent,
    )
    from mozaiksai.core.workflow.task_batches import (
        execute_task_batches_for_trigger,
        load_task_batches_config,
    )

    loader = import_module("factory_app.workflows.AppMediaGenerator.tools.load_media_requests")
    context = media_build.context
    context.update(app_id="factory-host", user_id="owner_1")
    context["run_build_binding"]["refinement_model"] = "gemini"
    media_build.save_parent()
    monkeypatch.delenv("MOZAIKS_STUDIO_GEMINI_MODEL", raising=False)
    provider = refinement_model_config("gemini")
    assert provider["model"] == "gemini-3.8-flash"
    assert (await loader.load_media_requests(context))["request_count"] == 1
    direction = {"style_guide": "Flat illustration.", "images": [{"asset_id": "hero", "prompt": "A book."}]}
    result = compose_media_jobs(MediaArtDirection=direction, context_variables=context)
    transport = Mock()
    for job in context["media_job_items"]:
        transport(job, prepare_llm_config_for_media({"image_generation": True}, {"config_list": [provider]}))
    assert result["outcome"] == "image_output_unavailable"
    transport.assert_not_called()

    workflows_root = Path(__file__).resolve().parents[1] / "factory_app" / "workflows"
    media_root = workflows_root / "AppMediaGenerator"
    tools = yaml.safe_load((media_root / "tools.yaml").read_text())["tools"]
    assert any(
        tool["agent"] == "MediaPlanAgent" and tool["function"] == "compose_media_jobs" and tool["auto_tool_call"]
        for tool in tools
    )
    config = load_task_batches_config("AppMediaGenerator", workflows_root=workflows_root)
    assert config is not None
    assert any(batch.trigger_agent == "MediaPlanAgent" and batch.source.path == "media_job_items" for batch in config.batches)
    agents_factory = AsyncMock(side_effect=AssertionError("empty media batch must not start a worker"))
    await execute_task_batches_for_trigger(
        workflow_name="AppMediaGenerator", trigger_agent="MediaPlanAgent", batches_config=config,
        agents={}, context_variables=context, structured_output=direction, agents_factory=agents_factory,
    )
    agents_factory.assert_not_awaited()

    rules = yaml.safe_load((media_root / "transition_graph.yaml").read_text())["transition_rules"]
    agents = yaml.safe_load((media_root / "agents.yaml").read_text())["agents"]
    graph = compile_transition_rules_to_graph(
        rules, initial_agent_name="MediaPlanAgent", max_turns=8,
        agent_id_by_name={agent["name"]: agent["name"] for agent in agents},
    )
    assert resolve_next_agent(graph, current_agent_name="MediaPlanAgent", context_variables=context) == "MediaPublishAgent"

    media_build.media.list_generated_assets_for_chat.return_value = []
    published = await publisher.publish_app_media(context)
    assert (published["published"], published["missing"], published["placeholders"]) == (True, ["hero"], ["photo"])
    files, diagnostics = await read_artifact_bundle(media_build.artifacts[published["artifact_version_id"]], include_binary=True)
    assert diagnostics == []
    manifest = json.loads(files["config/asset_manifest.json"])
    assert manifest["assets"][0]["path"] is None
    assert b"Photo to upload" in files["ui/assets/placeholders/photo.svg"]
    assert context["app_media_complete"] is True
    assert resolve_next_agent(graph, current_agent_name="MediaPublishAgent", context_variables=context) == "terminate"

    monkeypatch.setenv("MOZAIKS_STUDIO_GEMINI_MODEL", "gemini-3.1-flash-image-preview")
    assert refinement_model_config("gemini")["model"] == "gemini-3.1-flash-image-preview"
    assert compose_media_jobs(MediaArtDirection=direction, context_variables=context)["job_count"] == 1


@pytest.mark.asyncio
async def test_publish_preserves_parent_bytes_and_registers_owned_draft_child(media_build):
    result = await publisher.publish_app_media(media_build.context)
    assert result["published"] is True
    child = media_build.artifacts[result["artifact_version_id"]]
    assert (child.app_id, child.parent_build_record_id, child.lifecycle_status) == ("target_1", "parent", "draft")
    assert child.commit_metadata.author_user_id == "owner_1"
    assert "acceptance" not in child.commit_metadata.metadata
    assert child.commit_metadata.metadata["app_bundle_acceptance"]["snapshot_digest"] == "fresh-snapshot"
    assert child.commit_metadata.metadata["validation_evidence"] == {"completed": ["fresh"]}
    assert child.sandbox_session_id is None and child.sandbox_provider is None
    assert Path(media_build.parent.commit_metadata.metadata["artifact_path"]).read_bytes() == media_build.original_archive
    files, diagnostics = await read_artifact_bundle(child, include_binary=True)
    assert diagnostics == []
    assert files["app.json"] == media_build.parent_files["app.json"]
    assert files["ui/assets/keep.webp"] == media_build.parent_files["ui/assets/keep.webp"]
    assert files["ui/assets/hero.webp"] == b"RIFF...WEBPnew image"
    assert b"Photo to upload" in files["ui/assets/placeholders/photo.svg"]
    manifest = json.loads(files["config/asset_manifest.json"])
    assert [entry["path"] for entry in manifest["assets"]] == ["ui/assets/hero.webp", "ui/assets/placeholders/photo.svg"]
    assert media_build.registry_record["current_build_run"]["artifact_version_id"] == child.id
    assert media_build.context["artifact_version_id"] == child.id
    assert media_build.context["app_media_complete"] is True
    media_build.media.list_generated_assets_for_chat.assert_awaited_once_with(app_id="factory-host", chat_id="chat_1", limit=200)
    media_build.registry.update_build_status.assert_awaited_once()
    assert media_build.registry.update_build_status.call_args.kwargs["expected_artifact_version_id"] == "parent"
    media_build.validation.assert_awaited_once()
    validation_call = media_build.validation.call_args.kwargs
    assert validation_call["app_id"] == "target_1"
    assert validation_call["capability_packs"] == [{"id": "owned-pack", "version": "1"}]
    assert validation_call["files"]["ui/assets/hero.webp"] == b"RIFF...WEBPnew image"
    assert validation_call["files"]["ui/assets/keep.webp"] == media_build.parent_files["ui/assets/keep.webp"]

    rerun = await publisher.publish_app_media(media_build.context)
    assert rerun["reason"] == "no_media_changes"
    assert media_build.store.create_build_record.await_count == 1
    assert media_build.validation.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,code", [
    ("owner", "target_unavailable"), ("host", "target_unavailable"), ("target", "target_unavailable"),
    ("build", "build_superseded"), ("selector", "artifact_not_current"), ("author", "artifact_binding_mismatch"),
])
async def test_publish_refuses_foreign_or_superseded_source_before_media_read(media_build, fault, code):
    if fault == "owner":
        media_build.registry_record["owner_user_id"] = "someone_else"
    elif fault == "host":
        media_build.registry_record["chat_app_id"] = "other_host"
    elif fault == "target":
        media_build.registry_record["app_id"] = "other_target"
    elif fault == "build":
        media_build.registry_record["current_build_run"]["build_id"] = "build_new"
    elif fault == "selector":
        media_build.context["artifact_version_id"] = "other_artifact"
    else:
        media_build.parent.commit_metadata.author_user_id = "someone_else"
    result = await publisher.publish_app_media(media_build.context)
    assert result == {"published": False, "error": f"app_media_source_{code}"}
    media_build.media.list_generated_assets_for_chat.assert_not_awaited()
    media_build.store.create_build_record.assert_not_awaited()
    media_build.registry.update_build_status.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("asset_id", ["../../../../outside", "..\\..\\outside", "C:outside", "CON"])
async def test_publish_refuses_unsafe_manifest_ids_before_any_output(media_build, asset_id):
    media_build.parent_files["config/asset_manifest.json"] = json.dumps({"version": "1.0", "assets": [_planned(asset_id, source="uploaded")]})
    media_build.save_parent()
    result = await publisher.publish_app_media(media_build.context)
    assert result == {"published": False, "error": "app_media_source_asset_manifest_invalid"}
    media_build.store.create_build_record.assert_not_awaited()
    media_build.media.list_generated_assets_for_chat.assert_not_awaited()
    assert not media_build.generated_root.exists()


@pytest.mark.parametrize("path", ["../outside.svg", "/outside.svg", "ui/assets/../../outside.svg", "ui\\assets\\image.webp", "C:/outside.svg"])
def test_stage_checks_every_path_before_writing_any_file(tmp_path, path):
    app_dir = tmp_path / "app"
    with pytest.raises(ValueError):
        media_draft._stage(app_dir, {"app.json": "{}", path: b"bad"})
    assert not app_dir.exists()
    assert not (tmp_path / "outside.svg").exists()


def test_stage_refuses_case_collisions_before_writing(tmp_path):
    with pytest.raises(ValueError):
        media_draft._stage(tmp_path / "app", {"ui/assets/hero.webp": b"one", "ui/assets/HERO.webp": b"two"})
    assert not (tmp_path / "app").exists()


def test_placeholder_truncates_text_without_cutting_an_xml_entity():
    label = "a" * 119 + "& cafe"
    svg = ElementTree.fromstring(publisher._placeholder_svg({"asset_id": "photo", "alt": label}))
    assert svg.attrib["aria-label"] == f"Photo to upload: {label[:120]}"


@pytest.mark.asyncio
async def test_publish_refuses_overwriting_an_existing_bundle_asset(media_build):
    media_build.parent_files["ui/assets/HERO.webp"] = b"keep this image"
    media_build.save_parent()
    result = await publisher.publish_app_media(media_build.context)
    assert result == {"published": False, "error": "app_media_source_asset_path_collision"}
    media_build.store.create_build_record.assert_not_awaited()
    assert Path(media_build.parent.commit_metadata.metadata["artifact_path"]).read_bytes() == media_build.original_archive


@pytest.mark.asyncio
async def test_publish_does_not_replace_a_newer_artifact_in_the_same_build(media_build):
    async def read_media(_asset):
        media_build.registry_record["current_build_run"]["artifact_version_id"] = "newer_same_build"
        return b"RIFF...WEBPnew image"

    media_build.media.get_asset_content.side_effect = read_media
    result = await publisher.publish_app_media(media_build.context)
    assert result == {"published": False, "error": "app_media_source_build_superseded"}
    assert media_build.registry_record["current_build_run"]["artifact_version_id"] == "newer_same_build"
    assert media_build.context["artifact_version_id"] == "parent"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["failed", "skipped", "acceptance", "build"])
async def test_failed_or_incomplete_fresh_validation_leaves_parent_untouched(media_build, fault):
    result = media_build.validation.return_value
    if fault in {"failed", "skipped"}:
        result["validation_status"] = fault
    elif fault == "acceptance":
        result["app_bundle_acceptance_result"]["passed"] = False
    else:
        result["app_validation_result"]["validation_status"] = "failed"
    outcome = await publisher.publish_app_media(media_build.context)
    assert outcome == {"published": False, "error": "app_media_source_validation_failed"}
    assert media_build.context["artifact_version_id"] == "parent"
    assert media_build.registry_record["current_build_run"]["artifact_version_id"] == "parent"
    media_build.store.create_build_record.assert_not_awaited()
    media_build.registry.update_build_status.assert_not_awaited()
    assert not media_build.generated_root.exists()


@pytest.mark.asyncio
async def test_registry_service_forwards_expected_source_version():
    from factory_app.app.modules.app_registry.backend.service import AppRegistryService

    repo = SimpleNamespace(update_lifecycle_state=AsyncMock(return_value={"app_id": "target_1"}))
    service = AppRegistryService(repo=repo)
    result = await service.update_build_status(
        owner_user_id="owner_1", build_registry_id="project_1", status="review",
        expected_build_id="build_1", expected_artifact_version_id="parent",
    )
    assert result["success"] is True
    assert repo.update_lifecycle_state.call_args.kwargs["expected_artifact_version_id"] == "parent"


@pytest.mark.asyncio
async def test_publish_refreshes_review_fields_under_runtime_context_authority(media_build):
    config_path = Path(__file__).resolve().parents[1] / "factory_app/workflows/AppMediaGenerator/context_variables.yaml"
    definitions = load_context_variables_config(yaml.safe_load(config_path.read_text(encoding="utf-8"))).definitions
    policy = build_context_authority_policy(workflow_name="AppMediaGenerator", definitions=definitions)
    bridge = ContextVariablesBridge({
        **media_build.context, "app_id": "factory-host", "user_id": "owner_1",
        "app_validation_preview_url": "http://old-parent-preview.invalid",
    }, authority_policy=policy)
    bridge._bind_run(("AppMediaGenerator", "factory-host", "chat_1"), policy)
    result = await _wrap_tool_with_context(publisher.publish_app_media, bridge)()
    assert result["published"] is True
    assert bridge.get("app_validation_status") == "passed"
    assert bridge.get("app_validation_strategy_used") == "docker"
    assert bridge.get("app_validation_preview_url") is None
    assert bridge.get("integration_tests_passed") is True
    assert bridge.get("app_bundle_acceptance_status") == "passed"


# The source authority is its verified archive; workspace metadata is only a hint.
def _archive_only_parent(fixture, monkeypatch, tmp_path, source_kind):
    from mozaiksai.core.artifacts import content_store

    metadata = fixture.parent.commit_metadata.metadata
    original_path = Path(metadata["artifact_path"])
    metadata.pop("workspace_dir")
    protected = tmp_path / "another-app" / "app"
    protected.mkdir(parents=True)
    sentinel = protected / "keep.bin"
    sentinel.write_bytes(b"unrelated app workspace must stay unchanged")
    if source_kind == "foreign_workspace":
        metadata["workspace_dir"] = str(protected)
    elif source_kind == "stale_workspace":
        metadata["workspace_dir"] = str(tmp_path / "missing-parent" / "app")
    elif source_kind == "malformed_workspace":
        metadata["workspace_dir"] = {"untrusted": str(protected)}
    remote = None
    if source_kind == "remote":
        blobs = {"test:parent-bundle": fixture.original_archive}

        async def put_bundle(data, *, app_id, artifact_version_id):
            assert app_id == fixture.parent.app_id
            reference = "test:child:" + artifact_version_id
            assert reference not in blobs
            blobs[reference] = bytes(data)
            return reference

        remote = SimpleNamespace(
            backend_name="test-remote", blobs=blobs,
            get_bundle=AsyncMock(side_effect=lambda reference: blobs[reference]),
            put_bundle=AsyncMock(side_effect=put_bundle),
        )
        metadata.pop("artifact_path")
        metadata.update(content_ref="test:parent-bundle", content_backend=remote.backend_name)
        # Keep the actual verified-bundle reader and canonical digest check.
        monkeypatch.setattr(content_store, "get_artifact_content_store", lambda: remote)
        monkeypatch.setattr(media_draft, "get_artifact_content_store", lambda: remote)
    return SimpleNamespace(
        parent_record=deepcopy(fixture.parent.model_dump()), archive_path=original_path,
        archive_bytes=original_path.read_bytes(), sentinel=sentinel, sentinel_bytes=sentinel.read_bytes(),
        remote=remote,
    )


def _assert_media_archive_child(fixture, child, source, *, build_id):
    metadata = child.commit_metadata.metadata
    app_dir = Path(metadata["workspace_dir"])
    archive = Path(metadata["artifact_path"])
    assert app_dir.name == "app" and app_dir.parent.name.startswith("media_")
    assert app_dir.parent.parent == fixture.generated_root / "apps" / "target_1" / build_id
    assert archive.parent == app_dir.parent and archive.name == "bundle.zip"
    raw = archive.read_bytes()
    entry = resolve_canonical_bundle_entry(child)
    assert entry.path == "bundle/bundle.zip" and entry.sha256 == hashlib.sha256(raw).hexdigest()
    assert entry.size_bytes == len(raw)
    assert child.app_id == "target_1" and child.parent_build_record_id == fixture.parent.id
    assert child.lifecycle_status == "draft" and child.commit_metadata.author_user_id == "owner_1"
    assert metadata["target_app_id"] == "target_1" and metadata["build_id"] == build_id
    assert fixture.parent.model_dump() == source.parent_record
    assert source.archive_path.read_bytes() == source.archive_bytes
    assert source.sentinel.read_bytes() == source.sentinel_bytes
    if source.remote is not None:
        remote = source.remote
        remote.get_bundle.assert_any_await("test:parent-bundle")
        assert remote.blobs["test:parent-bundle"] == source.archive_bytes
        remote.put_bundle.assert_awaited_once_with(raw, app_id="target_1", artifact_version_id="pending_" + entry.sha256[:16])
        assert metadata["content_backend"] == remote.backend_name
        assert remote.blobs[metadata["content_ref"]] == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("source_kind", ["archive_only", "foreign_workspace", "stale_workspace", "malformed_workspace", "remote"])
async def test_publish_uses_verified_archive_without_parent_workspace_dependency(media_build, monkeypatch, tmp_path, source_kind):
    source = _archive_only_parent(media_build, monkeypatch, tmp_path, source_kind)
    outcome = await publisher.publish_app_media(media_build.context)
    assert outcome["published"] is True
    child = media_build.artifacts[outcome["artifact_version_id"]]
    _assert_media_archive_child(media_build, child, source, build_id="build_1")
    files, diagnostics = await read_artifact_bundle(child, include_binary=True)
    assert not diagnostics
    assert files["app.json"] == media_build.parent_files["app.json"]
    assert files["ui/assets/keep.webp"] == media_build.parent_files["ui/assets/keep.webp"]
    assert files["ui/assets/hero.webp"] == b"RIFF...WEBPnew image"
    assert child.canonical_inputs_version == media_build.parent.canonical_inputs_version
    cas = media_build.registry.update_build_status.await_args.kwargs
    assert cas["owner_user_id"] == "owner_1" and cas["build_registry_id"] == "project_1"
    assert cas["expected_build_id"] == "build_1" and cas["expected_artifact_version_id"] == "parent"
    assert cas["artifact_version_id"] == child.id and cas["bundle_path"] == child.commit_metadata.metadata["workspace_dir"]
    assert media_build.registry_record["current_build_run"]["artifact_version_id"] == child.id
    media_build.store.create_build_record.assert_awaited_once()


async def _register_test_media(fixture, *, binding=None, guard=None):
    return await media_draft.register_media_draft(
        parent=fixture.parent, files={"app.json": fixture.parent_files["app.json"], "ui/assets/keep.webp": fixture.parent_files["ui/assets/keep.webp"]},
        overlay={}, validation=fixture.validation.return_value, chat_id="chat_1", user_id="owner_1",
        workflow_name="AppMediaGenerator", binding=binding or RunBuildBinding.model_validate(fixture.context["run_build_binding"]),
        scope_guard=guard,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["revoked_scope", "foreign_target"])
async def test_media_allocation_rejects_stale_scope_or_target_before_files_and_record(media_build, monkeypatch, fault):
    before = deepcopy(media_build.parent.model_dump())
    stage = Mock(wraps=media_draft._stage)
    monkeypatch.setattr(media_draft, "_stage", stage)
    guard = Mock(side_effect=PermissionError("scope changed") if fault == "revoked_scope" else None)
    binding = RunBuildBinding.model_validate(media_build.context["run_build_binding"])
    if fault == "foreign_target":
        binding = binding.model_copy(update={"target_app_id": "another_app"})
    with pytest.raises(PermissionError if fault == "revoked_scope" else ValueError):
        await _register_test_media(media_build, binding=binding, guard=guard)
    guard.assert_called_once_with()
    stage.assert_not_called()
    media_build.store.create_build_record.assert_not_awaited()
    assert not media_build.generated_root.exists()
    assert media_build.parent.model_dump() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect", ["symlink", "inside_root", "outside_root"])
async def test_media_allocation_rejects_symlink_or_redirect_before_files_and_record(media_build, monkeypatch, tmp_path, redirect):
    root = media_build.generated_root
    parent = root / "apps" / "target_1" / "build_1"
    stage = Mock(wraps=media_draft._stage)
    monkeypatch.setattr(media_draft, "_stage", stage)
    # Deterministic filesystem-boundary simulation, not host symlink privilege proof.
    symlink = Mock(return_value=redirect == "symlink")
    monkeypatch.setattr(media_draft, "contains_symlink_component", symlink)
    if redirect != "symlink":
        actual_resolve = media_draft.resolve_inside
        redirected = root / "other-owned-build" if redirect == "inside_root" else tmp_path / "outside-root"

        def resolve(allowed, target):
            return redirected if target == parent else actual_resolve(allowed, target)

        monkeypatch.setattr(media_draft, "resolve_inside", resolve)
    with pytest.raises(ValueError, match="app_media_source_unsafe_workspace_path"):
        await _register_test_media(media_build)
    symlink.assert_called_once_with(root, "apps/target_1/build_1")
    stage.assert_not_called()
    media_build.store.create_build_record.assert_not_awaited()
    assert not root.exists()
    assert not (tmp_path / "outside-root").exists()


@pytest.mark.asyncio
async def test_media_allocation_collision_never_overwrites_existing_output(media_build, monkeypatch):
    nonce = bytes(range(6)).hex()
    existing = media_build.generated_root / "apps" / "target_1" / "build_1" / ("media_" + nonce)
    existing.mkdir(parents=True)
    sentinel = existing / "keep.bin"
    sentinel.write_bytes(b"previous output")
    before = {str(p.relative_to(media_build.generated_root)): p.read_bytes() for p in media_build.generated_root.rglob("*") if p.is_file()}
    parent = deepcopy(media_build.parent.model_dump())
    stage = Mock(wraps=media_draft._stage)
    monkeypatch.setattr(media_draft, "_stage", stage)
    monkeypatch.setattr(media_draft.secrets, "token_hex", lambda size: nonce)
    with pytest.raises(FileExistsError):
        await _register_test_media(media_build)
    stage.assert_not_called()
    media_build.store.create_build_record.assert_not_awaited()
    assert sentinel.read_bytes() == b"previous output"
    assert not (existing / "app").exists() and not (existing / "bundle.zip").exists()
    assert {str(p.relative_to(media_build.generated_root)): p.read_bytes() for p in media_build.generated_root.rglob("*") if p.is_file()} == before
    assert media_build.parent.model_dump() == parent


@pytest.mark.asyncio
async def test_media_allocation_rejects_forced_nonce_dangling_link_redirect_inside_root(media_build, monkeypatch):
    nonce = bytes(range(6)).hex()
    root = media_build.generated_root
    candidate = root / "apps" / "target_1" / "build_1" / ("media_" + nonce)
    dangling_target = root / "unrelated-missing-output"
    original_resolve = Path.resolve
    original_is_symlink = Path.is_symlink

    # Model a dangling candidate link with an in-root resolved destination. No OS privilege is required.
    def resolve(path, strict=False):
        return dangling_target if path == candidate else original_resolve(path, strict=strict)

    def is_symlink(path):
        return path == candidate or original_is_symlink(path)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(Path, "is_symlink", is_symlink)
    monkeypatch.setattr(media_draft.secrets, "token_hex", lambda size: nonce)
    stage = Mock(wraps=media_draft._stage)
    monkeypatch.setattr(media_draft, "_stage", stage)
    assert not candidate.exists() and candidate.is_symlink()
    with pytest.raises(ValueError, match="app_media_source_unsafe_workspace_path"):
        await _register_test_media(media_build)
    stage.assert_not_called()
    media_build.store.create_build_record.assert_not_awaited()
    assert not root.exists() and not dangling_target.exists()


@pytest.mark.asyncio
async def test_media_allocation_refuses_real_forced_nonce_redirected_leaf(media_build, monkeypatch):
    nonce = bytes(range(6)).hex()
    root = media_build.generated_root
    parent = root / "apps" / "target_1" / "build_1"
    parent.mkdir(parents=True)
    target = root / "another-existing-output"
    target.mkdir()
    sentinel = target / "keep.bin"
    sentinel.write_bytes(b"real redirected output must stay unchanged")
    candidate = parent / ("media_" + nonce)
    if os.name == "nt":
        from _winapi import CreateJunction

        # CPython signature is (src_path, dst_path): the new dst points to src.
        CreateJunction(str(target), str(candidate))
    else:
        candidate.symlink_to(target, target_is_directory=True)
    assert candidate.resolve(strict=True) == target.resolve(strict=True)
    assert candidate.resolve(strict=True) != candidate
    before = deepcopy(media_build.parent.model_dump())
    stage = Mock(wraps=media_draft._stage)
    monkeypatch.setattr(media_draft, "_stage", stage)
    monkeypatch.setattr(media_draft.secrets, "token_hex", lambda size: nonce)
    with pytest.raises(ValueError, match="app_media_source_unsafe_workspace_path"):
        await _register_test_media(media_build)
    stage.assert_not_called()
    media_build.store.create_build_record.assert_not_awaited()
    assert sentinel.read_bytes() == b"real redirected output must stay unchanged"
    assert candidate.resolve(strict=True) == target.resolve(strict=True)
    assert not (target / "app").exists() and not (target / "bundle.zip").exists()
    assert media_build.parent.model_dump() == before
