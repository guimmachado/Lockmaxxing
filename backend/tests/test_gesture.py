"""Tests for recognizer.gesture and recognizer.cli."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import mediapipe as mp
import numpy as np
import pytest
from PIL import Image

from conftest import ACCEPT_SCORE, PUBLIC, jpeg_bytes, public_fixture
from recognizer import (
    GESTURES,
    MODEL_PATH_ENV,
    NO_GESTURE,
    GestureResult,
    cli,
    get_recognizer,
    gesture,
    recognize,
    reset_recognizer,
)


@pytest.fixture
def fresh_recognizer() -> Iterator[None]:
    """Start from no recognizer and drop any test-specific one afterwards."""
    reset_recognizer()
    yield
    reset_recognizer()


# --- accuracy ---------------------------------------------------------------


@pytest.mark.usefixtures("model_required")
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Thumb_Up.jpg", "Thumb_Up"),
        ("Thumb_Down.jpg", "Thumb_Down"),
        ("Victory.jpg", "Victory"),
        ("Pointing_Up.jpg", "Pointing_Up"),
    ],
)
def test_public_samples(name: str, expected: str) -> None:
    result = recognize(public_fixture(name))
    assert result.gesture == expected
    assert result.score >= ACCEPT_SCORE


@pytest.mark.usefixtures("model_required")
@pytest.mark.parametrize(
    "array",
    [
        np.full((480, 640, 3), 128, dtype=np.uint8),
        np.random.default_rng(0).integers(0, 256, (480, 640, 3), dtype=np.uint8),
    ],
    ids=["gray", "noise"],
)
def test_no_hand_returns_none(array: np.ndarray) -> None:
    assert recognize(jpeg_bytes(array)) == GestureResult(NO_GESTURE, 0.0)


@pytest.mark.usefixtures("model_required")
def test_result_unpacks() -> None:
    label, score = recognize(public_fixture("Victory.jpg"))
    assert isinstance(score, float)
    assert label in GESTURES | {NO_GESTURE}


# --- input errors (no model needed: decoding happens first) -----------------


def test_empty_bytes_raises() -> None:
    with pytest.raises(ValueError):
        recognize(b"")


def test_garbage_bytes_raises() -> None:
    with pytest.raises(ValueError):
        recognize(b"not a jpeg")


def test_truncated_jpeg_raises() -> None:
    with pytest.raises(ValueError):
        recognize(public_fixture("Victory.jpg")[:200])


def test_non_bytes_raises() -> None:
    with pytest.raises(ValueError):
        recognize("Victory.jpg")  # type: ignore[arg-type]


# --- model loading ----------------------------------------------------------


@pytest.mark.usefixtures("fresh_recognizer")
def test_missing_model_raises_helpful_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(MODEL_PATH_ENV, str(tmp_path / "nope.task"))
    with pytest.raises(FileNotFoundError, match="download_model.py"):
        recognize(public_fixture("Victory.jpg"))


@pytest.mark.usefixtures("model_required", "fresh_recognizer")
def test_singleton_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    original = mp.tasks.vision.GestureRecognizer.create_from_options
    calls: list[object] = []

    def spy(options: object) -> object:
        calls.append(options)
        return original(options)

    monkeypatch.setattr(mp.tasks.vision.GestureRecognizer, "create_from_options", spy)
    image = public_fixture("Victory.jpg")
    recognize(image)
    recognize(image)
    assert len(calls) == 1
    assert get_recognizer() is get_recognizer()


# --- hand selection (pure, fake categories) ---------------------------------


def _cat(name: str, score: float) -> SimpleNamespace:
    return SimpleNamespace(category_name=name, score=score)


@pytest.mark.parametrize(
    ("hands", "expected"),
    [
        ([], GestureResult(NO_GESTURE, 0.0)),
        ([[_cat("None", 0.95)], [_cat("Thumb_Up", 0.70)]], GestureResult("Thumb_Up", 0.70)),
        ([[_cat("Victory", 0.6)], [_cat("Open_Palm", 0.8)]], GestureResult("Open_Palm", 0.8)),
        ([[_cat("None", 0.9)]], GestureResult(NO_GESTURE, 0.9)),
        ([[], [_cat("Victory", 0.7)]], GestureResult("Victory", 0.7)),
    ],
    ids=["no-hands", "gesture-beats-none", "higher-score", "only-none", "empty-inner"],
)
def test_pick_best(hands: list[list[SimpleNamespace]], expected: GestureResult) -> None:
    assert gesture._pick_best(hands) == expected


# --- decoding ---------------------------------------------------------------


def test_exif_orientation_applied() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90 CW to display
    data = jpeg_bytes(np.random.default_rng(1).integers(0, 256, (480, 640, 3), dtype=np.uint8), exif=exif)
    assert gesture._decode(data).shape == (640, 480, 3)


# --- CLI --------------------------------------------------------------------


@pytest.mark.usefixtures("model_required")
def test_cli_prints_result(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([str(PUBLIC / "Victory.jpg")]) == 0
    assert "Victory.jpg: Victory" in capsys.readouterr().out
