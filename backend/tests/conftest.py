"""Shared fixtures for the recognizer tests."""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from recognizer import DEFAULT_MODEL_PATH, MODEL_PATH_ENV

FIXTURES = Path(__file__).parent / "fixtures"
PUBLIC = FIXTURES / "public"
USER = FIXTURES / "user"
ACCEPT_SCORE = 0.6  # Task 3 treats score < 0.6 as RETRY


@pytest.fixture(autouse=True)
def _default_model_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests always use the in-package model unless a test overrides it.
    monkeypatch.delenv(MODEL_PATH_ENV, raising=False)


@pytest.fixture(scope="session")
def model_required() -> None:
    # Fail (not skip) so a missing model can't hide accuracy regressions.
    if not DEFAULT_MODEL_PATH.is_file():
        pytest.fail(f"Model missing at {DEFAULT_MODEL_PATH}. Run: python tools\\download_model.py")


def public_fixture(name: str) -> bytes:
    path = PUBLIC / name
    if not path.is_file():
        pytest.fail(f"Public fixture missing: {path}. Run: python tools\\fetch_fixtures.py")
    return path.read_bytes()


def jpeg_bytes(array: np.ndarray, exif: Image.Exif | None = None) -> bytes:
    """Encode an HxWx3 uint8 array as a quality-80 JPEG (like the ESP32-CAM)."""
    buf = io.BytesIO()
    Image.fromarray(array).save(buf, "JPEG", quality=80, exif=exif if exif is not None else b"")
    return buf.getvalue()
