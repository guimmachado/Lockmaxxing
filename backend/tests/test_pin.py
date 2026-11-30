"""Tests for recognizer.pin (gesture-PIN state machine). Pure logic, no model needed."""

from __future__ import annotations

from decimal import Decimal

import pytest

from recognizer import NO_GESTURE
from recognizer.pin import (
    ACCEPT_SCORE_ENV,
    LOCKOUT_SECONDS_ENV,
    MAX_FAILURES_ENV,
    SEQUENCE_ENV,
    STEP_TIMEOUT_ENV,
    Decision,
    PinConfig,
    PinState,
    config_from_env,
    step,
)

SEQ = ("Victory", "Thumb_Up", "Open_Palm")
CFG = PinConfig(sequence=SEQ, accept_score=0.6, step_timeout=15.0, max_failures=3, lockout_seconds=60.0)
OK = 0.9  # a confident score
T0 = 1_000.0


def run(gestures: list[str], *, state: PinState = PinState(), start: float = T0, gap: float = 1.0):
    """Feed confident gestures one second apart; return (final state, decisions)."""
    decisions: list[Decision] = []
    now = start
    for gesture in gestures:
        state, decision = step(state, CFG, gesture, OK, now)
        decisions.append(decision)
        now += gap
    return state, decisions


# --- happy path ---------------------------------------------------------------


def test_correct_sequence_unlocks() -> None:
    state, decisions = run(list(SEQ))
    assert decisions == [Decision.PROGRESS, Decision.PROGRESS, Decision.UNLOCK]
    assert state.position == 0
    assert state.failures == 0


def test_single_gesture_sequence_unlocks_immediately() -> None:
    cfg = PinConfig(sequence=("Closed_Fist",))
    _, decision = step(PinState(), cfg, "Closed_Fist", OK, T0)
    assert decision is Decision.UNLOCK


def test_unlock_resets_failures() -> None:
    state, _ = run(["Thumb_Down", *SEQ])  # one wrong, then the full sequence
    assert state.failures == 0


def test_can_unlock_twice_in_a_row() -> None:
    _, decisions = run([*SEQ, *SEQ])
    assert decisions[2] is Decision.UNLOCK
    assert decisions[5] is Decision.UNLOCK


# --- wrong gestures and lockout ----------------------------------------------


def test_wrong_gesture_denies_and_resets_progress() -> None:
    state, decisions = run(["Victory", "ILoveYou"])
    assert decisions == [Decision.PROGRESS, Decision.DENY]
    assert state.position == 0
    assert state.failures == 1


def test_wrong_gesture_mid_sequence_requires_full_restart() -> None:
    # After a deny, even the first gesture of the sequence must be shown again.
    _, decisions = run(["Victory", "Thumb_Down", *SEQ])
    assert decisions == [Decision.PROGRESS, Decision.DENY, *[Decision.PROGRESS] * 2, Decision.UNLOCK]


def test_max_failures_triggers_lockout() -> None:
    state, decisions = run(["Thumb_Down"] * 3)
    assert decisions == [Decision.DENY, Decision.DENY, Decision.LOCKOUT]
    assert state.lockout_until == pytest.approx(T0 + 2 * 1.0 + 60.0)
    assert state.position == 0


def test_observations_during_lockout_are_ignored() -> None:
    locked, _ = run(["Thumb_Down"] * 3)
    during = step(locked, CFG, SEQ[0], OK, locked.lockout_until - 1.0)
    assert during.decision is Decision.LOCKOUT
    assert during.state == locked  # unchanged, not even evaluated


def test_lockout_expiry_clears_failures_and_allows_unlock() -> None:
    locked, _ = run(["Thumb_Down"] * 3)
    state = locked
    now = locked.lockout_until  # now >= lockout_until: expired
    decisions = []
    for gesture in SEQ:
        state, decision = step(state, CFG, gesture, OK, now)
        decisions.append(decision)
        now += 1.0
    assert decisions[-1] is Decision.UNLOCK
    assert state.failures == 0
    assert state.lockout_until == 0.0


def test_failures_accumulate_across_separate_attempts() -> None:
    # 2 failures, a partial correct attempt, then 1 more failure -> lockout.
    _, decisions = run(["Thumb_Down", "Thumb_Down", "Victory", "ILoveYou"])
    assert decisions == [Decision.DENY, Decision.DENY, Decision.PROGRESS, Decision.LOCKOUT]


# --- retry (no hand / low confidence) ----------------------------------------


