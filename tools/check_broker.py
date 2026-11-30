"""Verify the deployed EC2 broker + bridge, acting as the device (no hardware).

Checks the broker port is reachable, then runs the firmware simulator over mTLS
against it: publishes a fixture JPEG and waits for the aprovado/reprovado result.
A green run means the real ESP32 (same certs) would get the same decision.

Usage (from repo root):
    python tools/check_broker.py --host <elastic-ip> [--image <jpeg>] [--gesture-approved]
"""

from __future__ import annotations

import argparse
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
CA = ROOT / "broker" / "certs" / "ca.crt"
CLIENT_CRT = ROOT / "hardwareFirmware" / "client.crt"
CLIENT_KEY = ROOT / "hardwareFirmware" / "client.key"
DEFAULT_IMAGE = BACKEND / "tests" / "fixtures" / "public" / "Victory.jpg"


def wait_port(host: str, port: int, timeout_s: float) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=5):
                return True
        except OSError:
            time.sleep(5)
    return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Verify the EC2 broker end-to-end")
    p.add_argument("--host", required=True, help="broker Elastic IP / hostname")
    p.add_argument("--port", type=int, default=8883)
    p.add_argument("--image", type=Path, default=DEFAULT_IMAGE)
    p.add_argument("--wait", type=float, default=600.0, help="seconds to wait for the broker to come up")
    args = p.parse_args(argv)

    for f in (CA, CLIENT_CRT, CLIENT_KEY, args.image):
        if not Path(f).is_file():
            sys.exit(f"missing required file: {f}")

    print(f"Waiting for {args.host}:{args.port} (user-data install can take ~5-8 min) ...")
    if not wait_port(args.host, args.port, args.wait):
        sys.exit(f"broker not reachable on {args.host}:{args.port} within {args.wait:.0f}s")
    print("Port open. Running the simulated device over mTLS ...")

    cmd = [
        sys.executable, "-m", "bridge.firmware_sim",
        "--broker", args.host, "--port", str(args.port),
        "--ca-cert", str(CA), "--client-cert", str(CLIENT_CRT), "--client-key", str(CLIENT_KEY),
        "--timeout", "45", str(args.image),
    ]
    # The bridge service may still be finishing its pip install; retry a few times.
    for attempt in range(1, 6):
        print(f"[attempt {attempt}] {args.image.name} ...")
        result = subprocess.run(cmd, cwd=str(BACKEND))
        if result.returncode == 0:
            return 0
        time.sleep(20)
    print("No result after retries — the bridge service may still be installing; "
          "re-run this in a few minutes or check the instance console log.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
