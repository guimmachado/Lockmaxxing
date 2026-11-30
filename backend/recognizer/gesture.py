"""Recognize a hand gesture in a JPEG with the MediaPipe Gesture Recognizer.

``recognize(jpeg_bytes)`` returns the top gesture of the most confident hand as a
``GestureResult(gesture, score)``; with no hand it returns ``("None", 0.0)``.

The recognizer is a lazy module-level singleton: created on first use and reused,
so Lambda warm starts skip the model load. The model path comes from the
``GESTURE_MODEL_PATH`` env var, else ``recognizer/models/gesture_recognizer.task``
(download it with ``python tools/download_model.py``).

Images are decoded with Pillow (EXIF orientation, RGB conversion, headless).
This module never imports cv2 so the Lambda image can use a headless OpenCV.
"""

from __future__ import annotations

import io
import os
import threading
from pathlib import Path
from typing import Any, NamedTuple, Sequence

import mediapipe as mp
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

NO_GESTURE = "None"  # MediaPipe's category for "hand found, no known gesture"
GESTURES: frozenset[str] = frozenset(
    {"Closed_Fist", "Open_Palm", "Pointing_Up", "Thumb_Down", "Thumb_Up", "Victory", "ILoveYou"}
)
MODEL_PATH_ENV = "GESTURE_MODEL_PATH"
DEFAULT_MODEL_PATH = Path(__file__).resolve().parent / "models" / "gesture_recognizer.task"
MAX_HANDS = 2  # the hand pressing the button may also be in frame


class GestureResult(NamedTuple):
    gesture: str
    score: float


DEFAULT_DETECTION_CONFIDENCE = 0.5  # MediaPipe's default
# Custom-sign matching only needs the hand landmarks, not the canned gesture
# label, so it can detect hands more eagerly: at 0.3 the grayscale ESP32-style
# Victory sample is found, at 0.5 it is missed.
SIGN_DETECTION_CONFIDENCE = 0.3

_recognizers: dict[float, Any] = {}  # min detection confidence -> GestureRecognizer
_lock = threading.Lock()


def model_path() -> Path:
    """Model path from ``GESTURE_MODEL_PATH``, else the in-package default."""
    env = os.environ.get(MODEL_PATH_ENV)
    return Path(env) if env else DEFAULT_MODEL_PATH


def get_recognizer(min_confidence: float = DEFAULT_DETECTION_CONFIDENCE) -> mp.tasks.vision.GestureRecognizer:
    """Return the shared recognizer for this detection confidence, creating it on first call."""
    rec = _recognizers.get(min_confidence)
    if rec is None:
        with _lock:
            rec = _recognizers.get(min_confidence)
            if rec is None:
                path = model_path()
                if not path.is_file():
                    raise FileNotFoundError(
                        f"Gesture model not found at {path}. "
                        f"Run: python tools\\download_model.py (or set {MODEL_PATH_ENV})."
                    )
                options = mp.tasks.vision.GestureRecognizerOptions(
                    base_options=mp.tasks.BaseOptions(model_asset_path=str(path)),
                    running_mode=mp.tasks.vision.RunningMode.IMAGE,
                    num_hands=MAX_HANDS,
                    min_hand_detection_confidence=min_confidence,
                    min_hand_presence_confidence=min_confidence,
                )
                rec = mp.tasks.vision.GestureRecognizer.create_from_options(options)
                _recognizers[min_confidence] = rec
    return rec


def reset_recognizer() -> None:
    """Close and drop all shared recognizers (next call recreates them)."""
    with _lock:
        for rec in _recognizers.values():
            rec.close()
        _recognizers.clear()


def _decode(jpeg_bytes: bytes) -> np.ndarray:
    """Decode image bytes to an upright HxWx3 uint8 RGB array (no resizing)."""
    if not isinstance(jpeg_bytes, (bytes, bytearray, memoryview)):
        raise ValueError(f"expected image bytes, got {type(jpeg_bytes).__name__}")
    if len(jpeg_bytes) == 0:
        raise ValueError("empty image bytes")
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            img.load()
            upright = ImageOps.exif_transpose(img)
            rgb = upright.convert("RGB")
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as err:
        raise ValueError(f"could not decode image: {err}") from err
    return np.ascontiguousarray(np.asarray(rgb, dtype=np.uint8))


def _pick_best(hands: Sequence[Sequence[Any]]) -> GestureResult:
    """Pick the top category of the best hand; a real gesture beats a confident "None"."""
    tops = [hand[0] for hand in hands if hand]
    if not tops:
        return GestureResult(NO_GESTURE, 0.0)
    best = max(tops, key=lambda c: (c.category_name != NO_GESTURE, c.score))
    return GestureResult(str(best.category_name), float(best.score))


def recognize(jpeg_bytes: bytes) -> GestureResult:
    """Recognize the gesture in one image. Raises ValueError for bad image bytes."""
    rgb = _decode(jpeg_bytes)  # fail fast on bad input before loading the model
    image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
    result = get_recognizer().recognize(image)
    return _pick_best(result.gestures)


class HandObservation(NamedTuple):
    """One detected hand: 21 landmarks in two coordinate systems.

    ``world`` is metric 3D (meters, origin near the hand's center), so it does
    not depend on how far the hand is from the camera. ``image`` is normalized
    image coordinates (x, y in [0, 1], y pointing down), used for orientation.
    """

    world: np.ndarray  # shape (21, 3)
    image: np.ndarray  # shape (21, 3)
    handedness: str
    gesture: str
    gesture_score: float
    area: float  # bounding-box area in normalized image units


def detect_hands(jpeg_bytes: bytes, min_confidence: float = SIGN_DETECTION_CONFIDENCE) -> list[HandObservation]:
    """All hands in the image, largest (closest to the camera) first.

    Raises ValueError for bad image bytes.
    """
    rgb = _decode(jpeg_bytes)
    image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
    result = get_recognizer(min_confidence).recognize(image)

    hands: list[HandObservation] = []
    for i, world in enumerate(result.hand_world_landmarks):
        img = np.array([(p.x, p.y, p.z) for p in result.hand_landmarks[i]], dtype=np.float64)
        top = result.gestures[i][0] if i < len(result.gestures) and result.gestures[i] else None
        side = result.handedness[i][0].category_name if i < len(result.handedness) and result.handedness[i] else ""
        span = img[:, :2].max(axis=0) - img[:, :2].min(axis=0)
        hands.append(
            HandObservation(
                world=np.array([(p.x, p.y, p.z) for p in world], dtype=np.float64),
                image=img,
                handedness=str(side),
                gesture=str(top.category_name) if top else NO_GESTURE,
                gesture_score=float(top.score) if top else 0.0,
                area=float(span[0] * span[1]),
            )
        )
    hands.sort(key=lambda h: h.area, reverse=True)
    return hands
