"""Tests for cluster.sequence: the gesture-password decision at the door (pure logic)."""

from __future__ import annotations

import pytest

from cluster.sequence import NEAR_MISS_FACTOR, Candidate, Outcome, Progress, decide

T = 1.7
SEQS = {"alice": ["1", "2", "3"], "bob": ["1", "2"]}


class Door:
    """Feeds captures through decide() and keeps each user's progress, like the workers do."""

    def __init__(self, sequences=SEQS, timeout: float = 15.0) -> None:
        self.sequences, self.timeout = sequences, timeout
        self.progress: dict[str, Progress] = {}
        self.t = 1000.0

    def show(self, user: str | None, slot: str | None = None, distance: float = 0.4,
             others: list[Candidate] | None = None, gap: float = 3.0) -> Outcome:
        self.t += gap
        if user is None:
            cands = None
        else:
            cands = [Candidate(user, slot, distance)] + (others or [])
            # every other enrolled slot is far away
            cands += [Candidate(u, s, 3.0) for u, ss in self.sequences.items() for s in ss
                      if (u, s) != (user, slot) and not any(o.user_id == u and o.slot == s for o in others or [])]
        out = decide(cands, self.sequences, lambda u: self.progress.get(u, Progress()), now=self.t,
                     captured_at=self.t, threshold=T, margin=0.15, step_timeout_s=self.timeout)
        if out.new_progress is not None:
            self.progress[out.user_id] = out.new_progress
        return out


def test_full_sequence_unlocks() -> None:
    door = Door()
    kinds = [door.show("alice", s).kind for s in ("1", "2", "3")]
    assert kinds == ["step", "step", "unlock"]
    assert door.progress["alice"].position == 0  # ready for the next person


def test_device_answers() -> None:
    door = Door()
    assert [door.show("alice", s).device for s in ("1", "2", "3")] == ["neutral", "neutral", "approved"]
    assert door.show("alice", "3").device == "denied"  # slot 3 first: wrong order


def test_frontend_log_fields() -> None:
    door = Door()
    first = door.show("alice", "1")
    assert (first.status, first.details()) == ("Success", "Matched slot 1 (step 1 of 3)")
    door.show("alice", "2")
    last = door.show("alice", "3")
    assert (last.status, last.details()) == ("Success", "Matched slot 3: unlocked (3 of 3)")
    wrong = door.show("alice", "2")
    assert (wrong.status, wrong.details()) == ("Failed", "Wrong order: showed slot 2, expected slot 1")


def test_wrong_order_resets_progress() -> None:
    door = Door()
    door.show("alice", "1")
    out = door.show("alice", "3")
    assert out.kind == "wrong_order" and out.expected_slot == "2"
    assert door.progress["alice"].position == 0


def test_first_sign_again_restarts() -> None:
    door = Door()
    door.show("alice", "1")
    door.show("alice", "2")
    out = door.show("alice", "1")
    assert out.kind == "restart" and door.progress["alice"].position == 1
    assert [door.show("alice", s).kind for s in ("2", "3")] == ["step", "unlock"]


def test_no_hand_and_unknown_signs_do_not_reset() -> None:
    door = Door()
    door.show("alice", "1")
    assert door.show(None).kind == "no_hand"  # hand moving between signs
    assert door.show("alice", "2", distance=5.0).kind == "no_match"  # blurry, matches nothing
    assert [door.show("alice", s).kind for s in ("2", "3")] == ["step", "unlock"]


def test_near_miss_is_logged_but_changes_nothing() -> None:
    door = Door()
    door.show("alice", "1")
    out = door.show("alice", "2", distance=T * (1 + NEAR_MISS_FACTOR) / 2)
    assert out.kind == "near_miss" and out.user_id == "alice" and out.device == "neutral"
    assert out.status == "Failed" and "not close enough to slot 2" in out.details()
    assert door.progress["alice"].position == 1


def test_progress_expires() -> None:
    door = Door(timeout=10)
    door.show("alice", "1")
    out = door.show("alice", "2", gap=11)
    assert out.kind == "wrong_order"  # after the timeout the sequence starts again at slot 1


def test_users_progress_independently() -> None:
    door = Door()
    door.show("alice", "1")
    assert door.show("bob", "1").kind == "step"
    assert door.show("bob", "2").kind == "unlock"
    assert [door.show("alice", s).kind for s in ("2", "3")] == ["step", "unlock"]


def test_two_users_with_close_signs_is_ambiguous() -> None:
    door = Door()
    out = door.show("alice", "1", distance=0.5, others=[Candidate("bob", "1", 0.55)])
    assert out.kind == "ambiguous" and out.device == "neutral"
    assert "alice" not in door.progress


def test_duplicate_sign_in_own_password() -> None:
    """A password like A, A, B: the same sign matches two slots of the same user."""
    door = Door(sequences={"carol": ["1", "2", "3"]})
    same = [Candidate("carol", "2", 0.42)]  # slot 2 is the same sign as slot 1
    kinds = [door.show("carol", "1", others=same).kind, door.show("carol", "1", others=same).kind,
             door.show("carol", "3").kind]
    assert kinds == ["step", "step", "unlock"]


def test_closest_slot_decides_even_if_another_is_under_threshold() -> None:
    """Showing slot 3 when slot 1 is also (more loosely) under the threshold is still slot 3."""
    door = Door()
    door.show("alice", "1")
    loose_first = [Candidate("alice", "1", 1.6)]
    out = door.show("alice", "3", distance=0.3, others=loose_first)
    assert out.kind == "wrong_order" and out.slot == "3"


def test_partial_password_uses_enrolled_slots_only() -> None:
    door = Door(sequences={"dave": ["1", "3"]})  # slot 2 empty
    assert [door.show("dave", s).kind for s in ("1", "3")] == ["step", "unlock"]


def test_single_slot_unlocks_at_once() -> None:
    door = Door(sequences={"erin": ["2"]})
    assert door.show("erin", "2").kind == "unlock"


def test_late_capture_is_ignored() -> None:
    door = Door()
    door.show("alice", "1")
    late = decide([Candidate("alice", "2", 0.3)], SEQS, lambda u: door.progress[u], now=door.t + 1,
                  captured_at=door.t - 5, threshold=T, margin=0.15, step_timeout_s=15)
    assert late.kind == "stale" and late.new_progress is None


@pytest.mark.parametrize(("cands", "kind"), [(None, "no_hand"), ([], "no_users")])
def test_nothing_to_compare(cands, kind) -> None:
    out = decide(cands, {}, lambda u: Progress(), now=1, captured_at=1, threshold=T, margin=0.15, step_timeout_s=15)
    assert out.kind == kind and out.device == "neutral"
