"""Tests for the firmware-protocol bridge (bridge.protocol + bridge.analyzer).

Pure: no MQTT broker, no certificates, and a fake recognizer, except the final
end-to-end test which uses the real model on a fixture image.
"""

from __future__ import annotations

import hashlib
import hmac as hmac_lib
import json
import struct

import pytest

from bridge import protocol
from bridge.analyzer import Analyzer
from bridge.protocol import ProtocolError, Reassembler, RequestMeta
from conftest import public_fixture

SECRET = bytes.fromhex("ab" * 32)
CHUNK = 2048  # firmware CONFIG_MQTT_CHUNK_SIZE


def chunk_image(image_id: int, jpeg: bytes, secret: bytes | None = None):
    """Build (request_payload, [chunk_payloads]) exactly like the firmware."""
    size = len(jpeg)
    pieces = [jpeg[i : i + CHUNK] for i in range(0, size, CHUNK)] or [b""]
    total = len(pieces)
    req = {"id": image_id, "size": size, "chunks": total}
    if secret is not None:
        req["hmac"] = protocol.image_hmac_hex(secret, image_id, size, total, jpeg)
    chunks = [struct.pack(">IHH", image_id, idx, total) + p for idx, p in enumerate(pieces)]
    return json.dumps(req).encode(), chunks


