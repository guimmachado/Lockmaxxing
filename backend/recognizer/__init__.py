"""Lockmaxxing recognizer: MediaPipe hand-gesture recognition (Task 2) and the
gesture-PIN state machine (Task 3). Task 4 wraps both in the Lambda handler.
"""

from __future__ import annotations

from .gesture import (
    DEFAULT_MODEL_PATH,
    GESTURES,
    MODEL_PATH_ENV,
    NO_GESTURE,
    GestureResult,
    HandObservation,
    detect_hands,
    get_recognizer,
    recognize,
    reset_recognizer,
)
from .pin import Decision, PinConfig, PinState, StepResult, config_from_env, step

__all__ = [
    "DEFAULT_MODEL_PATH",
    "GESTURES",
    "MODEL_PATH_ENV",
    "NO_GESTURE",
    "Decision",
    "GestureResult",
    "HandObservation",
    "PinConfig",
    "PinState",
    "StepResult",
    "config_from_env",
    "detect_hands",
    "get_recognizer",
    "recognize",
    "reset_recognizer",
    "step",
]
