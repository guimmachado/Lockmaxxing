"""Analysis core: turns reassembled firmware images into approve/reject results.

Broker-agnostic and testable without MQTT or certs: it takes an injected
``publish`` callable and an injected ``recognize`` function, so tests drive it
with crafted bytes and a fake recognizer, and the real service wires in paho and
the MediaPipe recognizer. One image in -> one ``aprovado``/``reprovado`` out,
matching the firmware's one-shot cycle (it has no multi-step PIN concept).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from . import protocol
from .protocol import ProtocolError, Reassembler, RequestMeta

logger = logging.getLogger(__name__)

# Default authorized gesture(s). The firmware sends one image per cycle, so this
# is a single secret hand-sign, not a sequence. Override per deployment.
DEFAULT_AUTHORIZED: frozenset[str] = frozenset({"Victory"})
DEFAULT_MIN_SCORE = 0.6

RecognizeFn = Callable[[bytes], tuple[str, float]]
PublishFn = Callable[[str, bytes], None]


@dataclass
class AnalyzerStats:
    requests: int = 0
    completed: int = 0
    approved: int = 0
    rejected: int = 0
    hmac_rejected: int = 0
    dropped: int = 0
    timed_out: int = 0


@dataclass
class Analyzer:
    """Consumes /request and /image messages, publishes /result.

    Required: ``recognize`` (jpeg bytes -> (gesture, score)) and ``publish``
    (topic, payload bytes). ``hmac_secret`` (raw bytes) enables signature
    checking; when set, unsigned or bad-signature images are rejected before
    recognition, exactly like the reference server.
    """

    recognize: RecognizeFn
    publish: PublishFn
    authorized: Mapping[str, float] | frozenset[str] = DEFAULT_AUTHORIZED
    min_score: float = DEFAULT_MIN_SCORE
    hmac_secret: bytes | None = None
    result_topic: str = protocol.TOPIC_RESULT
    timeout_s: float = protocol.DEFAULT_IMAGE_TIMEOUT_S
    now: Callable[[], float] = time.time
    _reassembler: Reassembler = field(init=False)
    stats: AnalyzerStats = field(default_factory=AnalyzerStats)

    def __post_init__(self) -> None:
        self._reassembler = Reassembler(timeout_s=self.timeout_s)

    # --- MQTT message entry points (call these from on_message) --------------

    def on_request(self, payload: bytes) -> None:
        try:
            meta = protocol.parse_request(payload)
        except ProtocolError as err:
            logger.warning("bad request dropped: %s", err)
            self.stats.dropped += 1
            return
        if self.hmac_secret is not None and meta.hmac_hex is None:
            logger.warning("id=%d: server requires HMAC but request is unsigned — rejecting", meta.image_id)
            self.stats.hmac_rejected += 1
            self._reject(meta.image_id)
            return
        self._reassembler.add_request(meta, self.now())
        self.stats.requests += 1
        logger.info("request id=%d size=%d chunks=%d%s",
                    meta.image_id, meta.size, meta.chunks, " signed" if meta.hmac_hex else "")

    def on_image(self, payload: bytes) -> None:
        try:
            image_id, index, total, data = protocol.parse_chunk(payload)
            meta = self._reassembler.add_chunk(image_id, index, total, data)
        except ProtocolError as err:
            logger.warning("bad chunk dropped: %s", err)
            self.stats.dropped += 1
            return
        if meta is None:
            return  # still incomplete
        jpeg = self._reassembler.take(meta.image_id)
        self.stats.completed += 1
        self._finalize(meta, jpeg)

    def sweep_timeouts(self) -> None:
        """Call periodically (e.g. every ~2 s) to expire half-received images."""
        for image_id in self._reassembler.sweep(self.now()):
            logger.warning("id=%d: image timed out, discarding", image_id)
            self.stats.timed_out += 1

    # --- internals -----------------------------------------------------------

    def _finalize(self, meta: RequestMeta, jpeg: bytes) -> None:
        if self.hmac_secret is not None and not protocol.verify_hmac(self.hmac_secret, meta, jpeg):
            logger.warning("id=%d: HMAC invalid — rejecting", meta.image_id)
            self.stats.hmac_rejected += 1
            self._reject(meta.image_id)
            return

        try:
            gesture, score = self.recognize(jpeg)
        except ValueError as err:  # undecodable image: do not open the lock
            logger.warning("id=%d: image not recognizable (%s) — rejecting", meta.image_id, err)
            self._reject(meta.image_id)
            return

        approved = protocol.decide(gesture, score, self.authorized, self.min_score)
        logger.info("id=%d: gesture=%s score=%.2f -> %s",
                    meta.image_id, gesture, score, "aprovado" if approved else "reprovado")
        self._publish(meta.image_id, approved)

    def _reject(self, image_id: int) -> None:
        self._publish(image_id, approved=False)

    def _publish(self, image_id: int, approved: bool) -> None:
        self.publish(self.result_topic, protocol.result_payload(image_id, approved))
        if approved:
            self.stats.approved += 1
        else:
            self.stats.rejected += 1