class Capture:
    """Collects published (topic, parsed-json) pairs."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, dict]] = []

    def __call__(self, topic: str, payload: bytes) -> None:
        self.messages.append((topic, json.loads(payload.decode())))

    @property
    def last(self) -> dict:
        return self.messages[-1][1]


def make_analyzer(gesture="Victory", score=0.9, **kwargs) -> tuple[Analyzer, Capture]:
    cap = Capture()
    recog = kwargs.pop("recognize", lambda _jpeg: (gesture, score))
    analyzer = Analyzer(recognize=recog, publish=cap, authorized=frozenset({"Victory"}), **kwargs)
    return analyzer, cap


def feed(analyzer: Analyzer, request: bytes, chunks: list[bytes]) -> None:
    analyzer.on_request(request)
    for c in chunks:
        analyzer.on_image(c)


# --- parse_request ------------------------------------------------------------


def test_parse_request_valid() -> None:
    meta = protocol.parse_request(json.dumps({"id": 7, "size": 100, "chunks": 2}).encode())
    assert meta == RequestMeta(7, 100, 2, None)


def test_parse_request_with_hmac_lowercased() -> None:
    meta = protocol.parse_request(json.dumps({"id": 1, "size": 10, "chunks": 1, "hmac": "AB" * 32}).encode())
    assert meta.hmac_hex == "ab" * 32


@pytest.mark.parametrize(
    "obj",
    [
        {"id": 0, "size": 10, "chunks": 1},
        {"id": -1, "size": 10, "chunks": 1},
        {"size": 10, "chunks": 1},
        {"id": 1, "size": 0, "chunks": 1},
        {"id": 1, "size": protocol.MAX_IMAGE_SIZE + 1, "chunks": 1},
        {"id": 1, "size": 10, "chunks": 0},
        {"id": 1, "size": 10, "chunks": protocol.MAX_CHUNKS + 1},
        {"id": 1, "size": 10, "chunks": 1, "hmac": "short"},
        {"id": True, "size": 10, "chunks": 1},
    ],
    ids=["id0", "idneg", "noid", "size0", "sizebig", "chunks0", "chunksbig", "badhmac", "boolid"],
)
def test_parse_request_invalid(obj: dict) -> None:
    with pytest.raises(ProtocolError):
        protocol.parse_request(json.dumps(obj).encode())


def test_parse_request_not_json() -> None:
    with pytest.raises(ProtocolError):
        protocol.parse_request(b"\xff\xfe not json")


def test_parse_request_not_object() -> None:
    with pytest.raises(ProtocolError):
        protocol.parse_request(b"[1,2,3]")


# --- parse_chunk --------------------------------------------------------------


def test_parse_chunk_roundtrip() -> None:
    payload = struct.pack(">IHH", 42, 3, 10) + b"abc"
    assert protocol.parse_chunk(payload) == (42, 3, 10, b"abc")


def test_parse_chunk_too_short() -> None:
    with pytest.raises(ProtocolError):
        protocol.parse_chunk(b"\x00\x01")


# --- HMAC matches the reference server's exact formula ------------------------


def test_hmac_matches_reference_server_formula() -> None:
    jpeg = b"\xff\xd8 fake body \xff\xd9"
    image_id, size, chunks = 9, len(jpeg), 1
    # Independent re-expression of tools/mqtt_test_server.py's computation.
    expected = hmac_lib.new(SECRET, struct.pack(">IIH", image_id, size, chunks) + jpeg, hashlib.sha256).hexdigest()
    assert protocol.image_hmac_hex(SECRET, image_id, size, chunks, jpeg) == expected


def test_verify_hmac_true_and_false() -> None:
    jpeg = b"\xff\xd8\xff\xd9"
    good = protocol.image_hmac_hex(SECRET, 1, len(jpeg), 1, jpeg)
    assert protocol.verify_hmac(SECRET, RequestMeta(1, len(jpeg), 1, good), jpeg)
    assert not protocol.verify_hmac(SECRET, RequestMeta(1, len(jpeg), 1, "00" * 32), jpeg)
    assert not protocol.verify_hmac(SECRET, RequestMeta(1, len(jpeg), 1, None), jpeg)


# --- Reassembler --------------------------------------------------------------


def test_reassembler_out_of_order() -> None:
    r = Reassembler()
    r.add_request(RequestMeta(1, 6, 3, None), now=0)
    assert r.add_chunk(1, 2, 3, b"cc") is None
    assert r.add_chunk(1, 0, 3, b"aa") is None
    meta = r.add_chunk(1, 1, 3, b"bb")
    assert meta is not None
    assert r.take(1) == b"aabbcc"


def test_reassembler_chunk_without_request() -> None:
    with pytest.raises(ProtocolError):
        Reassembler().add_chunk(1, 0, 1, b"x")


def test_reassembler_total_mismatch() -> None:
    r = Reassembler()
    r.add_request(RequestMeta(1, 4, 2, None), now=0)
    with pytest.raises(ProtocolError):
        r.add_chunk(1, 0, 3, b"x")


def test_reassembler_index_out_of_range() -> None:
    r = Reassembler()
    r.add_request(RequestMeta(1, 4, 2, None), now=0)
    with pytest.raises(ProtocolError):
        r.add_chunk(1, 2, 2, b"x")


def test_reassembler_sweep_expires_old() -> None:
    r = Reassembler(timeout_s=30)
    r.add_request(RequestMeta(1, 4, 2, None), now=0)
    assert r.sweep(now=10) == []
    assert r.sweep(now=31) == [1]
    assert r.pending_ids() == []


# --- decide -------------------------------------------------------------------


def test_decide_set_form() -> None:
    assert protocol.decide("Victory", 0.8, {"Victory"}, 0.6) is True
    assert protocol.decide("Victory", 0.5, {"Victory"}, 0.6) is False
    assert protocol.decide("Thumb_Up", 0.9, {"Victory"}, 0.6) is False


def test_decide_mapping_form_per_gesture_threshold() -> None:
    authorized = {"Victory": 0.9, "Open_Palm": 0.5}
    assert protocol.decide("Victory", 0.85, authorized, 0.6) is False  # below its own threshold
    assert protocol.decide("Open_Palm", 0.55, authorized, 0.6) is True


# --- Analyzer end-to-end (fake recognizer) ------------------------------------


def test_authorized_gesture_approves() -> None:
    analyzer, cap = make_analyzer("Victory", 0.9)
    feed(analyzer, *chunk_image(2, b"\xff\xd8fake\xff\xd9"))
    assert cap.last == {"id": 2, "resultado": "aprovado"}
    assert cap.messages[0][0] == protocol.TOPIC_RESULT
    assert analyzer.stats.approved == 1


def test_unauthorized_gesture_rejects() -> None:
    analyzer, cap = make_analyzer("Thumb_Down", 0.95)
    feed(analyzer, *chunk_image(3, b"\xff\xd8fake\xff\xd9"))
    assert cap.last == {"id": 3, "resultado": "reprovado"}


def test_low_score_rejects() -> None:
    analyzer, cap = make_analyzer("Victory", 0.4)
    feed(analyzer, *chunk_image(4, b"\xff\xd8fake\xff\xd9"))
    assert cap.last["resultado"] == "reprovado"


def test_multichunk_image_produces_one_result() -> None:
    analyzer, cap = make_analyzer("Victory", 0.9)
    big = b"\xff\xd8" + b"x" * (CHUNK * 2 + 10) + b"\xff\xd9"  # 3 chunks
    req, chunks = chunk_image(5, big)
    assert len(chunks) == 3
    feed(analyzer, req, chunks)
    assert len(cap.messages) == 1
    assert cap.last == {"id": 5, "resultado": "aprovado"}


def test_undecodable_image_rejects() -> None:
    def boom(_jpeg):
        raise ValueError("not a jpeg")

    analyzer, cap = make_analyzer(recognize=boom)
    feed(analyzer, *chunk_image(6, b"garbage"))
    assert cap.last == {"id": 6, "resultado": "reprovado"}


def test_recognizer_not_called_for_unsigned_when_hmac_required() -> None:
    calls = []

    def spy(jpeg):
        calls.append(jpeg)
        return ("Victory", 0.9)

    analyzer, cap = make_analyzer(recognize=spy, hmac_secret=SECRET)
    # request without hmac -> rejected before any chunks/recognition
    analyzer.on_request(json.dumps({"id": 7, "size": 4, "chunks": 1}).encode())
    assert cap.last == {"id": 7, "resultado": "reprovado"}
    assert analyzer.stats.hmac_rejected == 1
    assert calls == []


def test_valid_hmac_is_recognized() -> None:
    analyzer, cap = make_analyzer("Victory", 0.9, hmac_secret=SECRET)
    feed(analyzer, *chunk_image(8, b"\xff\xd8fake\xff\xd9", secret=SECRET))
    assert cap.last == {"id": 8, "resultado": "aprovado"}


def test_bad_hmac_rejected_without_recognition() -> None:
    calls = []
    analyzer, cap = make_analyzer(recognize=lambda j: calls.append(j) or ("Victory", 0.9), hmac_secret=SECRET)
    req, chunks = chunk_image(9, b"\xff\xd8fake\xff\xd9", secret=bytes.fromhex("cd" * 32))  # wrong secret
    feed(analyzer, req, chunks)
    assert cap.last == {"id": 9, "resultado": "reprovado"}
    assert analyzer.stats.hmac_rejected == 1
    assert calls == []


def test_sweep_timeout_counts() -> None:
    clock = {"t": 0.0}
    analyzer, _ = make_analyzer(now=lambda: clock["t"])
    analyzer.on_request(json.dumps({"id": 10, "size": 4, "chunks": 2}).encode())
    clock["t"] = 31.0
    analyzer.sweep_timeouts()
    assert analyzer.stats.timed_out == 1


def test_result_values_match_firmware_vocabulary() -> None:
    # The firmware only accepts exactly these two strings (strcasecmp).
    assert protocol.result_payload(1, True) == b'{"id": 1, "resultado": "aprovado"}'
    assert protocol.result_payload(1, False) == b'{"id": 1, "resultado": "reprovado"}'


# --- Analyzer end-to-end with the real model ----------------------------------


@pytest.mark.usefixtures("model_required")
def test_real_model_authorized_vs_not() -> None:
    from recognizer import recognize

    jpeg = public_fixture("Victory.jpg")

    approved, cap = Capture(), None
    analyzer = Analyzer(recognize=lambda b: tuple(recognize(b)), publish=approved,
                        authorized=frozenset({"Victory"}), min_score=0.6)
    feed(analyzer, *chunk_image(100, jpeg))
    assert approved.last == {"id": 100, "resultado": "aprovado"}

    rejected = Capture()
    analyzer2 = Analyzer(recognize=lambda b: tuple(recognize(b)), publish=rejected,
                         authorized=frozenset({"Open_Palm"}), min_score=0.6)
    feed(analyzer2, *chunk_image(101, jpeg))
    assert rejected.last == {"id": 101, "resultado": "reprovado"}  # Victory is not authorized here
