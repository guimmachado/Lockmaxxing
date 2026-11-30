"""Recognize gestures in local images and print the label, score and timing.

Usage (from backend/):
    python -m recognizer.cli path/to/image.jpg [more.jpg ...]

Prints ``<file>: <Gesture> <score> (<ms> ms)`` per image; the model load time
goes to stderr (a rough Lambda cold-start estimate).
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from .gesture import get_recognizer, recognize


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m recognizer.cli",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("images", nargs="+", type=Path, help="image files (JPEG from the ESP32-CAM or similar)")
    # Task 3 adds --sequence here (feeds results into the PIN state machine).
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    start = time.perf_counter()
    try:
        get_recognizer()
    except FileNotFoundError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    print(f"model loaded in {(time.perf_counter() - start) * 1000:.0f} ms", file=sys.stderr)

    failed = False
    for path in args.images:
        try:
            data = path.read_bytes()
            start = time.perf_counter()
            gesture, score = recognize(data)
            elapsed_ms = (time.perf_counter() - start) * 1000
        except (OSError, ValueError) as err:
            print(f"{path.name}: error: {err}", file=sys.stderr)
            failed = True
            continue
        print(f"{path.name}: {gesture} {score:.2f} ({elapsed_ms:.0f} ms)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
