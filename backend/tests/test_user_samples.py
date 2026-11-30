"""Accuracy on the user's own photos in tests/fixtures/user/ (skipped if none).

Capture them with ``python tools/capture_samples.py``. Naming: ``<Gesture>_<n>.jpg``
for the 7 gestures, ``NoHand_<n>.jpg`` for shots without a hand.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from conftest import ACCEPT_SCORE, USER
from recognizer import GESTURES, NO_GESTURE, recognize

_NAME = re.compile(r"^(?P<label>.+)_(?P<n>\d+)\.jpe?g$", re.IGNORECASE)
NO_HAND_LABEL = "NoHand"


def _samples() -> list[object]:
    files = sorted(p for p in USER.glob("*") if p.is_file() and _NAME.match(p.name))
    if not files:
        return [pytest.param(None, marks=pytest.mark.skip(reason="no user samples; run tools\\capture_samples.py"))]
    return [pytest.param(p, id=p.name) for p in files]


@pytest.mark.usefixtures("model_required")
@pytest.mark.parametrize("path", _samples())
def test_user_sample(path: Path) -> None:
    label = _NAME.match(path.name).group("label")  # type: ignore[union-attr]
    gesture, score = recognize(path.read_bytes())
    if label == NO_HAND_LABEL:
        assert gesture == NO_GESTURE
        return
    if label not in GESTURES:
        pytest.fail(f"{path.name}: unknown label {label!r}; use one of {sorted(GESTURES)} or {NO_HAND_LABEL}")
    assert gesture == label, f"{path.name}: got {gesture} {score:.2f}"
    assert score >= ACCEPT_SCORE, f"{path.name}: score {score:.2f} < {ACCEPT_SCORE}"
