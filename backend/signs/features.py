"""Turn 21 hand landmarks into a pose descriptor for custom-sign matching.

Pure numpy, no MediaPipe: tests feed synthetic landmarks.

The descriptor is mostly joint angles, which by construction do not change
when the hand moves, gets closer or farther, rotates, or is mirrored (left vs
right hand). That makes the same sign comparable across sessions and cameras
(laptop webcam at enrollment, the ESP32's grayscale camera at unlock):

- 15 flexion angles: how bent each finger is at each of its 3 joints.
- 4 spread angles: how far apart neighbouring fingers are.
- 2 orientation values: which way the hand points in the image, so that a
  thumb pointing up and one pointing down are different signs. Mirror-safe
  (left/right tilt is ignored; up/down is kept).

Landmark indices follow MediaPipe's hand model: 0 = wrist, then 4 per finger
(thumb 1-4, index 5-8, middle 9-12, ring 13-16, pinky 17-20), base to tip.
"""

from __future__ import annotations

import numpy as np

NUM_LANDMARKS = 21
WRIST = 0
MIDDLE_MCP = 9
FINGERS: tuple[tuple[int, int, int, int], ...] = (
    (1, 2, 3, 4),  # thumb
    (5, 6, 7, 8),  # index
    (9, 10, 11, 12),  # middle
    (13, 14, 15, 16),  # ring
    (17, 18, 19, 20),  # pinky
)
NUM_FLEXION = 15
NUM_SPREAD = 4
NUM_ORIENTATION = 2
FEATURE_DIM = NUM_FLEXION + NUM_SPREAD + NUM_ORIENTATION

# Thumb up vs thumb down differs by 2.0 * weight, a 15-degree tilt by about
# 0.26 * weight. 2.0 separated signs best on the augmented sample photos
# (equal-error rate 3.8% vs 6.0% at 1.0); see tools/calibrate_signs.py.
ORIENTATION_WEIGHT = 2.0

_EPS = 1e-9


def _angle(a: np.ndarray, b: np.ndarray) -> float:
    """Angle in radians between vectors a and b; 0 if either has zero length."""
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na < _EPS or nb < _EPS:
        return 0.0
    return float(np.arccos(np.clip(np.dot(a, b) / (na * nb), -1.0, 1.0)))


def _check(points: np.ndarray, name: str) -> np.ndarray:
    arr = np.asarray(points, dtype=np.float64)
    if arr.shape != (NUM_LANDMARKS, 3):
        raise ValueError(f"{name} landmarks must have shape (21, 3), got {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} landmarks contain NaN or infinity")
    return arr


def flexion_angles(world: np.ndarray) -> np.ndarray:
    """15 bend angles: per finger, the angle between consecutive bones."""
    p = _check(world, "world")
    out = []
    for chain in FINGERS:
        joints = (WRIST, *chain)
        bones = [p[joints[k + 1]] - p[joints[k]] for k in range(4)]
        out.extend(_angle(bones[k], bones[k + 1]) for k in range(3))
    return np.array(out)


def spread_angles(world: np.ndarray) -> np.ndarray:
    """4 angles between the first segments of neighbouring fingers."""
    p = _check(world, "world")
    first = [p[chain[1]] - p[chain[0]] for chain in FINGERS]
    return np.array([_angle(first[k], first[k + 1]) for k in range(4)])


def orientation(image: np.ndarray) -> np.ndarray:
    """Direction wrist -> middle-finger base in the image, as (|x|, up).

    ``up`` is +1 when the hand points to the top of the image and -1 when it
    points down. ``|x|`` drops the left/right tilt so mirrored hands match.
    """
    p = _check(image, "image")
    v = p[MIDDLE_MCP, :2] - p[WRIST, :2]
    v = np.array([v[0], -v[1]])  # image y grows downwards; flip so +y is up
    n = np.linalg.norm(v)
    if n < _EPS:
        return np.zeros(2)
    v /= n
    return np.array([abs(v[0]), v[1]])


def hand_features(world: np.ndarray, image: np.ndarray) -> np.ndarray:
    """Full descriptor (21 values) for one hand."""
    return np.concatenate(
        [flexion_angles(world), spread_angles(world), ORIENTATION_WEIGHT * orientation(image)]
    )


def distance(a: np.ndarray, b: np.ndarray) -> float:
    """Euclidean distance between two descriptors (smaller = more alike)."""
    a, b = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    if a.shape != (FEATURE_DIM,) or b.shape != (FEATURE_DIM,):
        raise ValueError(f"descriptors must have shape ({FEATURE_DIM},)")
    return float(np.linalg.norm(a - b))
