"""Capture gesture photos from the laptop webcam as recognizer test fixtures.

Laptop-only tool: it uses GUI OpenCV (opencv-contrib-python) for the preview
window. It is never used in the Lambda image.

Steps through the 7 gestures plus a no-hand shot. In the preview window:
    SPACE  save a shot of the current gesture (several per gesture are fine)
    N/ENTER  next gesture
    Q/ESC  quit

Frames are center-cropped to 4:3, resized to 640x480 and saved as JPEG
(quality 80, like the ESP32-CAM) as ``<Gesture>_<n>.jpg``; existing files are
never overwritten. Fill a good part of the frame with your hand: small hands
are often not detected.

Usage:
    python tools/capture_samples.py [--out DIR] [--camera 0] [--quality 80]
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "backend" / "tests" / "fixtures" / "user"
VGA_W, VGA_H = 640, 480
STEPS = ["Thumb_Up", "Thumb_Down", "Victory", "Pointing_Up", "Closed_Fist", "Open_Palm", "ILoveYou", "NoHand"]
WINDOW = "Lockmaxxing capture"


def next_index(out: Path, gesture: str) -> int:
    """1 + the highest existing ``<gesture>_<n>.jpg`` index in ``out``."""
    pattern = re.compile(rf"^{re.escape(gesture)}_(\d+)\.jpe?g$", re.IGNORECASE)
    indices = [int(m.group(1)) for p in out.glob("*") if (m := pattern.match(p.name))]
    return max(indices, default=0) + 1


def to_vga(frame: Any) -> Any:
    """Center-crop a BGR frame to 4:3 and resize to 640x480 (mirrors ImageOps.fit)."""
    import cv2

    h, w = frame.shape[:2]
    if w * VGA_H > h * VGA_W:  # too wide: crop width
        new_w = h * VGA_W // VGA_H
        x0 = (w - new_w) // 2
        frame = frame[:, x0 : x0 + new_w]
    else:  # too tall: crop height
        new_h = w * VGA_H // VGA_W
        y0 = (h - new_h) // 2
        frame = frame[y0 : y0 + new_h, :]
    return cv2.resize(frame, (VGA_W, VGA_H), interpolation=cv2.INTER_AREA)


def capture(out: Path, camera: int, quality: int) -> int:
    import cv2  # imported here so --help works without opening (or installing) OpenCV

    out.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(camera, cv2.CAP_DSHOW)  # DirectShow opens fast on Windows
    if not cap.isOpened():
        cap.release()
        cap = cv2.VideoCapture(camera)
    if not cap.isOpened():
        print(f"Could not open camera {camera}.", file=sys.stderr)
        return 1

    try:
        step = 0
        while step < len(STEPS):
            gesture = STEPS[step]
            ok, frame = cap.read()
            if not ok:
                print("Camera stopped returning frames.", file=sys.stderr)
                return 1
            preview = frame.copy()  # overlay only on the preview, never the saved frame
            cv2.putText(
                preview, f"{gesture}: SPACE=save  N=next  Q=quit", (10, 30),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2, cv2.LINE_AA,
            )
            cv2.imshow(WINDOW, preview)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):  # Q / ESC
                break
            if key in (ord("n"), 13):  # N / ENTER
                step += 1
            elif key == ord(" "):
                path = out / f"{gesture}_{next_index(out, gesture)}.jpg"
                cv2.imwrite(str(path), to_vga(frame), [cv2.IMWRITE_JPEG_QUALITY, quality])
                print(f"saved {path}")
    finally:
        cap.release()
        cv2.destroyAllWindows()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"output folder (default: {DEFAULT_OUT})")
    parser.add_argument("--camera", type=int, default=0, help="camera index (default: 0)")
    parser.add_argument("--quality", type=int, default=80, help="JPEG quality 1-100 (default: 80)")
    args = parser.parse_args()
    if not 1 <= args.quality <= 100:
        parser.error("--quality must be between 1 and 100")
    return capture(args.out, args.camera, args.quality)


if __name__ == "__main__":
    sys.exit(main())
