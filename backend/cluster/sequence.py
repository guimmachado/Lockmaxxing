"""Gesture-password decision at the door (pure logic, no I/O).

Each user registers up to 3 signs (slots 1, 2, 3); their password is their
enrolled slots in order. The device sends one capture every few seconds and
does not know who is in front of it, so every capture is matched against all
users' slots:

- Matches the user's next slot -> one step forward ("step"); the last one -> "unlock".
- Matches the user's first slot while mid-way -> start over at step 1 ("restart").
- Matches another of the user's slots -> wrong order, progress reset ("wrong_order").
- No hand, an unknown sign, or a near miss -> nobody's progress changes. This
  matters with captures every ~3 s: the hand moving between two signs must not
  reset anything.
- Close to two different users' signs -> "ambiguous", refused, nothing changes.

Progress expires after ``step_timeout_s`` without a step.

The device answer is "approved" only for "unlock" and "denied" only for
"wrong_order" (a real mistake); everything else is "neutral". Today's firmware
only knows aprovado/reprovado, so the gateway maps "neutral" to a configurable
word (default "reprovado").
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

NEAR_MISS_FACTOR = 1.5  # within 1.5x the threshold of a slot: "not close enough", logged for that user


@dataclass(frozen=True)
class Candidate:
    user_id: str
    slot: str
    distance: float


@dataclass(frozen=True)
class Progress:
    position: int = 0  # steps already done
    last_step_at: float = 0.0
    last_capture_at: float = 0.0


@dataclass(frozen=True)
class Outcome:
    kind: str  # unlock | step | restart | wrong_order | near_miss | ambiguous | no_hand | no_match | no_users | stale
    device: str  # approved | denied | neutral
    user_id: str | None = None
    slot: str | None = None
    distance: float | None = None
    step: int | None = None  # steps done after this capture
    steps_total: int | None = None
    expected_slot: str | None = None
    new_progress: Progress | None = None  # for user_id; None = unchanged

    @property
    def status(self) -> str:
        """'Success' / 'Failed' for the frontend log badge."""
        return "Success" if self.kind in ("unlock", "step", "restart") else "Failed"

    def details(self) -> str:
        n, s = self.steps_total, self.slot
        return {
            "unlock": f"Matched slot {s}: unlocked ({n} of {n})",
            "step": f"Matched slot {s} (step {self.step} of {n})",
            "restart": f"Matched slot {s}: sequence restarted (step 1 of {n})",
            "wrong_order": f"Wrong order: showed slot {s}, expected slot {self.expected_slot}",
            "near_miss": f"Sign not close enough to slot {s} (distance {self.distance:.2f})"
                         if self.distance is not None else "Sign not close enough",
            "ambiguous": "Too close to another user's sign; refused",
        }.get(self.kind, self.kind.replace("_", " "))


def decide(
    candidates: Sequence[Candidate] | None,
    sequences: Mapping[str, Sequence[str]],
    progress_of: Callable[[str], Progress],
    *,
    now: float,
    captured_at: float,
    threshold: float,
    margin: float,
    step_timeout_s: float,
) -> Outcome:
    """Decide one capture. ``candidates`` is None when no hand was found."""
    if candidates is None:
        return Outcome("no_hand", "neutral")
    if not candidates:
        return Outcome("no_users", "neutral")

    best = min(candidates, key=lambda c: c.distance)
    if best.distance > threshold:
        if best.distance <= threshold * NEAR_MISS_FACTOR:
            return Outcome("near_miss", "neutral", best.user_id, best.slot, best.distance)
        return Outcome("no_match", "neutral", distance=best.distance)

    # Identify the person: closest user, unless another user's sign is nearly as close.
    per_user: dict[str, list[Candidate]] = {}
    for c in candidates:
        per_user.setdefault(c.user_id, []).append(c)
    user_best = sorted((min(cs, key=lambda c: c.distance).distance, u) for u, cs in per_user.items())
    user = user_best[0][1]
    if len(user_best) > 1 and user_best[1][0] <= threshold and user_best[1][0] - user_best[0][0] < margin:
        return Outcome("ambiguous", "neutral", user, best.slot, best.distance)

    seq = list(sequences.get(user, ()))
    if not seq:
        return Outcome("no_users", "neutral")
    # The slots this capture shows: the user's closest slot, plus any slot about as
    # close (a password may repeat a sign). A different slot that is merely under
    # the threshold but clearly farther does not count.
    matched = sorted((c for c in per_user[user] if c.distance <= threshold), key=lambda c: c.distance)
    matched = [c for c in matched if c.distance - matched[0].distance < margin]
    matched_slots = {c.slot: c for c in matched}

    prog = progress_of(user)
    if captured_at < prog.last_capture_at:  # an older capture processed late by another worker
        return Outcome("stale", "neutral", user, matched[0].slot, matched[0].distance)
    position = prog.position if now - prog.last_step_at <= step_timeout_s else 0
    position = min(position, len(seq) - 1)
    expected = seq[position]
    n = len(seq)

    def progressed(pos: int, stepped: bool) -> Progress:
        return Progress(position=pos, last_step_at=now if stepped else prog.last_step_at,
                        last_capture_at=captured_at)

    if expected in matched_slots:
        c = matched_slots[expected]
        if position + 1 == n:
            return Outcome("unlock", "approved", user, c.slot, c.distance, n, n, expected, progressed(0, True))
        return Outcome("step", "neutral", user, c.slot, c.distance, position + 1, n, expected,
                       progressed(position + 1, True))
    if seq[0] in matched_slots:  # mid-way and showing the first sign again: start over
        c = matched_slots[seq[0]]
        return Outcome("restart", "neutral", user, c.slot, c.distance, 1, n, expected, progressed(1, True))
    c = matched[0]
    return Outcome("wrong_order", "denied", user, c.slot, c.distance, 0, n, expected, progressed(0, False))
