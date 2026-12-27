"""Bounded decoding and normalization for profile images."""
from mozaiksai.core.media.raster import normalize_raster

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_STORED_BYTES = 2 * 1024 * 1024


def normalize_profile_image(data: bytes, kind: str) -> bytes:
    if kind not in {"avatar", "cover"}:
        raise ValueError("Choose avatar or cover")
    if not data or len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Choose an image smaller than 5 MB")
    result = normalize_raster(
        data, output_format="JPEG", max_pixels=16_000_000,
        bounds=(1024, 1024) if kind == "avatar" else (2048, 1024),
    ).data
    if len(result) > MAX_STORED_BYTES:
        raise ValueError("Choose a smaller image")
    return result
