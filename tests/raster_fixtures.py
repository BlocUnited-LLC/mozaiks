"""Real raster fixtures independent of the application image helpers."""

import pyvips


def solid_image(width: int, height: int, color: tuple[int, ...], *, suffix: str = ".png") -> bytes:
    image = pyvips.Image.black(width, height, bands=len(color)).new_from_image(list(color))
    return image.copy(interpretation="srgb").write_to_buffer(suffix)


def decode_image(data: bytes, expected_format: str) -> pyvips.Image:
    """Check the encoded format and force a full decode, including pixel data."""
    if expected_format == "WEBP":
        assert data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    else:
        signature = {"PNG": b"\x89PNG\r\n\x1a\n", "JPEG": b"\xff\xd8\xff"}[expected_format]
        assert data.startswith(signature)
    return pyvips.Image.new_from_buffer(data, "", fail_on="error").copy_memory()
