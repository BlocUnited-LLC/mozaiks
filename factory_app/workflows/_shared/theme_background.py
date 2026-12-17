"""Verified chat backgrounds shared by ThemeCapture and app-bundle assembly."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from factory_app.workflows._shared.platform.build_target import require_build_binding
from factory_app.workflows._shared.revision_app_source import (
    read_bound_revision_files,
    revision_baseline_required,
)
from mozaiksai.core.artifacts import get_artifact_content_store, get_artifact_store
from mozaiksai.core.artifacts.models import BuildRecord, BuildRecordStatus
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload
from mozaiksai.core.chat_attachments.attachments import _upload_root_from_env
from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
from mozaiksai.core.media.store import MediaContentNotFoundError, get_media_asset_store
from mozaiksai.core.media.types import MediaSource
from mozaiksai.core.multitenant import build_app_scope_filter
from mozaiksai.core.runtime.app.theme_contract import APP_THEME_PATH
from mozaiksai.core.workflow.context.frozen import detach

_MAX_SOURCE_BYTES = 5 * 1024 * 1024
_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/webp"}
_BACKGROUND_NAME = re.compile(r"chat-background-([a-f0-9]{64})\.(?:webp|svg)")
_ATTACHMENT_ID = re.compile(r"att_[a-f0-9]{32}")


@dataclass(frozen=True)
class ThemeBackgroundAsset:
    filename: str
    content: bytes

    def __post_init__(self) -> None:
        match = _BACKGROUND_NAME.fullmatch(self.filename)
        if not isinstance(self.content, bytes) or not self.content or not match or (
            match.group(1) != hashlib.sha256(self.content).hexdigest()
        ):
            raise ValueError("Invalid theme background asset")

    @property
    def path(self) -> str:
        return f"brand/assets/{self.filename}"


def _asset(content: bytes, extension: str) -> ThemeBackgroundAsset:
    digest = hashlib.sha256(content).hexdigest()
    return ThemeBackgroundAsset(f"chat-background-{digest}.{extension}", content)


def _normalize_image(data: bytes) -> bytes:
    if not data or len(data) > _MAX_SOURCE_BYTES:
        raise ValueError("Choose an image no larger than 5 MB")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                if image.format not in _IMAGE_FORMATS:
                    raise ValueError("Choose a JPEG, PNG, or WebP image")
                if image.width * image.height > 16_000_000:
                    raise ValueError("Choose an image with at most 16 million pixels")
                normalized = ImageOps.exif_transpose(image).convert("RGBA")
                normalized.thumbnail((2048, 2048))
                output = BytesIO()
                normalized.save(output, format="WEBP", quality=85)
                return output.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("Choose a valid JPEG, PNG, or WebP image") from exc


async def _read_chat_image(attachment_id: Any, run: tuple[str, str, str, str]) -> bytes:
    workflow, host, chat, user = run
    if not isinstance(attachment_id, str) or not _ATTACHMENT_ID.fullmatch(attachment_id):
        raise ValueError("Choose an image uploaded in this theme chat")
    collection = await AG2PersistenceManager()._coll()
    doc = await collection.find_one(
        {"_id": chat, **build_app_scope_filter(host), "user_id": user, "workflow_name": workflow},
        {"attachments": 1},
    )
    attachment = next((
        value for value in ((doc or {}).get("attachments") or [])
        if isinstance(value, dict) and value.get("attachment_id") == attachment_id and value.get("user_id") == user
    ), None)
    if not attachment:
        raise ValueError("This upload is unavailable in the current theme chat")

    storage = _upload_root_from_env()
    chat_dir = (storage / host / chat).resolve()
    stored = attachment.get("stored_path")
    if not isinstance(stored, str) or not chat_dir.is_relative_to(storage):
        raise ValueError("This upload is unavailable in the current theme chat")
    path = Path(stored).resolve()
    if path.parent != chat_dir or not path.name.startswith(f"{attachment_id}_"):
        raise ValueError("This upload is unavailable in the current theme chat")
    with path.open("rb") as source:
        data = source.read(_MAX_SOURCE_BYTES + 1)
    if len(data) != attachment.get("size_bytes") or len(data) > _MAX_SOURCE_BYTES:
        raise ValueError("This upload has changed or is too large")
    return data


async def _read_generated_image(asset_id: Any, run: tuple[str, str, str, str]) -> bytes:
    workflow, host, chat, _ = run
    if not isinstance(asset_id, str) or not asset_id or len(asset_id) > 128:
        raise ValueError("Choose an image generated in this theme chat")
    store = get_media_asset_store()
    asset = await store.get_asset(app_id=host, asset_id=asset_id)
    if (
        asset is None or asset.app_id != host or asset.source_workflow != workflow or asset.source_chat_id != chat
        or asset.source != MediaSource.GENERATED or asset.media_type not in _IMAGE_MIME_TYPES
        or asset.generation_params.get("agent_name") != "ThemeBackgroundImageAgent"
        or not 0 < asset.size_bytes <= _MAX_SOURCE_BYTES
    ):
        raise ValueError("This image is unavailable in the current theme chat")
    try:
        data = await store.get_asset_content(asset)
    except MediaContentNotFoundError as exc:
        raise ValueError("The generated image is no longer available") from exc
    if len(data) != asset.size_bytes or hashlib.sha256(data).hexdigest() != asset.sha256:
        raise ValueError("The generated image could not be verified")
    return data


async def _logo_background(selection: dict[str, Any], context: Any, run: tuple[str, str, str, str]) -> ThemeBackgroundAsset:
    if selection.get("attachment_id"):
        data = await _read_chat_image(selection["attachment_id"], run)
        image = _normalize_image(data)
        media_type = "image/webp"
    else:
        if not revision_baseline_required(context):
            raise ValueError("Upload a logo for this new app")
        files = await read_bound_revision_files(context, include_binary=True)
        theme = json.loads(files.get(APP_THEME_PATH, "{}"))
        assets = theme.get("assets") if isinstance(theme, dict) else None
        name = assets.get("logo") if isinstance(assets, dict) else None
        if not isinstance(name, str) or name != Path(name).name or any(char in name for char in "/\\:"):
            raise ValueError("Add an app logo or upload a logo image")
        logo = files.get(f"brand/assets/{name}")
        if not logo:
            raise ValueError("This app does not have its own logo image")
        data = logo.encode("utf-8") if isinstance(logo, str) else logo
        if Path(name).suffix.lower() == ".svg":
            # Reference the existing verified SVG in image mode. The wrapper XML
            # contains encoded bytes, never user-controlled markup or URLs.
            if len(data) > _MAX_SOURCE_BYTES:
                raise ValueError("Choose a smaller logo image")
            image, media_type = data, "image/svg+xml"
        else:
            image, media_type = _normalize_image(data), "image/webp"
    encoded = base64.b64encode(image).decode("ascii")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 1000">'
        '<image x="640" y="340" width="320" height="320" opacity=".24" '
        f'href="data:{media_type};base64,{encoded}"/></svg>'
    )
    return _asset(svg.encode("utf-8"), "svg")


async def resolve_background_asset(
    selection: dict[str, Any], context: Any, run: tuple[str, str, str, str],
) -> ThemeBackgroundAsset | None:
    """Resolve an explicit choice made in this ThemeCapture run to bounded bytes."""
    if run[0] != "ThemeCapture" or not all(run):
        raise ValueError("Background selection requires an active ThemeCapture session")
    mode = selection.get("mode")
    if mode in {"solid", "keep"}:
        return None
    if mode == "logo":
        return await _logo_background(selection, context, run)
    if mode == "upload":
        data = await _read_chat_image(selection.get("attachment_id"), run)
    elif mode == "generated":
        data = await _read_generated_image(selection.get("asset_id"), run)
    else:
        raise ValueError("Choose a valid chat background")
    return _asset(_normalize_image(data), "webp")


def apply_theme_background(theme: dict[str, Any], mode: str, asset: ThemeBackgroundAsset | None) -> dict[str, Any]:
    """Change the canonical asset reference only after an explicit selection."""
    if mode == "keep" and asset is None:
        return theme
    if mode != "solid" and (mode not in {"logo", "upload", "generated"} or asset is None):
        raise ValueError("This chat background choice needs a verified image")
    if mode == "solid" and asset is not None:
        raise ValueError("A solid background has no image")
    assets = theme.get("assets", {})
    if not isinstance(assets, dict):
        raise ValueError("App theme assets must be an object")
    return {**theme, "assets": {**assets, "chatbackgroundImage": asset.filename if asset else None}}


async def store_theme_background(asset: ThemeBackgroundAsset) -> dict[str, Any]:
    """Store exact backdrop bytes and return a JSON-safe descriptor for the theme summary."""
    digest = hashlib.sha256(asset.content).hexdigest()
    await get_artifact_content_store().put_blob(asset.content, expected_digest=digest)
    return {"filename": asset.filename, "sha256": digest, "size_bytes": len(asset.content)}


async def load_pinned_theme_capture(
    context: Any, *, artifact_store: Any | None = None,
) -> BuildRecord | None:
    record_id = context.get("theme_capture_artifact_version_id") if context is not None else None
    if not record_id:
        return None
    binding = require_build_binding(context)
    store = artifact_store or get_artifact_store()
    record = await store.get_build_record(app_id=binding.target_app_id, build_record_id=record_id)
    owner = context.get("user_id")
    if (
        record is None or record.id != record_id or record.app_id != binding.target_app_id
        or record.build_family != "theme_capture" or record.build_key != "theme_capture"
        or record.source_workflow != "ThemeCapture" or not owner or record.commit_metadata.author_user_id != owner
        or record.lifecycle_status not in {BuildRecordStatus.CURRENT, BuildRecordStatus.DRAFT, BuildRecordStatus.STALE}
    ):
        raise ValueError("The captured theme does not belong to this app and owner")
    payload = verified_summary_payload(record)
    if payload.get("build_id") != binding.build_id or payload.get("build_registry_id") != binding.build_registry_id:
        raise ValueError("The captured theme belongs to a different build")
    return record


def theme_background_reference(context: Any, files: Mapping[str, str]) -> tuple[str, str] | None:
    """Read the deterministic bundle path and digest in the captured theme."""
    if APP_THEME_PATH not in files:
        return None
    if revision_baseline_required(context) and (
        context.get("workflow_sequence") != "theme_revision" or not context.get("theme_capture_artifact_version_id")
    ):
        # Ordinary revisions retain the source archive's exact asset bytes.
        return None
    try:
        theme = json.loads(files[APP_THEME_PATH])
    except (TypeError, ValueError):
        return None  # The app acceptance gate owns malformed theme diagnostics.
    assets = theme.get("assets") if isinstance(theme, dict) else None
    filename = assets.get("chatbackgroundImage") if isinstance(assets, dict) else None
    match = _BACKGROUND_NAME.fullmatch(filename) if isinstance(filename, str) else None
    return (f"brand/assets/{filename}", match.group(1)) if match else None


async def read_theme_background_assets(context: Any, files: Mapping[str, str]) -> dict[str, bytes]:
    """Load exact approved new background bytes for bundle validation and export."""
    reference = theme_background_reference(context, files)
    if reference is None:
        return {}
    path, digest = reference
    filename = path.removeprefix("brand/assets/")
    record = await load_pinned_theme_capture(context)
    if record is None:
        raise ValueError("The captured theme background is unavailable")
    payload = verified_summary_payload(record)
    descriptor = detach(payload.get("background_asset"))
    captured_theme = payload.get("theme_config")
    captured_assets = captured_theme.get("assets") if isinstance(captured_theme, dict) else None
    if (
        not isinstance(captured_assets, dict) or captured_assets.get("chatbackgroundImage") != filename
        or not isinstance(descriptor, dict) or descriptor.get("filename") != filename or descriptor.get("sha256") != digest
    ):
        raise ValueError("The bundle background differs from the approved theme")
    data = await get_artifact_content_store().get_verified_blob(digest)
    if len(data) != descriptor.get("size_bytes"):
        raise ValueError("The approved theme background size does not match")
    asset = ThemeBackgroundAsset(filename, data)
    return {asset.path: asset.content}
