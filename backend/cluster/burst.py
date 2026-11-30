"""Gesture-password decision for one burst (pure logic, no I/O).

The firmware's burst mode takes N photos ~3 s apart (default 3) and wants one
answer. A user's password is their enrolled slots in order, so a burst is one
password attempt: photo 1 must show the user's 1st sign, photo 2 the 2nd, and
so on. The lock opens only if every photo matches, in order, and the user has
exactly N signs registered.

Per photo, the shown sign is decided like in single-shot mode (``sequence``):
the closest user wins unless another user's sign is nearly as close
(ambiguous), and of that user's slots, those within ``margin`` of the closest
one count as shown (a password may repeat a sign).

The attempt is logged for the user most photos point to, so people see their
own failed attempts ("Photo 2 of 3: showed slot 3, expected slot 2"). Bursts
in which no photo shows a known sign are logged for nobody.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from .sequence import Candidate


@dataclass(frozen=True)
class Photo:
    """What one photo of the burst shows."""

    user_id: str | None = None  # identified user (None: no hand, no match or ambiguous)
    slots: frozenset[str] = frozenset()  # that user's slots it shows
    distance: float | None = None  # to the closest sign of any user
    hand: bool = True


@dataclass(frozen=True)
class BurstOutcome:
    kind: str  # unlock | wrong_sign | incomplete_password | no_hand | no_match | no_users
    device: str  # approved | denied
    user_id: str | None = None
    slot: str | None = None  # the expected slot of the first failing photo (log "Gesture #")
    details: str = ""
    photos: tuple[Photo, ...] = field(default_factory=tuple)

    @property
    def status(self) -> str:
        return "Success" if self.kind == "unlock" else "Failed"


def read_photo(candidates: Sequence[Candidate] | None, *, threshold: float, margin: float) -> Photo:
    if candidates is None:
        return Photo(hand=False)
    if not candidates:
        return Photo()
    best = min(candidates, key=lambda c: c.distance)
    if best.distance > threshold:
        return Photo(distance=best.distance)
    per_user: dict[str, float] = {}
    for c in candidates:
        per_user[c.user_id] = min(per_user.get(c.user_id, float("inf")), c.distance)
    ranked = sorted((d, u) for u, d in per_user.items())
    if len(ranked) > 1 and ranked[1][0] <= threshold and ranked[1][0] - ranked[0][0] < margin:
        return Photo(distance=best.distance)  # ambiguous between two people
    slots = frozenset(c.slot for c in candidates
                      if c.user_id == best.user_id and c.distance <= threshold and c.distance - best.distance < margin)
    return Photo(best.user_id, slots, best.distance)


def decide_burst(photo_candidates: Sequence[Sequence[Candidate] | None], sequences: Mapping[str, Sequence[str]],
                 *, threshold: float, margin: float) -> BurstOutcome:
    """``photo_candidates[i]``: every enrolled sign's distance to photo i (None: no hand found)."""
    n = len(photo_candidates)
    photos = tuple(read_photo(c, threshold=threshold, margin=margin) for c in photo_candidates)
    if not any(sequences.values()):
        return BurstOutcome("no_users", "denied", details="No signs registered", photos=photos)

    votes: dict[str, list[float]] = {}
    for p in photos:
        if p.user_id is not None:
            votes.setdefault(p.user_id, []).append(p.distance or 0.0)
    if not votes:
        kind = "no_hand" if not any(p.hand for p in photos) else "no_match"
        return BurstOutcome(kind, "denied", details=kind.replace("_", " "), photos=photos)
    user = min(votes, key=lambda u: (-len(votes[u]), sum(votes[u])))
    seq = list(sequences.get(user, ()))

    if len(seq) != n:
        return BurstOutcome("incomplete_password", "denied", user, None,
                            f"{len(seq)} of {n} signs registered: register all {n} to unlock", photos)
    for i, (p, expected) in enumerate(zip(photos, seq)):
        if p.user_id == user and expected in p.slots:
            continue
        where = f"Photo {i + 1} of {n}"
        if not p.hand:
            why = f"{where}: no hand detected (expected slot {expected})"
        elif p.user_id != user:
            why = f"{where}: sign not recognized (expected slot {expected})"
        else:
            why = f"{where}: showed slot {min(p.slots)}, expected slot {expected}"
        return BurstOutcome("wrong_sign", "denied", user, expected, why, photos)
    return BurstOutcome("unlock", "approved", user, None, f"Unlocked: slots {', '.join(seq)} matched in order", photos)
