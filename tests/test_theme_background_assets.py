"""Background references must stay bound to their approved app and bytes."""

from __future__ import annotations

import base64
import hashlib
import json
import zipfile
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from factory_app.workflows._shared import theme_background
from factory_app.workflows.AppGenerator.tools.generate_and_download import (
    archive_bundle,
    write_bundle_files,
)
from factory_app.workflows.AppGenerator.tools.save_app_schema import resolve_app_theme_config
from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest
from factory_app.workflows.ThemeCapture.tools import stage_app_theme
from mozaiksai.core.artifacts.content_store import LocalArtifactContentStore
from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.artifacts.summary_artifacts import persist_summary_artifact
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.core.media.types import MediaSource
from tests.factory_context import factory_context

_RUN = ("ThemeCapture", "factory-test", "theme-chat", "owner")
_ATTACHMENT = "att_" + "a" * 32
_THEME = "brand/theme_config.json"


def _png() -> bytes:
    output = BytesIO()
    Image.new("RGBA", (22, 15), (22, 100, 149, 220)).save(output, "PNG")
    return output.getvalue()


@pytest.fixture
def upload(monkeypatch, tmp_path):
    directory = tmp_path / _RUN[1] / _RUN[2]
    directory.mkdir(parents=True)
    filename = directory / f"{_ATTACHMENT}_sample.png"
    image = _png()
    filename.write_bytes(image)
    entry = {"attachment_id": _ATTACHMENT, "user_id": _RUN[3], "stored_path": str(filename), "size_bytes": len(image)}
    collection = SimpleNamespace(find_one=AsyncMock(return_value={"attachments": [entry]}))
    monkeypatch.setattr(theme_background, "_upload_root_from_env", lambda: tmp_path)
    monkeypatch.setattr(theme_background, "AG2PersistenceManager", lambda: SimpleNamespace(_coll=AsyncMock(return_value=collection)))
    return collection, entry, filename


@pytest.mark.asyncio
async def test_uploaded_background_uses_owned_chat_and_validates_image(upload, tmp_path):
    collection, entry, path = upload
    selection = {"mode": "upload", "attachment_id": _ATTACHMENT}
    asset = await theme_background.resolve_background_asset(selection, {}, _RUN)
    query = collection.find_one.await_args.args[0]
    assert query["_id"] == _RUN[2] and query["user_id"] == _RUN[3] and query["workflow_name"] == _RUN[0]
    assert asset.path.startswith("brand/assets/chat-background-")
    with Image.open(BytesIO(asset.content)) as normalized:
        assert normalized.format == "WEBP" and normalized.size == (22, 15)
        assert normalized.getpixel((0, 0))[3] == 220

    outsider = tmp_path / f"{_ATTACHMENT}_sample.png"
    outsider.write_bytes(path.read_bytes())
    entry["stored_path"] = str(outsider)
    with pytest.raises(ValueError, match="unavailable in the current theme chat"):
        await theme_background.resolve_background_asset(selection, {}, _RUN)
    entry["stored_path"] = str(path)
    entry["user_id"] = "other-owner"
    with pytest.raises(ValueError, match="unavailable in the current theme chat"):
        await theme_background.resolve_background_asset(selection, {}, _RUN)

    corrupt = b"This is not a valid image"
    path.write_bytes(corrupt)
    entry.update(user_id=_RUN[3], size_bytes=len(corrupt))
    with pytest.raises(ValueError, match="valid JPEG"):
        await theme_background.resolve_background_asset(selection, {}, _RUN)


@pytest.mark.asyncio
async def test_existing_logo_is_a_centered_watermark_without_mutating_logo(monkeypatch):
    logo = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="40"/></svg>'
    files = {_THEME: '{"assets":{"logo":"original.svg"}}', "brand/assets/original.svg": logo}
    monkeypatch.setattr(theme_background, "read_bound_revision_files", AsyncMock(return_value=files))
    asset = await theme_background.resolve_background_asset({"mode": "logo"}, {"build_mode": "revision"}, _RUN)
    assert asset.filename.endswith(".svg")
    assert b'opacity=".24"' in asset.content
    assert base64.b64encode(logo) in asset.content and logo not in asset.content
    assert files["brand/assets/original.svg"] == logo


