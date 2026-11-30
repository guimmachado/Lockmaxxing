"""Bridge between the ESP32-S3 firmware's MQTT protocol and the recognizer.

``protocol`` is the pure wire format (chunking, HMAC, result JSON); ``analyzer``
turns reassembled images into approve/reject decisions; ``service`` wires it to
a real MQTT broker (TLS optional, added when the device certs are available).
"""

from __future__ import annotations

from .analyzer import Analyzer, AnalyzerStats
from .protocol import (
    RESULT_APPROVED,
    RESULT_REJECTED,
    TOPIC_IMAGE,
    TOPIC_REQUEST,
    TOPIC_RESULT,
    ProtocolError,
    Reassembler,
    RequestMeta,
    decide,
    image_hmac_hex,
    parse_chunk,
    parse_request,
    result_payload,
    verify_hmac,
)

__all__ = [
    "Analyzer",
    "AnalyzerStats",
    "ProtocolError",
    "RESULT_APPROVED",
    "RESULT_REJECTED",
    "Reassembler",
    "RequestMeta",
    "TOPIC_IMAGE",
    "TOPIC_REQUEST",
    "TOPIC_RESULT",
    "decide",
    "image_hmac_hex",
    "parse_chunk",
    "parse_request",
    "result_payload",
    "verify_hmac",
]
