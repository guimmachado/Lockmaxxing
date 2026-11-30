"""Measure custom-sign distances on real photos and suggest a match threshold.

Put photos in one folder per sign (2+ JPEGs each), e.g. captures from the lock:

    samples/
      alice_fist/  1.jpg 2.jpg 3.jpg ...
      bob_peace/   1.jpg 2.jpg ...

For every photo it measures the distance to its own sign (the other photos of
that sign = "genuine") and to every other sign ("impostor"), like the matcher
does. A good threshold sits above most genuine distances and below all impostor
distances; the suggestion leaves a safety gap below the closest impostor
(a lock should rather ask for a retry than open for a stranger).

    python tools/calibrate_signs.py samples/
    python tools/calibrate_signs.py backend/tests/fixtures/public --augment   # one photo per sign

--augment builds variants of each photo (rotation, grayscale, distance,
darkness, compression), which is how the defaults were derived.
Run from the repo root; uses the backend's recognizer and signs packages.
"""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from signs.features import distance  # noqa: E402
from signs.matcher import DEFAULT_MARGIN, DEFAULT_THRESHOLD  # noqa: E402
from signs.pipeline import describe  # noqa: E402


def augment(jpeg: bytes) -> list[bytes]:
    from PIL import Image, ImageEnhance, ImageOps

    def enc(img, q=80):
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=q)
        return buf.getvalue()

    img = Image.open(io.BytesIO(jpeg)).convert("RGB")
    grey = (128, 128, 128)
    w, h = img.size
    far = Image.new("RGB", (w, h), grey)
    small = img.resize((int(w * 0.75), int(h * 0.75)))
    far.paste(small, ((w - small.width) // 2, (h - small.height) // 2))
    return [
        enc(img),
        enc(img.rotate(10, fillcolor=grey)),
        enc(img.rotate(-10, fillcolor=grey)),
        enc(img.rotate(20, fillcolor=grey)),
        enc(ImageOps.grayscale(img)),
        enc(far),
        enc(ImageEnhance.Brightness(img).enhance(0.6)),
        enc(img, q=25),
    ]


def load(folder: Path, do_augment: bool) -> dict[str, list[np.ndarray]]:
    signs: dict[str, list[np.ndarray]] = {}
    groups = [p for p in sorted(folder.iterdir()) if p.is_dir()]
    if do_augment and not groups:  # flat folder: one photo per sign
        groups = [folder]
    for group in groups:
        files = sorted(f for f in group.iterdir() if f.suffix.lower() in (".jpg", ".jpeg"))
        for f in files:
            key = f.stem if group == folder else group.name
            images = augment(f.read_bytes()) if do_augment else [f.read_bytes()]
            for jpeg in images:
                d = describe(jpeg)
                if d is None:
                    print(f"  no hand found: {f.relative_to(folder)}", file=sys.stderr)
                else:
                    signs.setdefault(key, []).append(d)
    return {k: v for k, v in signs.items() if len(v) >= 2}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Calibrate the custom-sign match threshold")
    p.add_argument("folder", type=Path)
    p.add_argument("--augment", action="store_true", help="generate variants of each photo")
    args = p.parse_args(argv)

    signs = load(args.folder, args.augment)
    if len(signs) < 2:
        print("Need at least 2 signs with 2+ usable photos each.", file=sys.stderr)
        return 1

    genuine, impostor = [], []
    for name, descs in signs.items():
        for i, d in enumerate(descs):
            own = [e for j, e in enumerate(descs) if j != i]
            genuine.append(min(distance(d, e) for e in own))
            for other, odescs in signs.items():
                if other != name:
                    impostor.append(min(distance(d, e) for e in odescs))
    g, im = np.array(genuine), np.array(impostor)

    print(f"signs: {len(signs)}  photos: {sum(len(v) for v in signs.values())}")
    print(f"genuine  (own sign):    median={np.median(g):.2f}  p90={np.percentile(g, 90):.2f}  max={g.max():.2f}")
    print(f"impostor (other signs): min={im.min():.2f}  p5={np.percentile(im, 5):.2f}  median={np.median(im):.2f}")
    suggested = round(float(min(im.min() - DEFAULT_MARGIN, max(np.percentile(g, 90), im.min() * 0.85))), 2)
    print(f"current threshold: {DEFAULT_THRESHOLD}  ->  suggested: {suggested}")
    print(f"  would accept {np.mean(g <= suggested):.0%} of genuine attempts, "
          f"{np.mean(im <= suggested):.0%} of impostor attempts")
    if im.min() <= np.percentile(g, 90):
        print("  WARNING: some signs overlap; ask users to pick more distinct signs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
