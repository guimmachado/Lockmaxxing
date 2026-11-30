"""Run the analysis bridge against a real MQTT broker (paho).

This is the thin adapter around ``Analyzer``: it owns the paho client, routes
/request and /image messages into the analyzer, and sweeps timeouts. TLS/mTLS is
optional and off by default, so the whole pipeline is runnable now against a
plaintext broker; when the device certificates arrive, pass --ca-cert/
--client-cert/--client-key and nothing else changes.

Usage (plaintext, local broker):
    python -m bridge.service --broker localhost --port 1883

Usage (mTLS, once certs exist):
    python -m bridge.service --broker <host> --port 8883 \
        --ca-cert ca.crt --client-cert client.crt --client-key client.key \
        --authorized Victory --min-score 0.6 [--hmac-secret <64hex>]

Run from the backend/ directory (so `recognizer` and `bridge` import).
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time

from . import protocol
from .analyzer import DEFAULT_MIN_SCORE, Analyzer
from .mqtt import add_tls_args, make_client

logger = logging.getLogger("bridge.service")


def _default_recognize(jpeg: bytes) -> tuple[str, float]:
    # Imported lazily so protocol/analyzer tests never need MediaPipe installed.
    from recognizer import recognize

    return tuple(recognize(jpeg))  # GestureResult -> (gesture, score)


def build_client(broker: str, port: int, analyzer: Analyzer, *, client_id: str,
                 ca_cert: str | None, client_cert: str | None, client_key: str | None,
                 insecure: bool):
    client = make_client(client_id, ca_cert=ca_cert, client_cert=client_cert,
                         client_key=client_key, insecure=insecure)

    def on_connect(c, _userdata, _flags, reason_code, _props):
        if reason_code.is_failure:
            logger.error("MQTT connect failed: %s", reason_code)
            return
        logger.info("connected to %s:%d", broker, port)
        c.subscribe(protocol.TOPIC_REQUEST, qos=1)
        c.subscribe(protocol.TOPIC_IMAGE, qos=1)

    def on_message(_c, _userdata, msg):
        try:
            if msg.topic == protocol.TOPIC_REQUEST:
                analyzer.on_request(msg.payload)
            elif msg.topic == protocol.TOPIC_IMAGE:
                analyzer.on_image(msg.payload)
        except Exception:  # never let one bad message kill the loop
            logger.exception("error handling message on %s", msg.topic)

    client.on_connect = on_connect
    client.on_message = on_message
    # paho publishes from its own loop thread; Analyzer.publish just calls this.
    analyzer.publish = lambda topic, payload: client.publish(topic, payload, qos=1)
    return client


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="LockMaxxing firmware-protocol analysis bridge")
    p.add_argument("--broker", default="localhost")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--client-id", default="lockmaxxing-analyzer")
    p.add_argument("--authorized", nargs="+", default=["Victory"],
                   help="gesture names that unlock (space-separated)")
    p.add_argument("--min-score", type=float, default=DEFAULT_MIN_SCORE)
    p.add_argument("--hmac-secret", default=None, metavar="HEX",
                   help="64-char hex; if set, unsigned/bad-signature images are rejected")
    add_tls_args(p)
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    analyzer = Analyzer(
        recognize=_default_recognize,
        publish=lambda *_: None,  # replaced in build_client once the client exists
        authorized=frozenset(args.authorized),
        min_score=args.min_score,
        hmac_secret=bytes.fromhex(args.hmac_secret) if args.hmac_secret else None,
    )
    client = build_client(
        args.broker, args.port, analyzer, client_id=args.client_id,
        ca_cert=args.ca_cert, client_cert=args.client_cert, client_key=args.client_key,
        insecure=args.insecure,
    )

    stop = threading.Event()

    def sweeper():
        while not stop.wait(2.0):
            analyzer.sweep_timeouts()

    try:
        client.connect(args.broker, args.port, keepalive=60)
    except OSError as err:
        logger.error("could not connect to %s:%d: %s", args.broker, args.port, err)
        return 1

    threading.Thread(target=sweeper, daemon=True).start()
    logger.info("authorized=%s min_score=%.2f hmac=%s",
                sorted(args.authorized), args.min_score, "on" if args.hmac_secret else "off")
    try:
        client.loop_forever()
    except KeyboardInterrupt:
        logger.info("shutting down")
    finally:
        stop.set()
        client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
