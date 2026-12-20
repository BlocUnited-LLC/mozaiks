"""Read-only brand previews for an already authorized Studio dashboard app."""

from __future__ import annotations

import base64
import io
import re
import warnings
import zipfile
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException
from PIL import Image, ImageOps

from mozaiksai.core.artifacts import (
    ArtifactLifecycleStatus,
    ArtifactValidationStatus,
    BuildRecordStore,
)
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload


async def captured_brand(record: dict[str, Any], store: BuildRecordStore) -> dict[str, Any] | None:
    """Never substitute the target app's latest theme from another owner or run."""
    run = record.get("current_build_run") or {}
    if (run.get("phase") != "genesis" or not run.get("build_id") or run.get("artifact_version_id")
            or not record.get("build_registry_id") or not record.get("owner_user_id")):
        return None
    captures = await store.list_build_records(
        app_id=record["app_id"], build_family="theme_capture", build_key="theme_capture",
        lifecycle_status=ArtifactLifecycleStatus.CURRENT, limit=2,
    )
    if len(captures) != 1:
        return None
    capture = captures[0]
    if (capture.app_id != record["app_id"] or capture.build_family != "theme_capture"
            or capture.build_key != "theme_capture" or capture.lifecycle_status != ArtifactLifecycleStatus.CURRENT
            or capture.validation_status not in {ArtifactValidationStatus.SKIPPED, ArtifactValidationStatus.PASSED}
            or capture.source_workflow != "ThemeCapture" or not capture.source_chat_id
            or capture.commit_metadata.author_user_id != record["owner_user_id"]):
        return None
    try:
        payload = verified_summary_payload(capture)
    except (TypeError, ValueError):
        return None
    config = payload.get("theme_config")
    if (payload.get("app_id") != record["app_id"] or payload.get("chat_id") != capture.source_chat_id
            or payload.get("build_registry_id") != record["build_registry_id"]
            or payload.get("build_id") != run["build_id"] or not isinstance(config, dict)):
        return None
    return {key: config[key] for key in ("theme", "colors", "fonts", "identity", "assets") if key in config}


_ASSET_NAME = re.compile(r"(?:/?(?:brand/)?assets/)?([a-z0-9_-][a-z0-9_.-]{0,128}\.(?:png|webp|jpe?g))", re.I)
_IMAGE_TYPES = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}
_MAX_IMAGE_BYTES = 4 * 1024 * 1024


def _thumbnail(data: bytes, image_format: str) -> str | None:
    """Decode bounded raster data and export a single frame without the source metadata."""
    if not data or len(data) > _MAX_IMAGE_BYTES:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=[image_format]) as image:
                if image.width * image.height > 8_000_000:
                    return None
                image.thumbnail((640, 360))
                preview = ImageOps.exif_transpose(image).convert("RGBA")
                preview.info.clear()
                buffer = io.BytesIO()
                preview.save(buffer, "PNG")
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def preview_images(
    config: dict[str, Any], read_assets: Callable[[set[str]], dict[str, bytes]] | None = None,
) -> dict[str, str]:
    """Use only declared assets in this verified bundle or embedded raster data."""
    assets = config["assets"] if isinstance(config.get("assets"), dict) else {}
    theme = config["theme"] if isinstance(config.get("theme"), dict) else {}
    branding = theme["branding"] if isinstance(theme.get("branding"), dict) else {}
    paths: dict[str, str] = {}
    previews: dict[str, str] = {}
    for role in ("logo", "wordmark", "favicon", "banner", "chatbackgroundImage"):
        source = assets.get(role) or branding.get(role + "_url")
        if not isinstance(source, str):
            continue
        if match := _ASSET_NAME.fullmatch(source):
            paths[role] = "brand/assets/" + match[1]
        elif len(source) <= _MAX_IMAGE_BYTES * 4 // 3 + 32 and (inline := re.match(r"data:image/(png|jpeg|webp);base64,", source)):
            try:
                data = base64.b64decode(source[inline.end():], validate=True)
            except ValueError:
                continue
            if preview := _thumbnail(data, _IMAGE_TYPES[inline[1]]):
                previews[role] = preview
    if paths and read_assets is not None:
        try:
            files = read_assets(set(paths.values()))
        except (HTTPException, zipfile.BadZipFile, OSError):
            # An unsafe or ambiguous image cannot disable the existing settings controls.
            return previews
        for role, path in paths.items():
            extension = path.rsplit(".", 1)[-1].lower()
            if preview := _thumbnail(files.get(path, b""), _IMAGE_TYPES[extension]):
                previews[role] = preview
    return previews
