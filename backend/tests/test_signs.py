"""Tests for custom-sign features, matching and enrollment.

Pure tests use synthetic landmarks/descriptors (no model). The real-model tests
enroll users from augmented public sample photos and check that other signs,
including the same hand shape pointing the other way, are refused.
"""

from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image, ImageEnhance, ImageOps

from conftest import PUBLIC, jpeg_bytes
from signs import features as F
from signs.matcher import (
    EnrollmentError,
    MatchConfig,
    MatchDecision,
    SignTemplate,
    enroll,
    match,
)

RNG = np.random.default_rng(42)


def random_rotation(rng: np.random.Generator) -> np.ndarray:
    q, r = np.linalg.qr(rng.normal(size=(3, 3)))
    q *= np.sign(np.diag(r))
    if np.linalg.det(q) < 0:
        q[:, 0] *= -1
    return q


def synthetic_hand(seed: int = 0) -> tuple[np.ndarray, np.ndarray]:
    """A random but fixed (21, 3) world hand and an upright image hand."""
    rng = np.random.default_rng(seed)
    world = rng.normal(scale=0.03, size=(21, 3))
    image = np.zeros((21, 3))
    image[:, 0] = 0.5 + rng.normal(scale=0.02, size=21)
    image[:, 1] = 0.5 + rng.normal(scale=0.02, size=21)
    image[F.WRIST, :2] = (0.5, 0.8)
    image[F.MIDDLE_MCP, :2] = (0.5, 0.5)  # middle-finger base straight above the wrist
    return world, image


# --- feature invariances (pure) -------------------------------------------------


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_angles_invariant_to_rotation_scale_translation(seed: int) -> None:
    world, _ = synthetic_hand(seed)
    moved = 1.7 * world @ random_rotation(RNG).T + np.array([0.3, -0.2, 0.5])
    np.testing.assert_allclose(F.flexion_angles(moved), F.flexion_angles(world), atol=1e-9)
    np.testing.assert_allclose(F.spread_angles(moved), F.spread_angles(world), atol=1e-9)


def test_angles_invariant_to_mirroring() -> None:
    world, _ = synthetic_hand()
    mirrored = world * np.array([-1.0, 1.0, 1.0])
    np.testing.assert_allclose(F.flexion_angles(mirrored), F.flexion_angles(world), atol=1e-9)
    np.testing.assert_allclose(F.spread_angles(mirrored), F.spread_angles(world), atol=1e-9)


def test_orientation_up_down_and_mirror() -> None:
    _, up = synthetic_hand()
    np.testing.assert_allclose(F.orientation(up), [0.0, 1.0], atol=1e-9)

    down = up.copy()
    down[:, 1] = 1.0 - down[:, 1]  # flip vertically: hand now points down
    np.testing.assert_allclose(F.orientation(down), [0.0, -1.0], atol=1e-9)

    tilted = up.copy()
    tilted[F.MIDDLE_MCP, 0] = 0.6  # lean right
    mirrored = tilted.copy()
    mirrored[:, 0] = 1.0 - mirrored[:, 0]  # same lean to the left
    np.testing.assert_allclose(F.orientation(mirrored), F.orientation(tilted), atol=1e-9)


def test_descriptor_shape_and_distance() -> None:
    world, image = synthetic_hand()
    d = F.hand_features(world, image)
    assert d.shape == (F.FEATURE_DIM,)
    assert F.distance(d, d) == 0.0


@pytest.mark.parametrize(
    "bad",
    [np.zeros((20, 3)), np.zeros((21, 2)), np.full((21, 3), np.nan)],
    ids=["20-points", "2d", "nan"],
)
def test_bad_landmarks_raise(bad: np.ndarray) -> None:
    with pytest.raises(ValueError):
        F.flexion_angles(bad)


def test_distance_rejects_wrong_shape() -> None:
    with pytest.raises(ValueError):
        F.distance(np.zeros(3), np.zeros(3))


