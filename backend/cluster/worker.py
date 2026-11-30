"""Worker node: pull jobs from SQS, run MediaPipe, write results. Run one per EC2.

Workers are stateless and compete for jobs on one queue, so adding workers adds
throughput (horizontal scaling) and SQS spreads the load (load balancing).
A job is deleted from the queue only after it is fully handled; if a worker
dies mid-job, SQS makes the job visible again after the visibility timeout and
another worker picks it up (after 3 failed deliveries it goes to the DLQ).

    python -m cluster.worker --worker-id worker-1     # config from LOCKMAXX_* env vars
"""

from __future__ import annotations

import argparse
import logging
import signal
import socket
import sys
import threading
import time

from .aws import Blobs, Queue
from .config import ClusterConfig
from .db import LockDb
from .jobs import handle

logger = logging.getLogger("cluster.worker")
HEARTBEAT_S = 10.0


class Worker:
    def __init__(self, *, worker_id: str, db: LockDb, blobs: Blobs, jobs: Queue, results: Queue, **fns) -> None:
        self.worker_id, self.db, self.blobs, self.jobs, self.results = worker_id, db, blobs, jobs, results
        self.fns = fns  # optional match_fn / enroll_fn / now overrides (tests)
        self.jobs_done = 0
        self.failures = 0

    def run_once(self, wait_s: int = 20) -> int:
        """Receive and handle up to one job. Returns how many were handled."""
        handled = 0
        for msg in self.jobs.receive(max_messages=1, wait_s=wait_s):
            started = time.time()
            try:
                out = handle(msg.body, db=self.db, blobs=self.blobs, results=self.results,
                             worker_id=self.worker_id, **self.fns)
            except Exception:  # leave it in the queue: SQS redelivers, DLQ after 3 tries
                self.failures += 1
                logger.exception("job failed (delivery #%d): %s", msg.receive_count, msg.body.get("job_id"))
                continue
            self.jobs.delete(msg.receipt)
            self.jobs_done += 1
            handled += 1
            logger.info("%s job %s -> %s (%.0f ms%s)", msg.body.get("type"), msg.body.get("job_id"),
                        out.get("decision") or out.get("status"), (time.time() - started) * 1000,
                        f", redelivery #{msg.receive_count}" if msg.receive_count > 1 else "")
        return handled

    def heartbeat(self) -> None:
        try:
            self.db.heartbeat(self.worker_id, self.jobs_done)
        except Exception:  # a missed heartbeat must not stop job processing
            logger.exception("heartbeat failed")

    def run(self, stop: threading.Event) -> None:
        def beat():
            while not stop.is_set():
                self.heartbeat()
                stop.wait(HEARTBEAT_S)

        threading.Thread(target=beat, daemon=True).start()
        while not stop.is_set():
            try:
                self.run_once(wait_s=10)
            except Exception:  # e.g. SQS unreachable for a moment
                logger.exception("receive failed; retrying")
                stop.wait(2)


def warm_up() -> None:
    """Load the model before taking jobs, so the first capture is not slow."""
    from recognizer.gesture import SIGN_DETECTION_CONFIDENCE, get_recognizer

    started = time.time()
    get_recognizer(SIGN_DETECTION_CONFIDENCE)
    logger.info("model loaded in %.0f ms", (time.time() - started) * 1000)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="LockMaxxing worker node")
    p.add_argument("--worker-id", default=socket.gethostname())
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    cfg = ClusterConfig.from_env()
    worker = Worker(worker_id=args.worker_id, db=LockDb(cfg.table, region=cfg.region),
                    blobs=Blobs(cfg.bucket, region=cfg.region), jobs=Queue(cfg.jobs_queue_url, region=cfg.region),
                    results=Queue(cfg.results_queue_url, region=cfg.region))
    warm_up()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    logger.info("worker %s ready", args.worker_id)
    try:
        worker.run(stop)
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
