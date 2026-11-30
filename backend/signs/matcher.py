"""Custom-sign enrollment and matching (pure logic on descriptors).

A user's sign is a ``SignTemplate``: the descriptors of several enrollment
photos. Matching a capture = nearest template (distance to a user is the
distance to their closest sample), accepted only if it is close enough AND
clearly closer than the next user, so a sign half-way between two users opens
for neither.

Enrollment rejects photos that disagree with the others (a different sign or
a bad detection) and signs that are too close to another user's, so two users
can never be confused with each other.

Default thresholds come from augmented sample photos (tools/calibrate_signs.py):
correct-user distances were <= 1.72 for 90% of queries, unknown signs were all
>= 1.86. They are configurable because they must be re-checked on real captures.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

import numpy as np

from .features import FEATURE_DIM, distance

DEFAULT_THRESHOLD = 1.7
DEFAULT_MARGIN = 0.15
DEFAULT_CONSISTENCY_LIMIT = 2.5  # a sample farther than this from the others is a different sign
MIN_SAMPLES = 3
MAX_SAMPLES = 10


@dataclass(frozen=True)
class MatchConfig:
    threshold: float = DEFAULT_THRESHOLD
    margin: float = DEFAULT_MARGIN
    consistency_limit: float = DEFAULT_CONSISTENCY_LIMIT
    min_samples: int = MIN_SAMPLES
    max_samples: int = MAX_SAMPLES

    def __post_init__(self) -> None:
        if self.threshold <= 0:
            raise ValueError(f"threshold must be positive, got {self.threshold}")
        if self.margin < 0:
            raise ValueError(f"margin must be >= 0, got {self.margin}")
        if self.consistency_limit <= 0:
            raise ValueError(f"consistency_limit must be positive, got {self.consistency_limit}")
        if not 1 <= self.min_samples <= self.max_samples:
            raise ValueError("need 1 <= min_samples <= max_samples")


@dataclass(frozen=True)
class SignTemplate:
    user_id: str
    samples: tuple[np.ndarray, ...]

    def __post_init__(self) -> None:
        if not self.samples:
            raise ValueError("a template needs at least one sample")
        for s in self.samples:
            if np.asarray(s).shape != (FEATURE_DIM,):
                raise ValueError(f"samples must have shape ({FEATURE_DIM},)")

    def distance_to(self, descriptor: np.ndarray) -> float:
        return min(distance(descriptor, s) for s in self.samples)

    def to_dict(self) -> dict:
        return {"user_id": self.user_id, "samples": [[round(float(v), 6) for v in s] for s in self.samples]}

    @classmethod
    def from_dict(cls, data: dict) -> SignTemplate:
        return cls(
            user_id=str(data["user_id"]),
            samples=tuple(np.array([float(v) for v in s], dtype=np.float64) for s in data["samples"]),
        )


class MatchDecision(str, Enum):
    MATCHED = "matched"  # unlock for user_id
    NO_HAND = "no_hand"  # nothing to compare
    NO_MATCH = "no_match"  # nearest sign is too far: unknown sign
    AMBIGUOUS = "ambiguous"  # close to two users' signs: refuse
    NO_USERS = "no_users"  # nobody enrolled yet


@dataclass(frozen=True)
class MatchResult:
    decision: MatchDecision
    user_id: str | None = None  # best candidate (set even when not MATCHED)
    distance: float | None = None
    runner_up_id: str | None = None
    runner_up_distance: float | None = None

    @property
    def approved(self) -> bool:
        return self.decision is MatchDecision.MATCHED


def match(descriptor: np.ndarray | None, templates: Sequence[SignTemplate], config: MatchConfig = MatchConfig()) -> MatchResult:
    """Decide which enrolled user (if any) this hand descriptor belongs to."""
    if descriptor is None:
        return MatchResult(MatchDecision.NO_HAND)
    if not templates:
        return MatchResult(MatchDecision.NO_USERS)

    ranked = sorted((t.distance_to(descriptor), t.user_id) for t in templates)
    best_d, best_id = ranked[0]
    second = ranked[1] if len(ranked) > 1 else None
    common = dict(
        user_id=best_id,
        distance=best_d,
        runner_up_id=second[1] if second else None,
        runner_up_distance=second[0] if second else None,
    )
    if best_d > config.threshold:
        return MatchResult(MatchDecision.NO_MATCH, **common)
    if second is not None and second[0] - best_d < config.margin:
        return MatchResult(MatchDecision.AMBIGUOUS, **common)
    return MatchResult(MatchDecision.MATCHED, **common)


class EnrollmentError(str, Enum):
    TOO_FEW_SAMPLES = "too_few_samples"  # fewer usable photos than min_samples
    TOO_MANY_SAMPLES = "too_many_samples"
    INCONSISTENT = "inconsistent"  # photos disagree: not one clear sign
    TOO_SIMILAR = "too_similar"  # another user's sign is too close


@dataclass(frozen=True)
class SampleRejection:
    index: int  # position in the submitted list
    reason: str  # "no_hand" | "inconsistent"


@dataclass(frozen=True)
class EnrollmentResult:
    template: SignTemplate | None
    error: EnrollmentError | None = None
    rejected: tuple[SampleRejection, ...] = ()
    similar_to: str | None = None  # user id, when error is TOO_SIMILAR
    similar_distance: float | None = None

    @property
    def ok(self) -> bool:
        return self.template is not None


def enroll(
    user_id: str,
    descriptors: Sequence[np.ndarray | None],
    others: Sequence[SignTemplate],
    config: MatchConfig = MatchConfig(),
) -> EnrollmentResult:
    """Build a user's template from enrollment photos (None = no hand found).

    ``others`` are the other users' templates (the user's own old template, if
    any, should be excluded by the caller so re-enrolling works).
    """
    if len(descriptors) > config.max_samples:
        return EnrollmentResult(None, EnrollmentError.TOO_MANY_SAMPLES)

    rejected: list[SampleRejection] = [
        SampleRejection(i, "no_hand") for i, d in enumerate(descriptors) if d is None
    ]
    usable = [(i, np.asarray(d, dtype=np.float64)) for i, d in enumerate(descriptors) if d is not None]
    if len(usable) < config.min_samples:
        return EnrollmentResult(None, EnrollmentError.TOO_FEW_SAMPLES, tuple(rejected))

    # Drop outliers: a photo whose median distance to the others is large is a
    # different sign (or a wrong detection). Needs >= 3 photos to judge.
    kept = usable
    if len(usable) >= 3:
        kept = []
        for i, d in usable:
            others_d = [distance(d, e) for j, e in usable if j != i]
            if float(np.median(others_d)) > config.consistency_limit:
                rejected.append(SampleRejection(i, "inconsistent"))
            else:
                kept.append((i, d))
    if len(kept) < config.min_samples:
        return EnrollmentResult(None, EnrollmentError.INCONSISTENT, tuple(sorted(rejected, key=lambda r: r.index)))

    # Uniqueness: no new photo may sit within the match threshold of another user.
    closest: tuple[float, str] | None = None
    for t in others:
        if t.user_id == user_id:
            continue
        d = min(t.distance_to(s) for _, s in kept)
        if closest is None or d < closest[0]:
            closest = (d, t.user_id)
    rej = tuple(sorted(rejected, key=lambda r: r.index))
    if closest is not None and closest[0] <= config.threshold + config.margin:
        return EnrollmentResult(None, EnrollmentError.TOO_SIMILAR, rej, similar_to=closest[1], similar_distance=closest[0])

    return EnrollmentResult(SignTemplate(user_id, tuple(d for _, d in kept)), None, rej)