# --- matcher (pure, synthetic descriptors) --------------------------------------

A = np.zeros(F.FEATURE_DIM)
B = np.zeros(F.FEATURE_DIM)
B[0] = 5.0  # far from A
CFG = MatchConfig(threshold=1.0, margin=0.2, consistency_limit=2.0, min_samples=3, max_samples=6)


def jitter(center: np.ndarray, n: int, scale: float = 0.1, seed: int = 0) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    return [center + rng.normal(scale=scale, size=F.FEATURE_DIM) / np.sqrt(F.FEATURE_DIM) for _ in range(n)]


def tmpl(user: str, center: np.ndarray, seed: int = 0) -> SignTemplate:
    return SignTemplate(user, tuple(jitter(center, 4, seed=seed)))


def test_match_correct_user() -> None:
    r = match(A + 0.05, [tmpl("alice", A), tmpl("bob", B)], CFG)
    assert r.decision is MatchDecision.MATCHED and r.approved
    assert r.user_id == "alice" and r.runner_up_id == "bob"


def test_match_unknown_sign_refused() -> None:
    far = np.full(F.FEATURE_DIM, 3.0)
    r = match(far, [tmpl("alice", A), tmpl("bob", B)], CFG)
    assert r.decision is MatchDecision.NO_MATCH and not r.approved


def test_match_halfway_between_users_is_ambiguous() -> None:
    near = A.copy()
    near[0] = 0.3
    other = A.copy()
    other[0] = 0.6  # second user only 0.3 away from the first
    r = match((near + other) / 2, [SignTemplate("u1", (near,)), SignTemplate("u2", (other,))], CFG)
    assert r.decision is MatchDecision.AMBIGUOUS and not r.approved


def test_match_no_hand_and_no_users() -> None:
    assert match(None, [tmpl("alice", A)], CFG).decision is MatchDecision.NO_HAND
    assert match(A, [], CFG).decision is MatchDecision.NO_USERS


def test_enroll_ok() -> None:
    res = enroll("alice", jitter(A, 5), [tmpl("bob", B)], CFG)
    assert res.ok and res.error is None
    assert len(res.template.samples) == 5


def test_enroll_too_few_after_no_hand() -> None:
    res = enroll("alice", [*jitter(A, 2), None, None], [], CFG)
    assert res.error is EnrollmentError.TOO_FEW_SAMPLES
    assert [r.index for r in res.rejected] == [2, 3]


def test_enroll_drops_outlier_photo() -> None:
    samples = [*jitter(A, 4), B]  # last photo shows a different sign
    res = enroll("alice", samples, [], CFG)
    assert res.ok
    assert len(res.template.samples) == 4
    assert [(r.index, r.reason) for r in res.rejected] == [(4, "inconsistent")]


def test_enroll_all_different_is_inconsistent() -> None:
    spread = [np.eye(F.FEATURE_DIM)[i] * 10 for i in range(4)]
    res = enroll("alice", spread, [], CFG)
    assert res.error is EnrollmentError.INCONSISTENT


def test_enroll_too_similar_to_other_user() -> None:
    res = enroll("carol", jitter(A, 4, seed=7), [tmpl("alice", A)], CFG)
    assert res.error is EnrollmentError.TOO_SIMILAR
    assert res.similar_to == "alice"


def test_reenroll_ignores_own_old_template() -> None:
    res = enroll("alice", jitter(A, 4, seed=3), [tmpl("alice", A)], CFG)
    assert res.ok


def test_enroll_too_many_samples() -> None:
    assert enroll("alice", jitter(A, 7), [], CFG).error is EnrollmentError.TOO_MANY_SAMPLES


def test_template_roundtrip() -> None:
    t = tmpl("alice", A)
    back = SignTemplate.from_dict(t.to_dict())
    assert back.user_id == "alice"
    np.testing.assert_allclose(np.stack(back.samples), np.stack(t.samples), atol=1e-6)