@pytest.mark.asyncio
async def test_generated_background_checks_source_and_digest(monkeypatch):
    data = _png()
    generated = SimpleNamespace(
        app_id=_RUN[1], source_chat_id=_RUN[2], source_workflow=_RUN[0],
        source=MediaSource.GENERATED, media_type="image/png",
        generation_params={"agent_name": "ThemeBackgroundImageAgent"},
        size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
    )
    store = SimpleNamespace(get_asset=AsyncMock(return_value=generated), get_asset_content=AsyncMock(return_value=data))
    monkeypatch.setattr(theme_background, "get_media_asset_store", lambda: store)
    selection = {"mode": "generated", "asset_id": "media-example"}
    assert (await theme_background.resolve_background_asset(selection, {}, _RUN)).filename.endswith(".webp")
    store.get_asset.assert_awaited_with(app_id=_RUN[1], asset_id="media-example")

    generated.source_chat_id = "another-chat"
    with pytest.raises(ValueError, match="unavailable in the current theme chat"):
        await theme_background.resolve_background_asset(selection, {}, _RUN)
    generated.source_chat_id = _RUN[2]
    generated.generation_params["agent_name"] = "DifferentImageAgent"
    with pytest.raises(ValueError, match="unavailable in the current theme chat"):
        await theme_background.resolve_background_asset(selection, {}, _RUN)
    generated.generation_params["agent_name"] = "ThemeBackgroundImageAgent"
    generated.sha256 = "0" * 64
    with pytest.raises(ValueError, match="could not be verified"):
        await theme_background.resolve_background_asset(selection, {}, _RUN)


def test_color_updates_preserve_background_and_solid_is_explicit():
    previous = {"assets": {"logo": "logo.png", "chatbackgroundImage": "chosen.webp"}}
    new_colors = {
        "assets": {"chatbackgroundImage": "unapproved.webp"},
        "colors": {"background": {"base": "#131b26"}},
    }
    draft = stage_app_theme.apply_visual_tokens(previous, new_colors)
    assert theme_background.apply_theme_background(draft, "keep", None)["assets"] == previous["assets"]
    assert theme_background.apply_theme_background(draft, "solid", None)["assets"] == {
        "logo": "logo.png", "chatbackgroundImage": None,
    }
    assert resolve_app_theme_config(previous, new_colors)["assets"] == previous["assets"]
    assert resolve_app_theme_config({"assets": {"chatbackgroundImage": None}}, new_colors)["assets"] == {
        "chatbackgroundImage": None,
    }

@pytest.mark.asyncio
async def test_existing_app_stages_approved_background_and_its_bytes(upload, monkeypatch):
    prior = {
        "assets": {"logo": "logo.png", "chatbackgroundImage": "old-background.webp"},
        "colors": {"background": {"base": "#FFFFFF"}},
    }
    context = factory_context({"parent_theme_config": prior, "chat_id": _RUN[2], "user_id": _RUN[3]})
    context["run_build_binding"]["phase"] = "refinement"
    files = {_THEME: json.dumps(prior), "brand/assets/old-background.webp": b"retained"}
    asset = await theme_background.resolve_background_asset({"mode": "upload", "attachment_id": _ATTACHMENT}, context, _RUN)
    summary = SimpleNamespace(id="captured-theme")
    persist = AsyncMock(return_value=summary)
    monkeypatch.setattr(stage_app_theme, "active_workflow_tool_run", lambda: _RUN)
    monkeypatch.setattr(stage_app_theme, "get_artifact_store", lambda: SimpleNamespace(list_build_records=AsyncMock(return_value=[])))
    monkeypatch.setattr(stage_app_theme, "persist_summary_artifact", persist)

    async def stage(_context, *, apply, theme_capture, guard, **kwargs):
        assert theme_capture is summary
        guard()
        await apply(files)
        return SimpleNamespace(id="new-draft")

    monkeypatch.setattr(stage_app_theme, "stage_brand_revision", stage)
    theme, draft = await stage_app_theme.stage_app_theme(
        context, {"colors": {"background": {"base": "#182638"}}},
        background_mode="upload", background_asset=asset,
    )
    assert draft == "new-draft"
    assert theme["assets"] == {"logo": "logo.png", "chatbackgroundImage": asset.filename}
    assert json.loads(files[_THEME]) == theme
    assert files[asset.path] == asset.content and files["brand/assets/old-background.webp"] == b"retained"
    assert persist.await_args.kwargs["summary_payload"]["theme_config"] == theme


