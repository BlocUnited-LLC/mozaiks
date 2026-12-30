"""Opt-in raster processing. Callers own source authorization and byte limits."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from importlib import import_module
from types import ModuleType
from zlib import crc32


class RasterUnavailable(RuntimeError):
    """This installation cannot safely decode and re-encode image uploads."""


@dataclass(frozen=True)
class Raster:
    data: bytes
    width: int
    height: int


@cache
def _backend() -> ModuleType | None:
    try:
        pyvips = import_module("pyvips")
    except (ImportError, OSError):
        return None
    # Re-encoding requires metadata stripping via the "keep" flag. Do not enable
    # generation with a stale system library or an incomplete codec build.
    if (pyvips.version(0), pyvips.version(1)) < (8, 15):
        return None
    if not all(pyvips.type_find("VipsOperation", operation) for operation in (
        "jpegload_buffer", "pngload_buffer", "webpload_buffer",
        "jpegsave_buffer", "pngsave_buffer", "webpsave_buffer",
    )):
        return None
    return pyvips


def raster_available() -> bool:
    return _backend() is not None


_INVALID = "Choose a valid JPEG, PNG, or WebP image"


def _source_format(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if raw.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "WEBP"
    raise ValueError(_INVALID)


def _png_chunks(raw: bytes) -> Iterator[tuple[bytes, bytes]]:
    """Validate lengths, checksums and the end marker while walking PNG chunks."""
    start = 8
    while start + 12 <= len(raw):
        size = int.from_bytes(raw[start:start + 4], "big")
        kind = raw[start + 4:start + 8]
        end = start + 8 + size
        if end + 4 > len(raw) or crc32(raw[start + 4:end]) != int.from_bytes(raw[end:end + 4], "big"):
            raise ValueError(_INVALID)
        yield kind, raw[start:end + 4]
        start = end + 4
        if kind == b"IEND":
            if size or start != len(raw):
                raise ValueError(_INVALID)
            return
    raise ValueError(_INVALID)


def normalize_raster(
    raw: bytes, *, output_format: str, max_pixels: int, expected_format: str | None = None,
    max_side: int | None = None, still: bool = False, bounds: tuple[int, int] | None = None,
) -> Raster:
    """Use only the three allowed codecs, with dimensions checked before pixel evaluation."""
    vips = _backend()
    if vips is None:
        raise RasterUnavailable("Image processing is unavailable")
    source = _source_format(raw)
    if expected_format is not None and expected_format != source:
        raise ValueError(_INVALID)
    if source == "PNG":
        # Check for APNG before a decoder can flatten to frame one.
        for kind, _ in _png_chunks(raw):
            if still and kind in {b"acTL", b"fcTL", b"fdAT"}:
                raise ValueError("Choose a still image")
    try:
        loaders = {
            "JPEG": vips.Image.jpegload_buffer,
            "PNG": vips.Image.pngload_buffer,
            "WEBP": vips.Image.webpload_buffer,
        }
        image = loaders[source](raw, fail_on="warning")
        if image.width * image.height > max_pixels:
            if max_pixels == 16_000_000:
                raise ValueError("Choose an image with at most 16 million pixels")
            raise ValueError("Choose a smaller image")
        if max_side is not None and max(image.width, image.height) > max_side:
            raise ValueError("Choose a smaller image")
        if still and image.get_typeof("n-pages") and image.get("n-pages") != 1:
            raise ValueError("Choose a still image")
        image = image.autorot().colourspace("srgb")
        if bounds:
            scale = min(bounds[0] / image.width, bounds[1] / image.height)
            if scale < 1:
                image = image.resize(scale)
        if output_format == "JPEG":
            rgb = image.extract_band(0, n=3).copy(xres=1.0, yres=1.0)
            encoded = rgb.jpegsave_buffer(Q=85, keep="none")
        elif output_format == "WEBP":
            encoded = image.webpsave_buffer(Q=85, keep="none")
        elif output_format == "PNG":
            # libvips writes physical resolution even with keep=none. Only pass
            # through pixel-bearing chunks from the newly encoded image.
            png = image.pngsave_buffer(keep="none")
            encoded = png[:8] + b"".join(
                chunk for kind, chunk in _png_chunks(png) if kind in {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"}
            )
        else:
            raise ValueError(_INVALID)
        return Raster(bytes(encoded), image.width, image.height)
    except vips.Error as exc:
        raise ValueError(_INVALID) from exc
