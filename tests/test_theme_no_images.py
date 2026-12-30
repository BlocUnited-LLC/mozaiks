"""ThemeCapture stays usable when the runtime cannot process raster images."""

from importlib import import_module
from unittest.mock import AsyncMock, Mock

import pytest

from factory_app.workflows._shared import theme_background
from mozaiksai.core.runtime.app.theme_contract import APP_THEME_PATH


@pytest.fixture
def picker(monkeypatch):
    tool = import_module("factory_app.workflows.ThemeCapture.tools.save_captured_theme")
    monkeypatch.setattr(tool, "active_workflow_tool_run", lambda: ("ThemeCapture", "app", "chat", "owner"))
    monkeypatch.setattr(tool, "raster_available", lambda: False)
    monkeypatch.setattr(tool, "_can_generate", AsyncMock(side_effect=AssertionError("provider lookup")))
    monkeypatch.setattr(tool, "use_ui_tool", AsyncMock())
    monkeypatch.setattr(tool, "_save_theme", AsyncMock(return_value={"outcome": "saved"}))
    return tool


@pytest.mark.asyncio
async def test_no_raster_rejects_stale_choices_and_keeps_saved_background(picker, monkeypatch):
    context = {"parent_theme_config": {"assets": {"logo": "logo.png", "chatbackgroundImage": "old.webp"}}}
    resolve = AsyncMock(wraps=picker.resolve_background_asset)
    monkeypatch.setattr(picker, "resolve_background_asset", resolve)
    picker.use_ui_tool.side_effect = [
        {"mode": "generate"},
        {"mode": "upload", "attachment_id": "stale"},
        {"mode": "logo"},
        {"mode": "keep"},
    ]
    result = await picker._choose_background(context, {}, "Theme", "save_captured_theme")
    assert result["outcome"] == "saved"
    payload = picker.use_ui_tool.await_args.args[1]
    assert payload["can_keep"] and not payload["has_logo"]
    assert payload["raster_available"] is False and payload["can_generate"] is False
    assert "unavailable" in payload["error"]
    assert "theme_background_pending" not in context
    resolve.assert_awaited_once()
    assert picker._save_theme.await_args.kwargs["background_mode"] == "keep"


@pytest.mark.asyncio
async def test_no_raster_allows_only_the_saved_svg_watermark(picker, monkeypatch):
    context = {"build_mode": "revision", "parent_theme_config": {"assets": {"logo": "logo.svg"}}}
    files = {
        APP_THEME_PATH: '{"assets":{"logo":"logo.svg"}}',
        "brand/assets/logo.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>',
    }
    read = AsyncMock(return_value=files)
    monkeypatch.setattr(theme_background, "read_bound_revision_files", read)
    picker.use_ui_tool.side_effect = [{"mode": "logo", "attachment_id": "stale"}, {"mode": "logo"}]
    result = await picker._choose_background(context, {}, "Theme", "save_captured_theme")
    assert result["outcome"] == "saved"
    assert picker.use_ui_tool.await_args.args[1]["has_logo"] is True
    read.assert_awaited_once_with(context, include_binary=True)
    asset = picker._save_theme.await_args.kwargs["background_asset"]
    assert b"data:image/svg+xml;base64," in asset.content


@pytest.mark.asyncio
async def test_no_raster_resumes_pending_review_with_a_solid_color(picker, monkeypatch):
    monkeypatch.setattr(picker, "get_media_asset_store", Mock(side_effect=AssertionError("media lookup")))
    picker.use_ui_tool.return_value = {"mode": "solid"}
    context = {"theme_background_pending": {"theme": {}, "message": "Theme", "requested_at": "2026-01-01"}}
    result = await picker.review_generated_background(context)
    assert result["outcome"] == "saved"
    tool, payload = picker.use_ui_tool.await_args.args
    assert tool == "review_generated_background" and "generated_image" not in payload
    assert picker._save_theme.await_args.kwargs["background_mode"] == "solid"