@pytest.mark.asyncio
async def test_new_bundle_reads_exact_approved_asset_bytes(upload, monkeypatch, tmp_path):
    ctx = factory_context({"user_id": _RUN[3], "theme_capture_artifact_version_id": "theme-1"})
    binding = ctx["run_build_binding"]
    image_store = LocalArtifactContentStore(root=tmp_path / "blobs")
    monkeypatch.setattr(theme_background, "get_artifact_content_store", lambda: image_store)
    asset = await theme_background.resolve_background_asset({"mode": "upload", "attachment_id": _ATTACHMENT}, ctx, _RUN)
    descriptor = await theme_background.store_theme_background(asset)
    theme = theme_background.apply_theme_background({"assets": {}}, "upload", asset)
    summary = {
        "theme_config": theme, "background_asset": descriptor,
        "build_id": binding["build_id"], "build_registry_id": binding["build_registry_id"],
    }

    async def create(**values):
        return BuildRecord(id="theme-1", version_number=1, lineage_root_id="theme-1", **values)

    store = SimpleNamespace(list_build_records=AsyncMock(return_value=[]), create_build_record=create)
    record = await persist_summary_artifact(
        app_id=binding["target_app_id"], artifact_kind="theme_capture", summary_payload=summary,
        source_workflow="ThemeCapture", source_chat_id=_RUN[2], author_user_id=_RUN[3], artifact_store=store,
    )
    store.get_build_record = AsyncMock(return_value=record)
    monkeypatch.setattr(theme_background, "get_artifact_store", lambda: store)
    files = {_THEME: json.dumps(theme)}
    binary = await theme_background.read_theme_background_assets(ctx, files)
    assert binary == {asset.path: asset.content}
    accepted = artifact_snapshot_digest(ctx, files, binary_assets=binary)
    assert artifact_snapshot_digest(ctx, files) == accepted
    assert artifact_snapshot_digest({**ctx, "theme_capture_artifact_version_id": "other"}, files) != accepted
    output = tmp_path / "app"
    archive = archive_bundle(output, "ThemedApp", write_bundle_files(output, files, binary))
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.read(f"ThemedApp/{asset.path}") == asset.content
        assert json.loads(bundle.read(f"ThemedApp/{_THEME}")) == theme
    store.get_build_record.assert_awaited_with(app_id=binding["target_app_id"], build_record_id="theme-1")
    revision = {**ctx, "build_mode": "revision"}
    assert await theme_background.read_theme_background_assets(revision, files) == {}
    assert await theme_background.read_theme_background_assets(
        {**revision, "workflow_sequence": "theme_revision"}, files,
    ) == {asset.path: asset.content}
    other = {**ctx, "run_build_binding": {**binding, "build_id": "unrelated-build"}}
    with pytest.raises(ValueError, match="different build"):
        await theme_background.read_theme_background_assets(other, files)

    unapproved = {"assets": {"chatbackgroundImage": "chat-background-" + ("b" * 64) + ".webp"}}
    with pytest.raises(ValueError, match="differs from the approved theme"):
        await theme_background.read_theme_background_assets(ctx, {_THEME: json.dumps(unapproved)})


@pytest.mark.asyncio
async def test_pin_background_requires_the_exact_saved_theme(monkeypatch):
    store = BuilderArtifactStore()
    collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)))
    monkeypatch.setattr(store, "_collection", AsyncMock(return_value=collection))
    theme = {"assets": {"chatbackgroundImage": "saved.webp"}}
    arguments = {"app_id": "target", "chat_id": "chat", "theme_config": theme, "artifact_version_id": "theme-1"}
    await store.pin_theme_capture_asset(**arguments)
    collection.update_one.assert_awaited_once_with(
        {"app_id": "target", "chat_id": "chat", "theme_config": theme},
        {"$set": {"artifact_version_id": "theme-1"}},
    )
    collection.update_one.return_value = SimpleNamespace(matched_count=0)
    with pytest.raises(ValueError, match="changed before its background was pinned"):
        await store.pin_theme_capture_asset(**arguments)
