import base64
import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from mozaiksai.core.artifacts import BuildRecord
from mozaiksai.hosts.studio_branding import preview_images
from tests import test_studio_app_ownership, test_studio_owner_billing

dashboard_portal = test_studio_app_ownership.dashboard_portal
saved_billing_build = test_studio_owner_billing.saved_billing_build
BRANDING = "/api/studio/apps/hosted-notes/branding"


def _logo():
    buffer = io.BytesIO()
    Image.new("RGBA", (18, 12), (42, 168, 90, 128)).save(buffer, "PNG")
    return buffer.getvalue()


def _check_preview(response):
    assert set(response["preview_images"]) == {"logo"}
    prefix, data = response["preview_images"]["logo"].split(",", 1)
    assert prefix == "data:image/png;base64"
    with Image.open(io.BytesIO(base64.b64decode(data, validate=True))) as image:
        assert image.format == "PNG"
        assert image.getpixel((1, 1)) == (42, 168, 90, 128)


def test_image_lookup_only_reads_named_brand_files_and_bounds_the_result():
    source = io.BytesIO()
    Image.new("RGB", (1600, 800), "green").save(source, "WEBP")

    def read_assets(paths):
        assert paths == {"brand/assets/cover.webp"}
        return {"brand/assets/cover.webp": source.getvalue()}

    images = preview_images({"assets": {
        "logo": "/assets/../secret.png", "wordmark": "https://example.com/wordmark.png",
        "favicon": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=", "banner": "/assets/cover.webp",
        "chatbackgroundImage": "//example.com/chat.png",
    }}, read_assets)
    assert set(images) == {"banner"}
    with Image.open(io.BytesIO(base64.b64decode(images["banner"].split(",")[1]))) as image:
        assert image.format == "PNG"
        assert image.size == (640, 320)


def test_branding_uses_verified_bundle_with_declared_assets_and_preserves_edits(saved_billing_build):
    portal, save = saved_billing_build
    bundle, _ = save(None)
    bundle.commit_metadata.author_user_id = "alice"
    theme = {
        "theme": {"primary": "cyan", "appearance": "dark"},
        "colors": {"primary": {"main": "#12bcd3"}},
        "fonts": {"heading": {"family": "Open Sans"}},
        "assets": {"logo": "logo-123.png", "banner": "https://example.com/banner.png", "favicon": "../icon.png",
                   "wordmark": "assets/wordmark.png", "chatbackgroundImage": "brand/assets/background.jpg"},
    }
    archive = Path(bundle.commit_metadata.metadata["artifact_path"])
    with zipfile.ZipFile(archive, "a") as output:
        output.writestr("bundle/brand/theme_config.json", json.dumps(theme))
        output.writestr("bundle/brand/assets/logo-123.png", _logo())
        output.writestr("bundle/brand/assets/wordmark.png", b"<svg></svg>")
        output.writestr("bundle/brand/assets/background.jpg", _logo())
        output.writestr("bundle/brand/icon.png", _logo())
    bundle.files_manifest[0].sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
    response = portal.client.get(BRANDING)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "configured"
    assert body["theme"] == theme
    assert body["settings_refinement"]["selection"]["artifact_version_id"] == bundle.id
    _check_preview(body)
    bundle.app_validation_status = "failed"
    rejected = portal.client.get(BRANDING).json()
    assert rejected["status"] == "validation_required"
    assert not {"theme", "preview_images", "settings_refinement"} & rejected.keys()


@pytest.fixture
def look_and_feel(dashboard_portal, monkeypatch):
    from mozaiksai.hosts import studio

    dashboard_portal.record["current_build_run"] = {"build_id": "run", "phase": "genesis"}
    store = SimpleNamespace(list_build_records=AsyncMock())
    monkeypatch.setattr(studio, "get_artifact_store", lambda: store)

    def save(**overrides):
        payload = {
            "app_id": "notes", "chat_id": "theme-chat", "build_registry_id": "reg-notes", "build_id": "run",
            "theme_config": {
                "colors": {"primary": {"main": "#59a6ff"}},
                "fonts": {"body": {"family": "Inter"}},
                "assets": {"logo": "data:image/png;base64," + base64.b64encode(_logo()).decode(),
                           "banner": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
                           "wordmark": "data:image/png;base64,?"},
            },
            **overrides,
        }
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        capture = BuildRecord(
            id="capture", app_id="notes", build_family="theme_capture", build_key="theme_capture",
            version_number=1, lineage_root_id="capture", lifecycle_status="current", validation_status="skipped",
            source_workflow="ThemeCapture", source_chat_id="theme-chat",
            files_manifest=[{"path": "theme_capture.json", "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}],
            commit_metadata={"author_user_id": "alice", "metadata": {"summary_payload": payload}},
        )
        store.list_build_records.return_value = [capture]
        return capture

    return dashboard_portal, store, save


def test_saved_capture_is_read_only_and_scoped_before_lookup(look_and_feel):
    portal, store, save = look_and_feel
    save()
    portal.state["user"] = "bob"
    assert portal.client.get(BRANDING).status_code == 404
    store.list_build_records.assert_not_awaited()
    portal.state["user"] = "alice"
    body = portal.client.get(BRANDING).json()
    assert body["status"] == "no_build"
    assert body["theme"]["colors"]["primary"]["main"] == "#59a6ff"
    assert body["theme"]["fonts"]["body"]["family"] == "Inter"
    assert not {"settings_refinement", "artifact_version_id", "resume"} & body.keys()
    _check_preview(body)
    store.list_build_records.assert_awaited_once_with(
        app_id="notes", build_family="theme_capture", build_key="theme_capture", lifecycle_status="current", limit=2,
    )


@pytest.mark.parametrize("key", ["app_id", "build_registry_id", "build_id", "chat_id", "theme_config"])
def test_look_and_feel_requires_the_exact_genesis_summary(look_and_feel, key):
    portal, _, save = look_and_feel
    save(**{key: "unrelated"})
    assert "theme" not in portal.client.get(BRANDING).json()


@pytest.mark.parametrize("mismatch", ["owner", "workflow", "integrity", "ambiguous", "missing", "refinement", "failed"])
def test_unverified_or_stale_captures_are_never_previewed(look_and_feel, mismatch):
    portal, store, save = look_and_feel
    capture = save()
    if mismatch == "owner":
        capture.commit_metadata.author_user_id = "bob"
    elif mismatch == "workflow":
        capture.source_workflow = "Other"
    elif mismatch == "integrity":
        capture.files_manifest[0].sha256 = "0" * 64
    elif mismatch == "ambiguous":
        store.list_build_records.return_value = [capture, capture]
    elif mismatch == "missing":
        store.list_build_records.return_value = []
    elif mismatch == "refinement":
        portal.record["current_build_run"]["phase"] = "refinement"
    elif mismatch == "failed":
        capture.validation_status = "failed"
    assert portal.client.get(BRANDING).json() == {
        "status": "no_build", "dashboard_app_id": "hosted-notes", "app_name": "Notes",
    }
