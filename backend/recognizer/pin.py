"""Gesture-PIN state machine (Task 3).

Pure logic, no I/O. The Lambda handler (Task 4) loads a ``PinState`` from
DynamoDB, calls ``step()`` once per received image, stores the returned state,
and acts on the ``Decision``. The caller supplies ``now`` (epoch seconds), so
every transition is deterministic and unit-testable.

Rules, per observation (one button press -> one photo -> one gesture):

- During an active lockout the observation is not evaluated: ``LOCKOUT``.
- No hand, an unknown label, or a score below ``accept_score``: ``RETRY``;
  the state does not change and no failure is counted (a blurry photo must
  not lock anyone out).
- Progress goes stale after ``step_timeout`` seconds between accepted steps;
  the current gesture is then matched against the start of the sequence.
- The expected next gesture: ``PROGRESS``, or ``UNLOCK`` when it completes
  the sequence (failures reset).
- Any other recognized gesture: ``DENY``; progress resets to the start and a
  failure is counted. Reaching ``max_failures`` starts a lockout of
  ``lockout_seconds``; its expiry clears the failure count.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, NamedTuple

from .gesture import GESTURES

DEFAULT_SEQUENCE: tuple[str, ...] = ("Victory", "Thumb_Up", "Open_Palm")

# Environment variables read by config_from_env (set on the Lambda in Task 4).
SEQUENCE_ENV = "PIN_SEQUENCE"  # comma-separated, e.g. "Victory,Thumb_Up,Open_Palm"
ACCEPT_SCORE_ENV = "PIN_ACCEPT_SCORE"
STEP_TIMEOUT_ENV = "PIN_STEP_TIMEOUT"
MAX_FAILURES_ENV = "PIN_MAX_FAILURES"
LOCKOUT_SECONDS_ENV = "PIN_LOCKOUT_SECONDS"


class Decision(str, Enum):
    """Outcome of one observation. str-valued for JSON payloads and logs."""

    UNLOCK = "unlock"  # sequence completed: open the lock
    PROGRESS = "progress"  # correct gesture, more steps to go
    DENY = "deny"  # wrong gesture: progress reset, failure counted
    LOCKOUT = "lockout"  # too many failures: observations ignored for a while
    RETRY = "retry"  # no hand / low confidence: state unchanged, try again


@dataclass(frozen=True)
class PinConfig:
    """Validated, immutable policy for the lock."""

    sequence: tuple[str, ...] = DEFAULT_SEQUENCE
    accept_score: float = 0.6  # min MediaPipe score to trust a gesture
    step_timeout: float = 15.0  # max seconds between accepted steps
    max_failures: int = 5  # wrong gestures allowed before lockout
    lockout_seconds: float = 60.0

    def __post_init__(self) -> None:
        if not self.sequence:
            raise ValueError("sequence must not be empty")
        unknown = [g for g in self.sequence if g not in GESTURES]
        if unknown:
            raise ValueError(f"unknown gestures in sequence: {unknown}; allowed: {sorted(GESTURES)}")
        if not 0.0 < self.accept_score <= 1.0:
            raise ValueError(f"accept_score must be in (0, 1], got {self.accept_score}")
        if self.step_timeout <= 0:
            raise ValueError(f"step_timeout must be positive, got {self.step_timeout}")
        if self.max_failures < 1:
            raise ValueError(f"max_failures must be >= 1, got {self.max_failures}")
        if self.lockout_seconds <= 0:
            raise ValueError(f"lockout_seconds must be positive, got {self.lockout_seconds}")


@dataclass(frozen=True)
class PinState:
    """Per-lock state, small and flat so it maps 1:1 onto a DynamoDB item."""

    position: int = 0  # index of the next expected gesture in the sequence
    failures: int = 0  # consecutive wrong gestures since the last unlock/lockout
    last_step_at: float = 0.0  # epoch seconds of the last accepted step (0 = none)
    lockout_until: float = 0.0  # epoch seconds; 0 = not locked out

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "failures": self.failures,
            "last_step_at": self.last_step_at,
            "lockout_until": self.lockout_until,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PinState:
        """Build from a stored item; numbers are coerced (DynamoDB returns Decimal)."""
        return cls(
            position=int(data.get("position", 0)),
            failures=int(data.get("failures", 0)),
            last_step_at=float(data.get("last_step_at", 0.0)),
            lockout_until=float(data.get("lockout_until", 0.0)),
        )


class StepResult(NamedTuple):
    state: PinState
    decision: Decision


def step(state: PinState, config: PinConfig, gesture: str, score: float, now: float) -> StepResult:
    """Advance the state machine with one observation. Pure: returns a new state."""
    if now < state.lockout_until:
        return StepResult(state, Decision.LOCKOUT)
    if state.lockout_until:  # lockout just expired: clean slate
        state = replace(state, lockout_until=0.0, failures=0, position=0)

    if gesture not in GESTURES or score < config.accept_score:
        return StepResult(state, Decision.RETRY)

    if state.position > 0 and now - state.last_step_at > config.step_timeout:
        state = replace(state, position=0)  # stale progress: start over

    if gesture == config.sequence[state.position]:
        position = state.position + 1
        if position == len(config.sequence):
            return StepResult(
                replace(state, position=0, failures=0, last_step_at=now), Decision.UNLOCK
            )
        return StepResult(replace(state, position=position, last_step_at=now), Decision.PROGRESS)

    failures = state.failures + 1
    if failures >= config.max_failures:
        return StepResult(
            PinState(position=0, failures=0, last_step_at=0.0, lockout_until=now + config.lockout_seconds),
            Decision.LOCKOUT,
        )
    return StepResult(replace(state, position=0, failures=failures), Decision.DENY)


def config_from_env(env: Mapping[str, str] | None = None) -> PinConfig:
    """Build a PinConfig from environment variables; unset ones keep the defaults."""
    env = os.environ if env is None else env
    kwargs: dict[str, Any] = {}
    raw_sequence = env.get(SEQUENCE_ENV)
    if raw_sequence is not None:
        kwargs["sequence"] = tuple(g.strip() for g in raw_sequence.split(",") if g.strip())
    for key, name, cast in (
        ("accept_score", ACCEPT_SCORE_ENV, float),
        ("step_timeout", STEP_TIMEOUT_ENV, float),
        ("max_failures", MAX_FAILURES_ENV, int),
        ("lockout_seconds", LOCKOUT_SECONDS_ENV, float),
    ):
        raw = env.get(name)
        if raw is not None:
            try:
                kwargs[key] = cast(raw)
            except ValueError as err:
                raise ValueError(f"{name} must be a {cast.__name__}, got {raw!r}") from err
    return PinConfig(**kwargs)
