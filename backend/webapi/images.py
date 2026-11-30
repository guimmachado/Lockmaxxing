"""Normalize uploaded gesture photos (JPEG/PNG/WEBP from the browser) to a modest JPEG."""

from __future__ import annotations

import io

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SIDE = 1024  # MediaPipe needs far less; keeps S3 objects and worker downloads small
# API Gateway + Lambda accept ~6 MB per request, and multipart/base64 adds overhead.
MAX_UPLOAD_BYTES = 4 * 1024 * 1024


def normalize_photo(raw: bytes) -> bytes:
    """Upright RGB JPEG, longest side <= MAX_SIDE. Raises ValueError if it is not an image."""
    if not raw:
        raise ValueError("empty file")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            img = ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as err:
        raise ValueError(f"not a readable image: {err}") from err
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()
