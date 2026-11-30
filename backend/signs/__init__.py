"""Custom hand signs: enroll a user's own sign from a few photos, then match captures.

``features`` (landmarks -> descriptor) and ``matcher`` (enroll/match) are pure
numpy; ``pipeline`` connects them to MediaPipe for JPEG input.
"""

from __future__ import annotations

from .features import FEATURE_DIM, distance, hand_features
from .matcher import (
    DEFAULT_MARGIN,
    DEFAULT_THRESHOLD,
    EnrollmentError,
    EnrollmentResult,
    MatchConfig,
    MatchDecision,
    MatchResult,
    SampleRejection,
    SignTemplate,
    enroll,
    match,
)

__all__ = [
    "DEFAULT_MARGIN",
    "DEFAULT_THRESHOLD",
    "FEATURE_DIM",
    "EnrollmentError",
    "EnrollmentResult",
    "MatchConfig",
    "MatchDecision",
    "MatchResult",
    "SampleRejection",
    "SignTemplate",
    "distance",
    "enroll",
    "hand_features",
    "match",
]
