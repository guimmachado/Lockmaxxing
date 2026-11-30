"""Download the pinned MediaPipe gesture recognizer model and verify its SHA-256.

The model is a reproducible download, so it is gitignored (``*.task``). If the
file is already present with the right checksum, nothing is downloaded.

Usage:
    python tools/download_model.py [--dest PATH] [--force]
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Versioned path (float16/1), not "latest", so the checksum stays valid.
MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/"
    "gesture_recognizer/gesture_recognizer/float16/1/gesture_recognizer.task"
)
MODEL_SHA256 = "97952348cf6a6a4915c2ea1496b4b37ebabc50cbbf80571435643c455f2b0482"
MODEL_SIZE = 8_373_440  # bytes, informational
DEFAULT_DEST = ROOT / "backend" / "recognizer" / "models" / "gesture_recognizer.task"

_CHUNK = 1 << 16
_TIMEOUT_S = 60


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(dest: Path, force: bool = False) -> int:
    if dest.is_file() and not force:
        if sha256_file(dest) == MODEL_SHA256:
            print(f"Model already present and verified: {dest}")
            return 0
        print(f"Existing model at {dest} has a wrong checksum; downloading again.")

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    size = 0
    try:
        with urllib.request.urlopen(MODEL_URL, timeout=_TIMEOUT_S) as resp, part.open("wb") as out:
            for chunk in iter(lambda: resp.read(_CHUNK), b""):
                out.write(chunk)
                digest.update(chunk)
                size += len(chunk)
    except (urllib.error.URLError, OSError) as err:
        part.unlink(missing_ok=True)
        print(f"Download failed from {MODEL_URL}: {err}", file=sys.stderr)
        return 1

    actual = digest.hexdigest()
    if actual != MODEL_SHA256:
        part.unlink(missing_ok=True)
        print(
            f"Checksum mismatch for {MODEL_URL}\n  expected {MODEL_SHA256}\n  actual   {actual}",
            file=sys.stderr,
        )
        return 1

    os.replace(part, dest)
    print(f"Downloaded and verified {dest} ({size} bytes, sha256 {actual})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST, help=f"output path (default: {DEFAULT_DEST})")
    parser.add_argument("--force", action="store_true", help="download even if a verified copy exists")
    args = parser.parse_args()
    return download(args.dest, args.force)


if __name__ == "__main__":
    sys.exit(main())
