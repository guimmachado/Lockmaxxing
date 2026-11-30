"""Glue between JPEG images and the custom-sign matcher (uses MediaPipe).

Workers call ``match_image`` for every lock capture and ``enroll_images`` for
enrollment jobs. Undecodable images raise ValueError, like ``recognize()``.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

from recognizer import detect_hands

from .features import hand_features
from .matcher import EnrollmentResult, MatchConfig, MatchResult, SignTemplate, enroll, match


def describe(jpeg_bytes: bytes) -> np.ndarray | None:
    """Descriptor of the largest hand in the image, or None if no hand is found."""
    hands = detect_hands(jpeg_bytes)
    if not hands:
        return None
    return hand_features(hands[0].world, hands[0].image)


def photo_variants(jpeg_bytes: bytes) -> list[bytes]:
    """One enrollment photo -> 4 versions: as-is, tilted +-10 degrees, and grayscale.

    The frontend uploads one photo per sign; the variants give the template the
    spread a single photo lacks, including how the ESP32's grayscale camera sees
    it. This is the setup the default threshold was calibrated with.
    """
    import io

    from PIL import Image, ImageOps

    def enc(img: Image.Image) -> bytes:
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=85)
        return buf.getvalue()

    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    grey = (128, 128, 128)
    return [enc(img), enc(img.rotate(10, fillcolor=grey)), enc(img.rotate(-10, fillcolor=grey)),
            enc(ImageOps.grayscale(img))]


def match_image(jpeg_bytes: bytes, templates: Sequence[SignTemplate], config: MatchConfig = MatchConfig()) -> MatchResult:
    return match(describe(jpeg_bytes), templates, config)


def enroll_images(
    user_id: str,
    images: Sequence[bytes],
    others: Sequence[SignTemplate],
    config: MatchConfig = MatchConfig(),
) -> EnrollmentResult:
    """Enroll from JPEG photos; an undecodable photo counts as 'no_hand'."""
    descriptors: list[np.ndarray | None] = []
    for jpeg in images:
        try:
            descriptors.append(describe(jpeg))
        except ValueError:
            descriptors.append(None)
    return enroll(user_id, descriptors, others, config)