@pytest.mark.parametrize(
    ("gesture", "score"),
    [
        (NO_GESTURE, 0.0),
        (NO_GESTURE, 0.99),  # confident "no known gesture" is still a retry
        ("Victory", 0.59),  # below accept_score
        ("not-a-gesture", 0.99),  # defensive: unknown labels never count
    ],
)
def test_retry_leaves_state_unchanged(gesture: str, score: float) -> None:
    mid, _ = run(["Victory"])  # position 1
    result = step(mid, CFG, gesture, score, T0 + 1.0)
    assert result.decision is Decision.RETRY
    assert result.state == mid


def test_retry_does_not_extend_the_timeout_window() -> None:
    mid, _ = run(["Victory"])  # accepted at T0
    late = T0 + CFG.step_timeout + 5.0
    blurry = step(mid, CFG, "Thumb_Up", 0.1, late - 1.0)  # retry near the deadline
    assert blurry.decision is Decision.RETRY
    # The next confident gesture is past the timeout: matched from the start.
    result = step(blurry.state, CFG, "Thumb_Up", OK, late)
    assert result.decision is Decision.DENY  # Thumb_Up is not the first gesture


def test_score_at_threshold_is_accepted() -> None:
    _, decision = step(PinState(), CFG, "Victory", CFG.accept_score, T0)
    assert decision is Decision.PROGRESS


# --- step timeout -------------------------------------------------------------


def test_stale_progress_restarts_from_the_beginning() -> None:
    mid, _ = run(["Victory"])
    late = T0 + CFG.step_timeout + 0.1
    result = step(mid, CFG, "Victory", OK, late)  # matches position 0 again
    assert result.decision is Decision.PROGRESS
    assert result.state.position == 1


def test_step_exactly_at_timeout_still_counts() -> None:
    mid, _ = run(["Victory"])
    result = step(mid, CFG, "Thumb_Up", OK, T0 + CFG.step_timeout)
    assert result.decision is Decision.PROGRESS
    assert result.state.position == 2


def test_first_gesture_has_no_deadline() -> None:
    _, decision = step(PinState(), CFG, "Victory", OK, T0 + 1e6)
    assert decision is Decision.PROGRESS


# --- state serialization ------------------------------------------------------


def test_state_roundtrip() -> None:
    state = PinState(position=2, failures=1, last_step_at=T0, lockout_until=T0 + 60)
    assert PinState.from_dict(state.to_dict()) == state


def test_from_dict_coerces_dynamodb_decimals_and_fills_defaults() -> None:
    state = PinState.from_dict({"position": Decimal("2"), "last_step_at": Decimal("1000.5")})
    assert state == PinState(position=2, failures=0, last_step_at=1000.5, lockout_until=0.0)


# --- config validation --------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sequence": ()},
        {"sequence": ("Victory", "Jazz_Hands")},
        {"accept_score": 0.0},
        {"accept_score": 1.5},
        {"step_timeout": 0},
        {"max_failures": 0},
        {"lockout_seconds": 0},
    ],
    ids=["empty-seq", "unknown-gesture", "score-zero", "score-high", "timeout", "failures", "lockout"],
)
def test_invalid_config_raises(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        PinConfig(**kwargs)


def test_config_defaults_are_valid() -> None:
    PinConfig()  # must not raise


# --- config from environment --------------------------------------------------


def test_config_from_env_defaults_when_unset() -> None:
    assert config_from_env({}) == PinConfig()


def test_config_from_env_reads_all_values() -> None:
    cfg = config_from_env(
        {
            SEQUENCE_ENV: " Closed_Fist , ILoveYou ",
            ACCEPT_SCORE_ENV: "0.7",
            STEP_TIMEOUT_ENV: "10",
            MAX_FAILURES_ENV: "2",
            LOCKOUT_SECONDS_ENV: "120",
        }
    )
    assert cfg == PinConfig(
        sequence=("Closed_Fist", "ILoveYou"),
        accept_score=0.7,
        step_timeout=10.0,
        max_failures=2,
        lockout_seconds=120.0,
    )


def test_config_from_env_rejects_bad_number() -> None:
    with pytest.raises(ValueError, match=MAX_FAILURES_ENV):
        config_from_env({MAX_FAILURES_ENV: "two"})


def test_config_from_env_rejects_unknown_gesture() -> None:
    with pytest.raises(ValueError, match="Jazz_Hands"):
        config_from_env({SEQUENCE_ENV: "Victory,Jazz_Hands"})
