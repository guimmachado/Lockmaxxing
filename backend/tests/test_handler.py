"""Tests for recognizer.handler with faked AWS clients (no real AWS, no network)."""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from botocore.exceptions import ClientError

from conftest import public_fixture
from recognizer import NO_GESTURE, GestureResult, handler
from recognizer.pin import SEQUENCE_ENV

THING = "esp32-front-door"
BUCKET = "test-captures"


class FakeTable:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def get_item(self, Key: dict[str, str]) -> dict[str, Any]:
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": item} if item else {}

    def put_item(self, Item: dict[str, Any]) -> None:
        self.items[(Item["pk"], Item["sk"])] = Item

    def state(self, thing: str = THING) -> dict[str, Any] | None:
        return self.items.get((thing, handler.STATE_SK))

    def attempts(self, thing: str = THING) -> list[dict[str, Any]]:
        return [v for (pk, sk), v in sorted(self.items.items()) if pk == thing and sk.startswith("ATTEMPT#")]


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        assert Bucket == BUCKET
        self.objects[Key] = Body


class FakeIot:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.published: list[tuple[str, dict[str, Any]]] = []

    def publish(self, topic: str, qos: int, payload: bytes) -> None:
        if self.fail:
            raise ClientError({"Error": {"Code": "ForbiddenException", "Message": "nope"}}, "Publish")
        self.published.append((topic, json.loads(payload)))


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fakes = {"table": FakeTable(), "s3": FakeS3(), "iot": FakeIot()}
    monkeypatch.setattr(handler, "_table", lambda: fakes["table"])
    monkeypatch.setattr(handler, "_s3", lambda: fakes["s3"])
    monkeypatch.setattr(handler, "_iot", lambda: fakes["iot"])
    monkeypatch.setenv(handler.BUCKET_ENV, BUCKET)
    monkeypatch.setenv(SEQUENCE_ENV, "Victory,Thumb_Up")
    return fakes


def fake_recognition(monkeypatch: pytest.MonkeyPatch, gesture: str, score: float = 0.9) -> None:
    monkeypatch.setattr(handler, "recognize", lambda image: GestureResult(gesture, score))


def event(image: bytes = b"fake-jpeg", thing: str = THING) -> dict[str, str]:
    return {"thing_name": thing, "image_b64": base64.b64encode(image).decode()}


# --- happy path ----------------------------------------------------------------


def test_correct_gesture_progresses(aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fake_recognition(monkeypatch, "Victory")
    result = handler.handler(event())

    assert result["decision"] == "progress"
    assert result["gesture"] == "Victory"
    assert aws["table"].state()["position"] == 1

    attempts = aws["table"].attempts()
    assert len(attempts) == 1
    assert attempts[0]["decision"] == "progress"
    assert attempts[0]["s3_key"] == result["s3_key"]
    assert aws["s3"].objects[result["s3_key"]] == b"fake-jpeg"

    topic, payload = aws["iot"].published[0]
    assert topic == f"lock/{THING}/decision"
    assert payload == {"decision": "progress", "gesture": "Victory", "score": 0.9}


def test_full_sequence_unlocks(aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fake_recognition(monkeypatch, "Victory")
    handler.handler(event())
    fake_recognition(monkeypatch, "Thumb_Up")
    result = handler.handler(event())

    assert result["decision"] == "unlock"
    state = aws["table"].state()
    assert state["position"] == 0 and state["failures"] == 0
    assert [p["decision"] for _, p in aws["iot"].published] == ["progress", "unlock"]


def test_wrong_gesture_denies(aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fake_recognition(monkeypatch, "ILoveYou")
    assert handler.handler(event())["decision"] == "deny"
    assert aws["table"].state()["failures"] == 1


def test_retry_does_not_write_state(aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fake_recognition(monkeypatch, NO_GESTURE, 0.0)
    result = handler.handler(event())
    assert result["decision"] == "retry"
    assert aws["table"].state() is None  # unchanged state is not re-written
    assert len(aws["table"].attempts()) == 1  # but the attempt is still logged


def test_state_roundtrips_through_stored_decimals(
    aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_recognition(monkeypatch, "Victory")
    handler.handler(event())
    stored = dict(aws["table"].state())
    fake_recognition(monkeypatch, "Thumb_Up")
    assert handler.handler(event())["decision"] == "unlock"
    assert stored["position"] == 1  # second call really read the stored state


# --- bad images ------------------------------------------------------------------


def test_undecodable_image_logs_error_without_touching_state(aws: dict[str, Any]) -> None:
    result = handler.handler(event(image=b"not a jpeg at all"))

    assert result["decision"] == handler.ERROR_DECISION
    assert result["gesture"] == NO_GESTURE
    assert aws["table"].state() is None
    assert aws["table"].attempts()[0]["decision"] == handler.ERROR_DECISION
    assert aws["s3"].objects  # the bad capture is still archived for debugging


# --- malformed events -------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_event",
    [
        "not a dict",
        {},
        {"image_b64": "QUJD"},
        {"thing_name": "ok-thing"},
        {"thing_name": "bad/thing", "image_b64": "QUJD"},
        {"thing_name": "x" * 129, "image_b64": "QUJD"},
        {"thing_name": "ok-thing", "image_b64": ""},
        {"thing_name": "ok-thing", "image_b64": "not base64!!!"},
    ],
    ids=["non-dict", "empty", "no-thing", "no-image", "bad-chars", "too-long", "empty-image", "bad-b64"],
)
def test_malformed_event_raises(aws: dict[str, Any], bad_event: Any) -> None:
    with pytest.raises(ValueError):
        handler.handler(bad_event)
    assert not aws["table"].items and not aws["s3"].objects  # nothing happened


# --- publish failures --------------------------------------------------------------


def test_publish_failure_is_reported_not_raised(
    aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    aws["iot"].fail = True
    fake_recognition(monkeypatch, "Victory")
    result = handler.handler(event())

    assert result["decision"] == "progress"  # processing completed
    assert "publish_error" in result
    assert aws["table"].state()["position"] == 1  # state write happened anyway


# --- end to end with the real model ------------------------------------------------


@pytest.mark.usefixtures("model_required")
def test_real_recognition_end_to_end(aws: dict[str, Any]) -> None:
    result = handler.handler(event(image=public_fixture("Victory.jpg")))
    assert result["gesture"] == "Victory"
    assert result["decision"] == "progress"  # Victory is the first gesture of the test sequence
    assert result["s3_key"].startswith(f"captures/{THING}/")
    assert result["s3_key"].endswith("_Victory_progress.jpg")
