"""Gateway node: the device-facing coordinator between MQTT and the worker pool.

- Subscribes to the firmware's /request and /image topics, reassembles each
  chunked capture (stateful, so it lives in one place) and stores the JPEG in S3.
- Burst mode (firmware default): collects the N photos of a burst and queues
  ONE "burst" job with all of them; the worker's decision goes back to the
  device as {"burst_id", "resultado"}. A burst missing photos after
  ``burst_timeout_s`` is answered "reprovado".
- Single-shot mode: one "unlock" job per photo, answered as {"id", "resultado"}.

    python -m cluster.gateway --broker localhost --port 8883 --ca-cert ... --client-cert ... --client-key ...
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor

from bridge import protocol
from bridge.mqtt import add_tls_args, client_from_args
from bridge.protocol import ProtocolError, Reassembler

from .aws import Blobs, Queue
from .config import ClusterConfig
from .db import LockDb, new_id

logger = logging.getLogger("cluster.gateway")
PublishFn = Callable[[str, bytes], None]
SYS_CLIENTS = "$SYS/broker/clients/connected"  # published by Mosquitto every 10 s (sys_interval)
# Burst ids restart at 1 when the device reboots; a reboot plus the 30 s capture
# interval takes longer than this, so a reused id is never mistaken for a duplicate.
DONE_MEMORY_S = 20.0


class Gateway:
    def __init__(self, *, db: LockDb, blobs: Blobs, jobs: Queue, publish: PublishFn,
                 hmac_secret: bytes | None = None, now: Callable[[], float] = time.time,
                 timeout_s: float = protocol.DEFAULT_IMAGE_TIMEOUT_S,
                 executor: Executor | None = None, neutral_word: str = protocol.RESULT_REJECTED,
                 burst_size: int = 3, burst_timeout_s: float = 15.0) -> None:
        self.db, self.blobs, self.jobs, self.publish = db, blobs, jobs, publish
        self.hmac_secret, self.now = hmac_secret, now
        # Worker outcome -> firmware word. "neutral" (no hand, a correct intermediate
        # sign) needs a firmware value that does not sound the buzzer; until the
        # firmware has one, it falls back to "reprovado".
        self.words = {"approved": protocol.RESULT_APPROVED, "denied": protocol.RESULT_REJECTED,
                      "neutral": neutral_word}
        # S3 upload + SQS send take ~50-100 ms; doing them on a pool keeps the
        # MQTT loop free, so the single gateway does not cap the workers' throughput.
        self.executor = executor
        self._reassembler = Reassembler(timeout_s=timeout_s)
        self._lock = threading.Lock()  # paho callbacks vs dispatch threads vs the sweeper thread
        self.burst_size, self.burst_timeout_s = burst_size, burst_timeout_s
        self._bursts: dict[int, dict] = {}  # burst_id -> {"job_id", "started", "keys": {position: s3 key}}
        # Recently queued bursts: a duplicate photo (QoS 1 redelivery) must not open a
        # second burst whose timeout would send the device a stray answer later.
        self._done: dict[int, float] = {}
        self.queued = 0
        self.dropped = 0
        self.broker_connected = False
        self.device_clients: int | None = None

    def on_broker_clients(self, payload: bytes) -> None:
        """Mosquitto's $SYS client count (sent when it changes). The gateway itself is one
        of the clients, so the rest are lock devices (or a simulator)."""
        try:
            connected = int(payload.decode().strip())
        except (ValueError, UnicodeDecodeError):
            return
        self.device_clients = max(0, connected - 1)
        self.db.set_device_clients(self.device_clients, self.now())

    def report_presence(self) -> None:
        """Re-write the last known count while connected to the broker, so the web status
        can tell "broker up, nothing changed" from "broker or gateway down" (report goes stale)."""
        if self.broker_connected and self.device_clients is not None:
            self.db.set_device_clients(self.device_clients, self.now())

    def on_request(self, payload: bytes) -> None:
        try:
            meta = protocol.parse_request(payload)
        except ProtocolError as err:
            logger.warning("bad request dropped: %s", err)
            self.dropped += 1
            return
        with self._lock:
            self._reassembler.add_request(meta, self.now())

    def on_image(self, payload: bytes) -> None:
        try:
            image_id, index, total, data = protocol.parse_chunk(payload)
            with self._lock:
                meta = self._reassembler.add_chunk(image_id, index, total, data)
                jpeg = self._reassembler.take(meta.image_id) if meta else None
        except ProtocolError as err:
            logger.warning("bad chunk dropped: %s", err)
            self.dropped += 1
            return
        if meta is not None:
            if self.executor is None:
                self._dispatch(meta, jpeg)
            else:
                self.executor.submit(self._dispatch_logged, meta, jpeg, self.now())

    def _dispatch_logged(self, meta, jpeg: bytes, received: float) -> None:
        try:
            self._dispatch(meta, jpeg, received)
        except Exception:
            logger.exception("id=%d: could not queue capture", meta.image_id)

    def _dispatch(self, meta, jpeg: bytes, received: float | None = None) -> None:
        if self.hmac_secret is not None and not protocol.verify_hmac(self.hmac_secret, meta, jpeg):
            logger.warning("id=%d: bad or missing HMAC, rejecting", meta.image_id)
            if meta.burst_id is not None:
                with self._lock:
                    self._bursts.pop(meta.burst_id, None)
                self.publish(protocol.TOPIC_RESULT, protocol.burst_result_payload(meta.burst_id, approved=False))
            else:
                self.publish(protocol.TOPIC_RESULT, protocol.result_payload(meta.image_id, approved=False))
            return
        received = received if received is not None else self.now()
        if meta.burst_id is not None:
            self._add_to_burst(meta, jpeg, received)
            return
        job_id = new_id()
        key = f"captures/{job_id}.jpg"
        self.blobs.put(key, jpeg)
        self.db.touch_device(received)
        self.jobs.send({"type": "unlock", "job_id": job_id, "image_id": meta.image_id,
                        "s3_key": key, "received_at": received})
        self.queued += 1
        logger.info("id=%d queued as job %s (%d B)", meta.image_id, job_id, len(jpeg))

    def _add_to_burst(self, meta, jpeg: bytes, received: float) -> None:
        with self._lock:
            if received - self._done.get(meta.burst_id, float("-inf")) < DONE_MEMORY_S:
                logger.info("burst %d: duplicate photo %d ignored", meta.burst_id, meta.position)
                return
            burst = self._bursts.setdefault(meta.burst_id, {"job_id": new_id(), "started": received, "keys": {}})
            job_id = burst["job_id"]
        key = f"captures/{job_id}-{meta.position}.jpg"
        self.blobs.put(key, jpeg)
        self.db.touch_device(received)
        with self._lock:
            burst = self._bursts.get(meta.burst_id)
            if burst is None or burst["job_id"] != job_id:  # timed out meanwhile
                return
            burst["keys"][meta.position] = key
            if len(burst["keys"]) < self.burst_size:
                logger.info("burst %d: photo %d/%d stored", meta.burst_id, len(burst["keys"]), self.burst_size)
                return
            del self._bursts[meta.burst_id]
            self._done[meta.burst_id] = received
        keys = [burst["keys"][p] for p in sorted(burst["keys"])]
        self.jobs.send({"type": "burst", "job_id": job_id, "burst_id": meta.burst_id, "s3_keys": keys,
                        "received_at": received})
        self.queued += 1
        logger.info("burst %d queued as job %s (%d photos)", meta.burst_id, job_id, len(keys))

    def sweep_timeouts(self) -> None:
        now = self.now()
        with self._lock:
            expired = self._reassembler.sweep(now)
            late = [b for b, v in self._bursts.items() if now - v["started"] > self.burst_timeout_s]
            stale = [(b, self._bursts.pop(b)) for b in late]
            for b in [b for b, t in self._done.items() if now - t > DONE_MEMORY_S]:
                del self._done[b]
        for image_id in expired:
            logger.warning("id=%d: incomplete image timed out", image_id)
        for burst_id, burst in stale:
            logger.warning("burst %d: only %d/%d photos arrived; answering reprovado",
                           burst_id, len(burst["keys"]), self.burst_size)
            self.dropped += 1
            self.publish(protocol.TOPIC_RESULT, protocol.burst_result_payload(burst_id, approved=False))

    def forward_results_once(self, results: Queue, wait_s: int = 20) -> int:
        """Publish waiting worker decisions to the device. Returns how many were sent."""
        sent = 0
        for msg in results.receive(max_messages=10, wait_s=wait_s):
            body = msg.body
            if "burst_id" in body:
                self.publish(protocol.TOPIC_RESULT, protocol.burst_result_payload(
                    int(body["burst_id"]), approved=body.get("outcome") == "approved"))
                sent += 1
            elif "image_id" in body:
                word = self.words.get(body.get("outcome"), self.words["neutral"])
                self.publish(protocol.TOPIC_RESULT,
                             json.dumps({"id": int(body["image_id"]), "resultado": word}).encode())
                sent += 1
            results.delete(msg.receipt)
        return sent


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="LockMaxxing gateway (MQTT <-> worker queue)")
    p.add_argument("--broker", default="localhost")
    p.add_argument("--port", type=int, default=8883)
    p.add_argument("--hmac-secret", default=None, metavar="HEX")
    p.add_argument("--neutral-result", default=os.environ.get("LOCKMAXX_NEUTRAL_RESULT", protocol.RESULT_REJECTED),
                   help="firmware word for 'no decision yet' captures (default: reprovado)")
    p.add_argument("--burst-size", type=int, default=int(os.environ.get("LOCKMAXX_BURST_SIZE", "3")),
                   help="photos per burst (firmware CONFIG_LOCKMAXXING_BURST_COUNT, default 3)")
    add_tls_args(p)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    cfg = ClusterConfig.from_env()
    client = client_from_args("lockmaxxing-gateway", args)
    gw = Gateway(db=LockDb(cfg.table, region=cfg.region), blobs=Blobs(cfg.bucket, region=cfg.region),
                 jobs=Queue(cfg.jobs_queue_url, region=cfg.region),
                 publish=lambda topic, payload: client.publish(topic, payload, qos=1),
                 hmac_secret=bytes.fromhex(args.hmac_secret) if args.hmac_secret else None,
                 executor=ThreadPoolExecutor(max_workers=8, thread_name_prefix="dispatch"),
                 neutral_word=args.neutral_result, burst_size=args.burst_size)
    results = Queue(cfg.results_queue_url, region=cfg.region)

    def on_connect(c, _u, _f, reason_code, _p):
        if reason_code.is_failure:
            logger.error("MQTT connect failed: %s", reason_code)
            return
        c.subscribe(protocol.TOPIC_REQUEST, qos=1)
        c.subscribe(protocol.TOPIC_IMAGE, qos=1)
        c.subscribe(SYS_CLIENTS, qos=0)
        gw.broker_connected = True
        logger.info("connected to %s:%d", args.broker, args.port)

    def on_message(_c, _u, msg):
        try:
            if msg.topic == SYS_CLIENTS:
                gw.on_broker_clients(msg.payload)
            else:
                (gw.on_request if msg.topic == protocol.TOPIC_REQUEST else gw.on_image)(msg.payload)
        except Exception:  # never let one capture kill the MQTT loop
            logger.exception("error handling %s", msg.topic)

    def on_disconnect(*_):
        gw.broker_connected = False
        logger.warning("disconnected from the broker")

    client.on_connect, client.on_message, client.on_disconnect = on_connect, on_message, on_disconnect
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())

    def forwarder():
        while not stop.is_set():
            try:
                gw.forward_results_once(results, wait_s=10)
            except Exception:
                logger.exception("result forwarding failed; retrying")
                stop.wait(2)

    def sweeper():
        ticks = 0
        while not stop.wait(2.0):
            gw.sweep_timeouts()
            ticks += 1
            if ticks % 5 == 0:  # every 10 s
                try:
                    gw.report_presence()
                except Exception:
                    logger.exception("presence report failed")

    client.connect(args.broker, args.port, keepalive=60)
    threading.Thread(target=forwarder, daemon=True).start()
    threading.Thread(target=sweeper, daemon=True).start()
    client.loop_start()
    try:
        while not stop.wait(1.0):
            pass
    except KeyboardInterrupt:
        pass
    client.loop_stop()
    client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
