"""Load test the cluster with many simulated ESP32 devices; reports throughput,
latency, and how the work was spread across the workers.

Each simulated device is its own mTLS MQTT connection running the firmware
protocol in a closed loop: send a capture, wait for aprovado/reprovado, send the
next. So the measured throughput is what the cluster sustains at that
concurrency. Run it with 1, 2, 3 workers (tools/clusterctl.py scale N) to show
horizontal scaling; kill a worker mid-run (tools/clusterctl.py kill-worker) to
show that no capture is lost.

    python tools/load_test.py --clients 8 --duration 60 [--json results.json]
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import clusterctl as cluster_tool  # tools/clusterctl.py: state + credentials

ROOT = cluster_tool.ROOT
sys.path.insert(0, str(ROOT / "backend"))

from bridge import protocol  # noqa: E402
from bridge.firmware_sim import publish_image  # noqa: E402
from bridge.mqtt import make_client  # noqa: E402

CA = ROOT / "broker" / "certs" / "ca.crt"
CERT = ROOT / "hardwareFirmware" / "client.crt"
KEY = ROOT / "hardwareFirmware" / "client.key"
FIXTURES = ROOT / "backend" / "tests" / "fixtures" / "public"


class SimDevice(threading.Thread):
    def __init__(self, n: int, host: str, images: list[bytes], deadline: float, timeout: float) -> None:
        super().__init__(daemon=True)
        self.n, self.host, self.images, self.deadline, self.timeout = n, host, images, deadline, timeout
        self.latencies: list[float] = []
        self.timeouts = 0
        self.errors: list[str] = []
        self._waiting: dict[int, threading.Event] = {}

    def run(self) -> None:
        client = make_client(f"lockmaxx-load-{self.n}-{random.randrange(1 << 20)}",
                             ca_cert=str(CA), client_cert=str(CERT), client_key=str(KEY))
        subscribed = threading.Event()

        def on_message(_c, _u, msg):
            try:
                ev = self._waiting.get(json.loads(msg.payload)["id"])
            except (ValueError, KeyError, TypeError):
                return
            if ev:
                ev.set()

        client.on_connect = lambda c, *_: c.subscribe(protocol.TOPIC_RESULT, qos=1)
        client.on_subscribe = lambda *_: subscribed.set()
        client.on_message = on_message
        try:
            client.connect(self.host, 8883, keepalive=60)
        except OSError as err:
            self.errors.append(str(err))
            return
        client.loop_start()
        subscribed.wait(10)
        while time.time() < self.deadline:
            image_id = random.randrange(1, 1 << 31)
            ev = self._waiting[image_id] = threading.Event()
            started = time.time()
            publish_image(client, image_id, random.choice(self.images))
            if ev.wait(self.timeout):
                self.latencies.append(time.time() - started)
            else:
                self.timeouts += 1
            del self._waiting[image_id]
        client.loop_stop()
        client.disconnect()


def worker_split(state: dict, session, since_ms: int) -> Counter:
    from cluster.db import LockDb

    db = LockDb(state["outputs"]["TableName"], resource=session.resource("dynamodb"))
    counts: Counter = Counter()
    before = None
    while True:
        items, more = db.list_attempts(100, before=before)
        fresh = [a for a in items if int(a["id"][:13]) >= since_ms]
        counts.update(a.get("worker", "?") for a in fresh)
        if not more or len(fresh) < len(items) or not items:
            return counts
        before = items[-1]["id"]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="LockMaxxing cluster load test")
    p.add_argument("--clients", type=int, default=8, help="simulated devices")
    p.add_argument("--duration", type=float, default=60, help="seconds")
    p.add_argument("--timeout", type=float, default=30, help="per-capture result timeout (firmware: 30 s)")
    p.add_argument("--images", nargs="+", default=["Victory.jpg", "Thumb_Up.jpg", "Pointing_Up.jpg"])
    p.add_argument("--json", type=Path, default=None, help="also write results here")
    p.add_argument("--region", default="us-east-1")
    args = p.parse_args(argv)

    state = cluster_tool.load_state()
    if not state.get("broker_ip"):
        sys.exit("No broker running. Run: python tools/clusterctl.py up")
    session = cluster_tool.db_tools._session(args.region, None)
    images = [(FIXTURES / name).read_bytes() for name in args.images]
    workers_online = len(cluster_tool.online_workers(state, session))

    start = time.time()
    devices = [SimDevice(i, state["broker_ip"], images, start + args.duration, args.timeout)
               for i in range(args.clients)]
    for d in devices:
        d.start()
    for d in devices:
        d.join()
    elapsed = time.time() - start

    lat = sorted(x for d in devices for x in d.latencies)
    timeouts = sum(d.timeouts for d in devices)
    errors = [e for d in devices for e in d.errors]
    split = worker_split(state, session, int(start * 1000))
    result = {
        "workers_online": workers_online, "clients": args.clients, "duration_s": round(elapsed, 1),
        "completed": len(lat), "timeouts": timeouts, "throughput_per_s": round(len(lat) / elapsed, 2),
        "latency_ms": {"p50": round(statistics.median(lat) * 1000) if lat else None,
                       "p95": round(lat[int(len(lat) * 0.95) - 1] * 1000) if lat else None,
                       "max": round(lat[-1] * 1000) if lat else None},
        "per_worker": dict(sorted(split.items())), "connect_errors": errors[:3],
    }
    print(f"\n{workers_online} worker(s), {args.clients} simulated devices, {elapsed:.0f} s")
    print(f"  completed {result['completed']}  timeouts {timeouts}  throughput {result['throughput_per_s']}/s")
    print(f"  latency p50 {result['latency_ms']['p50']} ms  p95 {result['latency_ms']['p95']} ms  "
          f"max {result['latency_ms']['max']} ms")
    total = sum(split.values()) or 1
    for w, c in sorted(split.items()):
        print(f"  {w:16} {c:5} jobs ({c / total:.0%})")
    if errors:
        print(f"  connection errors: {errors[:3]}", file=sys.stderr)
    if args.json:
        args.json.write_text(json.dumps(result, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