@pytest.mark.parametrize(
    "kwargs",
    [{"threshold": 0}, {"margin": -1}, {"consistency_limit": 0}, {"min_samples": 0}, {"min_samples": 5, "max_samples": 4}],
)
def test_invalid_config(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        MatchConfig(**kwargs)


# --- real model on augmented sample photos -------------------------------------


def _jpeg(img: Image.Image, quality: int = 80) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def variants(name: str) -> dict[str, bytes]:
    img = Image.open(PUBLIC / f"{name}.jpg").convert("RGB")
    grey = (128, 128, 128)
    w, h = img.size
    far = Image.new("RGB", (w, h), grey)
    small = img.resize((int(w * 0.75), int(h * 0.75)))
    far.paste(small, ((w - small.width) // 2, (h - small.height) // 2))
    return {
        "orig": _jpeg(img),
        "rot+10": _jpeg(img.rotate(10, fillcolor=grey)),
        "rot-10": _jpeg(img.rotate(-10, fillcolor=grey)),
        "gray": _jpeg(ImageOps.grayscale(img)),
        "far": _jpeg(far),
        "dark": _jpeg(ImageEnhance.Brightness(img).enhance(0.6)),
        "lowq": _jpeg(img, quality=25),
    }


ENROLL_AUGS = ("orig", "rot+10", "rot-10", "gray")
QUERY_AUGS = ("far", "dark", "lowq")


@pytest.fixture(scope="module")
def enrolled():
    from signs.pipeline import enroll_images

    templates = []
    for user, sign in (("alice", "Victory"), ("bob", "Thumb_Up")):
        v = variants(sign)
        res = enroll_images(user, [v[a] for a in ENROLL_AUGS], templates)
        assert res.ok, (user, res.error, res.rejected)
        templates.append(res.template)
    return templates


@pytest.mark.usefixtures("model_required")
@pytest.mark.parametrize("aug", QUERY_AUGS)
@pytest.mark.parametrize(("sign", "user"), [("Victory", "alice"), ("Thumb_Up", "bob")])
def test_real_enrolled_sign_unlocks(enrolled, sign: str, aug: str, user: str) -> None:
    from signs.pipeline import match_image

    r = match_image(variants(sign)[aug], enrolled)
    assert r.decision is MatchDecision.MATCHED, (r.decision, r.distance, r.runner_up_distance)
    assert r.user_id == user


@pytest.mark.usefixtures("model_required")
@pytest.mark.parametrize("sign", ["Pointing_Up", "Thumb_Down"])
def test_real_unenrolled_sign_refused(enrolled, sign: str) -> None:
    # Thumb_Down is bob's hand shape pointing the other way: must not open.
    from signs.pipeline import match_image

    r = match_image(variants(sign)["orig"], enrolled)
    assert not r.approved, (r.decision, r.user_id, r.distance)


@pytest.mark.usefixtures("model_required")
def test_real_duplicate_sign_rejected_at_enrollment(enrolled) -> None:
    from signs.pipeline import enroll_images

    v = variants("Victory")  # alice's sign
    res = enroll_images("carol", [v[a] for a in QUERY_AUGS], enrolled)
    assert res.error is EnrollmentError.TOO_SIMILAR
    assert res.similar_to == "alice"


@pytest.mark.usefixtures("model_required")
def test_real_no_hand_photo_counts_as_rejected() -> None:
    from signs.pipeline import describe, enroll_images

    blank = jpeg_bytes(np.full((480, 640, 3), 128, dtype=np.uint8))
    assert describe(blank) is None
    v = variants("Pointing_Up")
    res = enroll_images("dave", [v["orig"], v["rot+10"], blank, b"not a jpeg"], [])
    assert res.error is EnrollmentError.TOO_FEW_SAMPLES
    assert [(r.index, r.reason) for r in res.rejected] == [(2, "no_hand"), (3, "no_hand")]
