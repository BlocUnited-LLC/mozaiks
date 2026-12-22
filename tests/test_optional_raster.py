"""Behavior shared by the framework's opt-in image entry points."""

import sys
from types import SimpleNamespace
from zlib import crc32

import pytest

from factory_app.workflows._shared import theme_background
from mozaiksai.core.media import raster
from mozaiksai.hosts.studio_branding import preview_images
from tests.raster_fixtures import decode_image, solid_image


def test_old_or_incomplete_system_library_disables_generation(monkeypatch):
    for version, available in [((8, 14), True), ((8, 18), False)]:
        library = SimpleNamespace(version=version.__getitem__, type_find=lambda *_, ok=available: ok)
        monkeypatch.setitem(sys.modules, "pyvips", library)
        assert raster._backend.__wrapped__() is None


def test_without_images_studio_does_not_read_assets(monkeypatch):
    monkeypatch.setattr(raster, "_backend", lambda: None)
    assert not raster.raster_available()
    assert preview_images({"assets": {"logo": "logo.png"}}, lambda _: pytest.fail("read asset")) == {}
    with pytest.raises(raster.RasterUnavailable):
        raster.normalize_raster(b"image", output_format="JPEG", max_pixels=100)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["upload", "generated", "logo"])
async def test_disabled_background_does_not_fetch_content(mode, monkeypatch):
    monkeypatch.setattr(raster, "_backend", lambda: None)
    with pytest.raises(ValueError, match="processing is unavailable"):
        await theme_background.resolve_background_asset(
            {"mode": mode, "attachment_id": "old"}, {}, ("ThemeCapture", "app", "chat", "user"),
        )


@pytest.mark.parametrize(("suffix", "codec"), [(".jpg", "JPEG"), (".webp", "WEBP"), (".png", "PNG")])
def test_available_images_decode_resize_and_reencode(suffix, codec):
    assert raster.raster_available()
    raw = solid_image(32, 24, (50, 100, 150), suffix=suffix)
    result = raster.normalize_raster(
        raw, output_format=codec, expected_format=codec, bounds=(16, 16), max_pixels=768,
    )
    image = decode_image(result.data, codec)
    assert (image.width, image.height) == (result.width, result.height) == (16, 12)
    with pytest.raises(ValueError):
        raster.normalize_raster(raw, output_format="PNG", max_pixels=767)
    with pytest.raises(ValueError):
        raster.normalize_raster(raw, output_format="PNG", max_pixels=768, max_side=31)


def _chunk(kind, data):
    return len(data).to_bytes(4, "big") + kind + data + crc32(kind + data).to_bytes(4, "big")


def test_still_image_preserves_alpha_and_discards_metadata():
    png = solid_image(2, 3, (42, 168, 90, 128))
    text = _chunk(b"tEXt", b"Comment\x00untrusted-metadata")
    result = raster.normalize_raster(
        png[:33] + text + png[33:], output_format="PNG", expected_format="PNG", max_pixels=6, still=True,
    )
    assert b"untrusted-metadata" not in result.data
    assert b"pHYs" not in result.data
    assert tuple(decode_image(result.data, "PNG").getpoint(1, 1)) == (42, 168, 90, 128)


@pytest.mark.parametrize("output", ["PNG", "JPEG"])
def test_image_resolution_is_not_preserved(output):
    image = decode_image(solid_image(5, 3, (0, 128, 0)), "PNG")
    inputs = [image.copy(xres=dpi, yres=dpi).pngsave_buffer() for dpi in (1.0, 3.0)]
    assert inputs[0] != inputs[1]
    a, b = [raster.normalize_raster(raw, output_format=output, max_pixels=15) for raw in inputs]
    assert a == b


def test_reject_animated_corrupt_mislabeled_and_non_raster_data():
    png = solid_image(2, 2, (42, 168, 90))
    animation = _chunk(b"acTL", b"\x00\x00\x00\x02\x00\x00\x00\x00")
    for raw in (
        png[:33] + animation + png[33:], png[:-1], png[:-1] + bytes([png[-1] ^ 1]),
        solid_image(2, 2, (1, 2, 3), suffix=".jpg"), b"<svg/>", b"GIF89a",
    ):
        with pytest.raises(ValueError):
            raster.normalize_raster(raw, output_format="PNG", expected_format="PNG", max_pixels=4, still=True)
