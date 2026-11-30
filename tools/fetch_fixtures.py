"""Fetch Google's public MediaPipe gesture samples as ESP32-like test fixtures.

Each source image is checked against a pinned SHA-256, center-cropped and resized
to 640x480 (OV2640 VGA), and saved as a quality-80 JPEG named ``<Gesture>.jpg``.
The outputs are committed, so tests never hit the network.

Usage:
    python tools/fetch_fixtures.py [--out DIR] [--force]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import sys
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = "https://storage.googleapis.com/mediapipe-tasks/gesture_recognizer/"
DEFAULT_OUT = ROOT / "backend" / "tests" / "fixtures" / "public"
VGA = (640, 480)
JPEG_QUALITY = 80
_TIMEOUT_S = 60

# source file -> (expected gesture, SHA-256 of the source file)
SAMPLES: dict[str, tuple[str, str]] = {
    "thumbs_up.jpg": ("Thumb_Up", "2aee0e3a69ba5f0d3287597e61d265f4f3ac2a44ccec198dddd2639b0c8ef7ba"),
    "thumbs_down.jpg": ("Thumb_Down", "080b589bf3b91ba10cc6c03645be3b5b491a8ca8c8f7d65b5f32c563ae266af9"),
    "victory.jpg": ("Victory", "6ac265f3ace6a6c4ac4a9079b63fcce4ab6517272afb1e430857f55ef324fde6"),
    "pointing_up.jpg": ("Pointing_Up", "f4a701316b63dd8fa56e622f2b3042766369ccc189f0d89513f803cd985b993b"),
}


def to_esp32_jpeg(data: bytes) -> bytes:
    """Upright RGB, scale + center-crop to exactly 640x480, re-encode at q80."""
    with Image.open(io.BytesIO(data)) as src:
        img = ImageOps.exif_transpose(src).convert("RGB")
    # Crop, don't letterbox: the palm detector misses hands that fill too little of the frame.
    img = ImageOps.fit(img, VGA, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=JPEG_QUALITY)
    return buf.getvalue()


def fetch(out: Path, force: bool = False) -> int:
    out.mkdir(parents=True, exist_ok=True)
    for source, (label, expected_sha) in SAMPLES.items():
        dest = out / f"{label}.jpg"
        if dest.is_file() and not force:
            print(f"  [skip]  {dest.name} (exists)")
            continue
        url = BASE_URL + source
        try:
            with urllib.request.urlopen(url, timeout=_TIMEOUT_S) as resp:
                data = resp.read()
        except (urllib.error.URLError, OSError) as err:
            print(f"Download failed from {url}: {err}", file=sys.stderr)
            return 1
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected_sha:
            print(f"Checksum mismatch for {url}\n  expected {expected_sha}\n  actual   {actual}", file=sys.stderr)
            return 1
        dest.write_bytes(to_esp32_jpeg(data))
        print(f"  [write] {dest.name} <- {source}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"output folder (default: {DEFAULT_OUT})")
    parser.add_argument("--force", action="store_true", help="rebuild fixtures that already exist")
    args = parser.parse_args()
    return fetch(args.out, args.force)


if __name__ == "__main__":
    sys.exit(main())
