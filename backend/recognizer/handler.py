"""Recognizer Lambda handler (Task 4).

One invocation per captured image. The Task 5 IoT rule turns an MQTT publish on
``lock/<thing>/image`` (raw JPEG payload) into this event::

    {"thing_name": "<thing>", "image_b64": "<base64 JPEG>"}

(IoT rule SQL: ``SELECT encode(*, 'base64') AS image_b64, topic(2) AS thing_name
FROM 'lock/+/image'``). A direct ``aws lambda invoke`` with the same shape works
for smoke tests before any IoT exists.

Per image: recognize the gesture (MediaPipe), advance the per-thing gesture-PIN
state stored in DynamoDB, archive the capture to S3, log the attempt to DynamoDB
(for the dashboard), and publish the decision to ``lock/<thing>/decision``.

State writes are last-writer-wins: a physical lock produces one image per button
press, seconds apart, so concurrent invocations for one thing are not a concern.

Environment: ``LOCK_TABLE``, ``CAPTURES_BUCKET`` (required), the ``PIN_*``
variables (see recognizer.pin), and ``GESTURE_MODEL_PATH`` (set in the image).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .gesture import NO_GESTURE, recognize
from .pin import PinState, config_from_env, step

TABLE_ENV = "LOCK_TABLE"
BUCKET_ENV = "CAPTURES_BUCKET"
DECISION_TOPIC = "lock/{thing_name}/decision"
STATE_SK = "STATE"
ERROR_DECISION = "error"  # image could not be decoded; state untouched

_THING_RE = re.compile(r"^[A-Za-z0-9_:-]{1,128}$")

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Lazy singletons so imports stay cheap and tests can swap them out.
_clients: dict[str, Any] = {}


def _table() -> Any:
    if "table" not in _clients:
        _clients["table"] = boto3.resource("dynamodb").Table(os.environ[TABLE_ENV])
    return _clients["table"]


def _s3() -> Any:
    if "s3" not in _clients:
        _clients["s3"] = boto3.client("s3")
    return _clients["s3"]


def _iot() -> Any:
    if "iot" not in _clients:
        _clients["iot"] = boto3.client("iot-data")
    return _clients["iot"]


def reset_clients() -> None:
    """Drop cached AWS clients (tests)."""
    _clients.clear()


def _parse_event(event: Any) -> tuple[str, bytes]:
    """Return (thing_name, image bytes) or raise ValueError."""
    if not isinstance(event, dict):
        raise ValueError(f"event must be an object, got {type(event).__name__}")
    thing_name = event.get("thing_name")
    if not isinstance(thing_name, str) or not _THING_RE.fullmatch(thing_name):
        raise ValueError("thing_name missing or invalid")
    image_b64 = event.get("image_b64")
    if not isinstance(image_b64, str) or not image_b64:
        raise ValueError("image_b64 missing or empty")
    try:
        return thing_name, base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError) as err:
        raise ValueError(f"image_b64 is not valid base64: {err}") from err


def _load_state(thing_name: str) -> PinState:
    item = _table().get_item(Key={"pk": thing_name, "sk": STATE_SK}).get("Item")
    return PinState.from_dict(item) if item else PinState()


def _num(value: float) -> Decimal:
    # DynamoDB rejects Python floats; Decimal(str(...)) avoids binary-float noise.
    return Decimal(str(round(value, 6)))


def _save_state(thing_name: str, state: PinState) -> None:
    _table().put_item(
        Item={
            "pk": thing_name,
            "sk": STATE_SK,
            "position": state.position,
            "failures": state.failures,
            "last_step_at": _num(state.last_step_at),
            "lockout_until": _num(state.lockout_until),
        }
    )


def _log_attempt(
    thing_name: str, now: float, gesture: str, score: float, decision: str, s3_key: str
) -> None:
    _table().put_item(
        Item={
            "pk": thing_name,
            "sk": f"ATTEMPT#{int(now * 1000):013d}#{uuid.uuid4().hex[:8]}",
            "at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            "gesture": gesture,
            "score": _num(score),
            "decision": decision,
            "s3_key": s3_key,
        }
    )


def _archive_capture(thing_name: str, now: float, gesture: str, decision: str, image: bytes) -> str:
    stamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%dT%H%M%S%f")[:-3]
    key = f"captures/{thing_name}/{stamp}_{gesture}_{decision}.jpg"
    _s3().put_object(
        Bucket=os.environ[BUCKET_ENV], Key=key, Body=image, ContentType="image/jpeg"
    )
    return key


def _publish_decision(thing_name: str, payload: dict[str, Any]) -> str | None:
    """Publish to the thing's decision topic; return an error string instead of raising."""
    topic = DECISION_TOPIC.format(thing_name=thing_name)
    try:
        _iot().publish(topic=topic, qos=1, payload=json.dumps(payload).encode())
    except (ClientError, BotoCoreError) as err:
        logger.warning("could not publish to %s: %s", topic, err)
        return str(err)
    return None


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """Process one capture. Raises ValueError only for a malformed event."""
    thing_name, image = _parse_event(event)
    now = time.time()

    try:
        gesture, score = recognize(image)
        decision_str = None
    except ValueError as err:  # corrupt/truncated JPEG: log it, leave the PIN state alone
        logger.warning("undecodable image from %s: %s", thing_name, err)
        gesture, score, decision_str = NO_GESTURE, 0.0, ERROR_DECISION

    if decision_str is None:
        state = _load_state(thing_name)
        new_state, decision = step(state, config_from_env(), gesture, score, now)
        decision_str = decision.value
        if new_state != state:
            _save_state(thing_name, new_state)

    s3_key = _archive_capture(thing_name, now, gesture, decision_str, image)
    _log_attempt(thing_name, now, gesture, score, decision_str, s3_key)

    result: dict[str, Any] = {
        "thing_name": thing_name,
        "gesture": gesture,
        "score": round(score, 4),
        "decision": decision_str,
        "s3_key": s3_key,
    }
    publish_error = _publish_decision(
        thing_name, {"decision": decision_str, "gesture": gesture, "score": round(score, 4)}
    )
    if publish_error:
        result["publish_error"] = publish_error

    logger.info(json.dumps({k: v for k, v in result.items() if k != "publish_error"}))
    return result
