"""Simulate the ESP32-S3 firmware's MQTT side, to test the backend without hardware.

Publishes a JPEG exactly like the firmware: a /request metadata message then the
image split into 2 KB chunks on /image, optionally HMAC-signed; then waits for
the /result and prints aprovado/reprovado. Mirror image of the real device, so a
green run here means the real firmware would get the same decision.

Usage (plaintext local broker):
    python -m bridge.firmware_sim --broker localhost --port 1883 tests/fixtures/public/Victory.jpg

Usage (mTLS):
    python -m bridge.firmware_sim --broker <host> --port 8883 \
        --ca-cert ca.crt --client-cert client.crt --client-key client.key \
        [--hmac-secret <64hex>] image.jpg
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import threading
import time
from pathlib import Path

from . import protocol
from .mqtt import add_tls_args, client_from_args

CHUNK = 2048  # firmware CONFIG_MQTT_CHUNK_SIZE


def publish_image(client, image_id: int, jpeg: bytes, secret: bytes | None = None,
                  burst_id: int | None = None, position: int | None = None) -> int:
    """Send one capture the way the firmware does; returns the number of chunks."""
    pieces = [jpeg[i : i + CHUNK] for i in range(0, len(jpeg), CHUNK)] or [b""]
    req = {"id": image_id, "size": len(jpeg), "chunks": len(pieces)}
    if burst_id is not None:
        req.update(burst_id=burst_id, position=position)
    if secret is not None:
        req["hmac"] = protocol.image_hmac_hex(secret, image_id, len(jpeg), len(pieces), jpeg)
    client.publish(protocol.TOPIC_REQUEST, json.dumps(req).encode(), qos=1)
    for idx, piece in enumerate(pieces):
        client.publish(protocol.TOPIC_IMAGE, struct.pack(">IHH", image_id, idx, len(pieces)) + piece, qos=1)
    return len(pieces)


def publish_burst(client, burst_id: int, first_image_id: int, jpegs: list[bytes], secret: bytes | None = None) -> None:
    """Send a burst the way the firmware's default mode does: N photos, same burst_id."""
    for position, jpeg in enumerate(jpegs):
        publish_image(client, first_image_id + position, jpeg, secret, burst_id=burst_id, position=position)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="ESP32 firmware MQTT simulator")
    p.add_argument("images", type=Path, nargs="+",
                   help="JPEG to send; several = one burst (firmware default mode), in order")
    p.add_argument("--broker", default="localhost")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--id", type=int, default=int(time.time()) & 0x7FFFFFFF, help="image id (uint32)")
    p.add_argument("--hmac-secret", default=None, metavar="HEX")
    p.add_argument("--burst-id", type=int, default=None, help="burst id (default: derived from --id)")
    p.add_argument("--timeout", type=float, default=10.0, help="seconds to wait for result (firmware: 10)")
    add_tls_args(p)
    args = p.parse_args(argv)

    jpegs = [path.read_bytes() for path in args.images]
    burst_id = (args.burst_id or (args.id & 0xFFFF) or 1) if len(jpegs) > 1 else None
    secret = bytes.fromhex(args.hmac_secret) if args.hmac_secret else None
    result: dict = {}
    done = threading.Event()
    subscribed = threading.Event()

    client = client_from_args("esp32-camera-sim", args)

    def on_connect(c, _u, _f, _rc, _p):
        c.subscribe(protocol.TOPIC_RESULT, qos=1)

    def on_subscribe(*_):
        subscribed.set()

    def on_message(_c, _u, msg):
        try:
            data = json.loads(msg.payload.decode())
        except ValueError:
            return
        mine = data.get("burst_id") == burst_id if burst_id is not None else data.get("id") == args.id
        if mine:
            result.update(data)
            done.set()

    client.on_connect, client.on_subscribe, client.on_message = on_connect, on_subscribe, on_message
    try:
        client.connect(args.broker, args.port, keepalive=60)
    except OSError as err:
        print(f"could not connect to {args.broker}:{args.port}: {err}", file=sys.stderr)
        return 1
    client.loop_start()
    subscribed.wait(10)

    if burst_id is None:
        chunks = publish_image(client, args.id, jpegs[0], secret)
        print(f"sent id={args.id} size={len(jpegs[0])}B chunks={chunks}{' signed' if secret else ''}; waiting...")
    else:
        publish_burst(client, burst_id, args.id, jpegs, secret)
        print(f"sent burst_id={burst_id}: {len(jpegs)} photos ({', '.join(x.name for x in args.images)}); waiting...")
    sent_at = time.time()

    ok = done.wait(args.timeout)
    client.loop_stop()
    client.disconnect()
    if not ok:
        print(f"no result within {args.timeout:.0f}s (firmware would time out -> stay locked)", file=sys.stderr)
        return 2
    key = "burst_id" if burst_id is not None else "id"
    print(f"result: {key}={result[key]} -> {result['resultado']} ({(time.time() - sent_at) * 1000:.0f} ms after sending)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
