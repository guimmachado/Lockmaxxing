"""Wire protocol of the ESP32-S3 firmware (hardwareFirmware/), server side.

Pure logic, no MQTT and no recognition — so it is fully unit-testable without a
broker, certificates, or the model. It mirrors the contract in
``hardwareFirmware/main/config.h`` and ``tools/mqtt_test_server.py``:

Topics (fixed, one device):
  lockmaxxing/camera/request  JSON {"id","size","chunks","hmac"?}            single-shot
                              JSON {"id","burst_id","position","size","chunks","hmac"?}  burst
  lockmaxxing/camera/image    binary chunks: [id u32 BE][idx u16 BE][total u16 BE][jpeg]
  lockmaxxing/camera/result   JSON {"id","resultado":"aprovado"|"reprovado"}    single-shot
                              JSON {"burst_id","resultado":...}                burst

Burst mode (the firmware default since 2026-11-18): each cycle takes N photos
(``position`` 0..N-1, same ``burst_id``), sends them one after another, and
waits for ONE answer for the whole burst, keyed by ``burst_id``.

An image is announced on /request, then its JPEG arrives split into
``CHUNK_SIZE``-byte pieces on /image, reassembled by ``id``. The optional HMAC
signs ``id || size || chunks || jpeg`` (see ``image_hmac_hex``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import struct
from dataclasses import dataclass, field
from typing import Mapping

# --- protocol constants (mirror hardwareFirmware/main/config.h) --------------

TOPIC_BASE = "lockmaxxing/camera"
TOPIC_REQUEST = f"{TOPIC_BASE}/request"
TOPIC_IMAGE = f"{TOPIC_BASE}/image"
TOPIC_RESULT = f"{TOPIC_BASE}/result"

CHUNK_HEADER_SIZE = 8  # id(4) + idx(2) + total(2), big-endian
MAX_IMAGE_SIZE = 200 * 1024  # CONFIG_IMAGE_MAX_SIZE
MAX_CHUNKS = 1000  # matches the reference server's guard
DEFAULT_IMAGE_TIMEOUT_S = 30.0
MAX_BURST = 10  # CONFIG_LOCKMAXXING_BURST_COUNT range 1..10

RESULT_APPROVED = "aprovado"
RESULT_REJECTED = "reprovado"

_HEADER = struct.Struct(">IHH")  # chunk header: id, idx, total
_HMAC_META = struct.Struct(">IIH")  # signed metadata: id, size, chunks


class ProtocolError(ValueError):
    """A malformed or out-of-contract message; the caller should drop it."""


@dataclass(frozen=True)
class RequestMeta:
    image_id: int
    size: int
    chunks: int
    hmac_hex: str | None
    burst_id: int | None = None  # set in burst mode
    position: int | None = None  # 0..N-1 within the burst


def parse_request(payload: bytes) -> RequestMeta:
    """Parse a /request JSON payload. Raises ProtocolError if out of contract."""
    try:
        data = json.loads(payload.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as err:
        raise ProtocolError(f"request is not valid JSON: {err}") from err
    if not isinstance(data, dict):
        raise ProtocolError("request is not a JSON object")

    image_id = data.get("id")
    size = data.get("size", 0)
    chunks = data.get("chunks", 0)
    hmac_hex = data.get("hmac")
    burst_id = data.get("burst_id")
    position = data.get("position")

    # bool is an int subclass; the firmware never sends booleans here.
    if not isinstance(image_id, int) or isinstance(image_id, bool) or image_id <= 0:
        raise ProtocolError(f"invalid id: {image_id!r}")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_IMAGE_SIZE:
        raise ProtocolError(f"invalid size: {size!r}")
    if not isinstance(chunks, int) or isinstance(chunks, bool) or not 0 < chunks <= MAX_CHUNKS:
        raise ProtocolError(f"invalid chunks: {chunks!r}")
    if hmac_hex is not None and (not isinstance(hmac_hex, str) or len(hmac_hex) != 64):
        raise ProtocolError("hmac present but not a 64-char hex string")
    if burst_id is not None:
        if not isinstance(burst_id, int) or isinstance(burst_id, bool) or burst_id <= 0:
            raise ProtocolError(f"invalid burst_id: {burst_id!r}")
        if not isinstance(position, int) or isinstance(position, bool) or not 0 <= position < MAX_BURST:
            raise ProtocolError(f"invalid position: {position!r}")
    else:
        position = None

    return RequestMeta(image_id, size, chunks, hmac_hex.lower() if hmac_hex else None, burst_id, position)


def parse_chunk(payload: bytes) -> tuple[int, int, int, bytes]:
    """Parse one /image chunk into (image_id, index, total_chunks, data)."""
    if len(payload) < CHUNK_HEADER_SIZE:
        raise ProtocolError(f"chunk shorter than header ({len(payload)}B)")
    image_id, index, total = _HEADER.unpack_from(payload)
    return image_id, index, total, payload[CHUNK_HEADER_SIZE:]


def image_hmac_hex(secret: bytes, image_id: int, size: int, chunks: int, data: bytes) -> str:
    """HMAC-SHA256 over id||size||chunks||jpeg, as the firmware computes it."""
    return hmac.new(secret, _HMAC_META.pack(image_id, size, chunks) + data, hashlib.sha256).hexdigest()


def verify_hmac(secret: bytes, meta: RequestMeta, data: bytes) -> bool:
    """Constant-time check of the image signature against the /request HMAC."""
    if meta.hmac_hex is None:
        return False
    return hmac.compare_digest(image_hmac_hex(secret, meta.image_id, meta.size, meta.chunks, data), meta.hmac_hex)


def result_payload(image_id: int, approved: bool) -> bytes:
    """Build the /result JSON the firmware parses (field 'resultado')."""
    verdict = RESULT_APPROVED if approved else RESULT_REJECTED
    return json.dumps({"id": image_id, "resultado": verdict}).encode("utf-8")


def burst_result_payload(burst_id: int, approved: bool) -> bytes:
    """The one /result answer for a whole burst (keyed by 'burst_id', not 'id')."""
    verdict = RESULT_APPROVED if approved else RESULT_REJECTED
    return json.dumps({"burst_id": burst_id, "resultado": verdict}).encode("utf-8")


@dataclass
class _Pending:
    meta: RequestMeta
    received_at: float
    chunks: dict[int, bytes] = field(default_factory=dict)


@dataclass
class Reassembler:
    """Reassembles chunked images by id, mirroring the reference server.

    Not thread-safe; drive it from a single MQTT callback thread (as paho does),
    or guard it with a lock. ``now`` is injected so tests control the clock.
    """

    timeout_s: float = DEFAULT_IMAGE_TIMEOUT_S
    _pending: dict[int, _Pending] = field(default_factory=dict)

    def add_request(self, meta: RequestMeta, now: float) -> None:
        # A repeat id overwrites, matching the firmware's test server.
        self._pending[meta.image_id] = _Pending(meta=meta, received_at=now)

    def add_chunk(self, image_id: int, index: int, total: int, data: bytes) -> RequestMeta | None:
        """Store a chunk; return the RequestMeta once the image is complete.

        The completed bytes are read with ``take(image_id)``. Returns None while
        the image is still incomplete or had no preceding /request.
        """
        pending = self._pending.get(image_id)
        if pending is None:
            raise ProtocolError(f"chunk for id={image_id} with no prior request")
        if total != pending.meta.chunks:
            raise ProtocolError(
                f"id={image_id}: total_chunks mismatch (request={pending.meta.chunks}, chunk={total})"
            )
        if not 0 <= index < total:
            raise ProtocolError(f"id={image_id}: chunk index {index} out of range 0..{total - 1}")
        pending.chunks[index] = data
        if len(pending.chunks) == total and all(i in pending.chunks for i in range(total)):
            return pending.meta
        return None

    def take(self, image_id: int) -> bytes:
        """Remove a completed image and return its reassembled JPEG bytes."""
        pending = self._pending.pop(image_id)
        return b"".join(pending.chunks[i] for i in range(pending.meta.chunks))

    def sweep(self, now: float) -> list[int]:
        """Drop images older than ``timeout_s``; return the expired ids."""
        expired = [i for i, p in self._pending.items() if now - p.received_at > self.timeout_s]
        for image_id in expired:
            del self._pending[image_id]
        return expired

    def pending_ids(self) -> list[int]:
        return list(self._pending)


def decide(gesture: str, score: float, authorized: Mapping[str, float] | set[str], min_score: float) -> bool:
    """Approve iff the recognized gesture is authorized and confident enough.

    ``authorized`` may be a set of gesture names (all using ``min_score``) or a
    mapping of gesture -> per-gesture minimum score.
    """
    if isinstance(authorized, Mapping):
        threshold = authorized.get(gesture)
        return threshold is not None and score >= threshold
    return gesture in authorized and score >= min_score
