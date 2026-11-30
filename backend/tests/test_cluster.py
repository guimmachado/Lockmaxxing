"""Tests for the distributed backend (gateway, workers, shared DynamoDB/S3/SQS).

AWS is simulated in-process with moto, so these run offline and cost nothing.
Captures use fake hand descriptors (no MediaPipe); test_webapi.py has the
real-model end-to-end run.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from types import SimpleNamespace

import boto3
import numpy as np
import pytest
from moto import mock_aws

from bridge import protocol
from bridge.firmware_sim import publish_image
from cluster.aws import Blobs, Queue
from cluster.db import LockDb, UsernameTaken
from cluster.gateway import Gateway
from cluster.jobs import handle
from cluster.worker import Worker
from conftest import public_fixture
from signs.features import FEATURE_DIM

REGION = "us-east-1"


def make_aws(visibility: str = "1"):
    ddb = boto3.resource("dynamodb", region_name=REGION)
    ddb.create_table(TableName="lock", BillingMode="PAY_PER_REQUEST",
                     KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                     AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                           {"AttributeName": "sk", "AttributeType": "S"}])
    boto3.client("s3", region_name=REGION).create_bucket(Bucket="photos")
    sqs = boto3.client("sqs", region_name=REGION)
    jobs_url = sqs.create_queue(QueueName="jobs", Attributes={"VisibilityTimeout": visibility})["QueueUrl"]
    results_url = sqs.create_queue(QueueName="results")["QueueUrl"]
    return SimpleNamespace(db=LockDb("lock", region=REGION), blobs=Blobs("photos", region=REGION),
                           jobs=Queue(jobs_url, region=REGION), results=Queue(results_url, region=REGION))


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        yield make_aws()


def sign(i: int) -> list[float]:
    """A fake descriptor; different i are far apart (distance 5)."""
    v = np.zeros(FEATURE_DIM)
    v[i] = 5.0
    return v.tolist()


def user_with_password(db: LockDb, name: str, slots: dict[str, int]) -> dict:
    """A user whose gesture password is the given slot -> fake sign mapping."""
    u = db.create_user(name, "hash")
    for slot, i in slots.items():
        db.set_slot_pending(u["id"], slot, f"job-{slot}")
        db.set_slot_enrolled(u["id"], slot, f"job-{slot}", f"gestures/{slot}.jpg", [sign(i)] * 3)
    return db.get_user(u["id"])


class Device:
    """Captures what the gateway publishes to the device, and feeds captures into it."""

    def __init__(self) -> None:
        self.received: list[dict] = []

    def publish(self, topic: str, payload: bytes) -> None:
        assert topic == protocol.TOPIC_RESULT
        self.received.append(json.loads(payload))

    def send(self, gateway: Gateway, image_id: int, jpeg: bytes) -> None:
        sink = SimpleNamespace(publish=lambda topic, payload, qos: (
            gateway.on_request(payload) if topic == protocol.TOPIC_REQUEST else gateway.on_image(payload)))
        publish_image(sink, image_id, jpeg)


class ShowSigns:
    """Fake describe_fn: the n-th capture 'shows' the n-th sign in the list (None = no hand)."""

    def __init__(self, signs: list[int | None]) -> None:
        self.signs = list(signs)

    def __call__(self, _jpeg):
        i = self.signs.pop(0)
        return None if i is None else np.array(sign(i))


def run_captures(aws, shown: list[int | None], *, workers=None, neutral_word="reprovado") -> list[str]:
    device = Device()
    gw = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=device.publish, neutral_word=neutral_word)
    describe = ShowSigns(shown)
    workers = workers or [Worker(worker_id="w1", db=aws.db, blobs=aws.blobs, jobs=aws.jobs,
                                 results=aws.results, describe_fn=describe)]
    for n in range(len(shown)):
        device.send(gw, 100 + n, public_fixture("Victory.jpg"))
        assert workers[n % len(workers)].run_once(wait_s=0) == 1
        gw.forward_results_once(aws.results, wait_s=0)
    return [r["resultado"] for r in device.received]


# --- accounts & slots -----------------------------------------------------------------


def test_usernames_are_unique_case_insensitive(aws) -> None:
    aws.db.create_user("Alice", "h")
    with pytest.raises(UsernameTaken):
        aws.db.create_user("alice", "h2")
    assert aws.db.find_user("ALICE")["username"] == "Alice"


def test_stale_enrollment_result_is_ignored(aws) -> None:
    u = aws.db.create_user("eve", "h")
    aws.db.set_slot_pending(u["id"], "1", "old")
    aws.db.set_slot_pending(u["id"], "1", "new")  # re-uploaded before "old" finished
    assert aws.db.set_slot_enrolled(u["id"], "1", "old", "k", [sign(0)]) is False
    assert aws.db.get_user(u["id"])["slots"]["1"]["pending_job"] == "new"


def test_failed_upload_keeps_previous_sign(aws) -> None:
    u = user_with_password(aws.db, "frank", {"1": 0})
    aws.db.set_slot_pending(u["id"], "1", "retry")
    aws.db.set_slot_failed(u["id"], "1", "retry", "too_few_samples")
    slot = aws.db.get_user(u["id"])["slots"]["1"]
    assert slot["template"] == [sign(0)] * 3 and slot["last_error"]["error"] == "too_few_samples"


# --- the door: gateway -> queue -> worker -> gateway -> device ------------------------


def test_gesture_password_unlocks(aws) -> None:
    alice = user_with_password(aws.db, "alice", {"1": 0, "2": 1, "3": 2})
    assert run_captures(aws, [0, 1, 2]) == ["reprovado", "reprovado", "aprovado"]
    logs = aws.db.user_logs(alice["id"])
    assert [(a["status"], a["details"]) for a in reversed(logs)] == [
        ("Success", "Matched slot 1 (step 1 of 3)"),
        ("Success", "Matched slot 2 (step 2 of 3)"),
        ("Success", "Matched slot 3: unlocked (3 of 3)"),
    ]


def test_neutral_word_is_configurable(aws) -> None:
    user_with_password(aws.db, "alice", {"1": 0, "2": 1})
    assert run_captures(aws, [None, 0, 1], neutral_word="aguardando") == ["aguardando", "aguardando", "aprovado"]


def test_wrong_order_denied_and_logged(aws) -> None:
    alice = user_with_password(aws.db, "alice", {"1": 0, "2": 1, "3": 2})
    assert run_captures(aws, [0, 2]) == ["reprovado", "reprovado"]
    last = aws.db.user_logs(alice["id"])[0]
    assert last["status"] == "Failed" and last["details"] == "Wrong order: showed slot 3, expected slot 2"
    assert aws.db.get_progress(alice["id"])["position"] == 0


def test_captures_without_a_known_sign_are_not_in_anyones_log(aws) -> None:
    alice = user_with_password(aws.db, "alice", {"1": 0})
    run_captures(aws, [None, 7])  # no hand, then an unknown sign
    assert aws.db.user_logs(alice["id"]) == []
    kinds = sorted(a["kind"] for a in aws.db.list_attempts(10)[0])
    assert kinds == ["no_hand", "no_match"]


def test_progress_is_shared_across_workers(aws) -> None:
    """Consecutive captures handled by different worker nodes still form one sequence."""
    user_with_password(aws.db, "alice", {"1": 0, "2": 1, "3": 2})
    describe = ShowSigns([0, 1, 2])
    workers = [Worker(worker_id=f"w{i}", db=aws.db, blobs=aws.blobs, jobs=aws.jobs, results=aws.results,
                      describe_fn=describe) for i in (1, 2, 3)]
    assert run_captures(aws, [0, 1, 2], workers=workers) == ["reprovado", "reprovado", "aprovado"]
    assert {a["worker"] for a in aws.db.list_attempts(10)[0]} == {"w1", "w2", "w3"}


def test_lock_disabled_denies_without_recognition(aws) -> None:
    aws.db.update_settings(lock_enabled=False)

    def boom(_):
        raise AssertionError("must not run recognition")

    job = {"type": "unlock", "job_id": "0000000000001-aaaaaa", "image_id": 1, "s3_key": "k", "received_at": time.time()}
    out = handle(job, db=aws.db, blobs=aws.blobs, results=aws.results, worker_id="w1", describe_fn=boom)
    assert out["kind"] == "lock_disabled" and out["device"] == "denied"


# --- load balancing, fault tolerance, idempotency ------------------------------------


def queue_jobs(aws, n: int) -> None:
    device = Device()
    gw = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=device.publish)
    for i in range(n):
        device.send(gw, 1000 + i, public_fixture("Victory.jpg"))


def test_jobs_spread_across_workers(aws) -> None:
    queue_jobs(aws, 9)
    workers = [Worker(worker_id=f"w{i}", db=aws.db, blobs=aws.blobs, jobs=aws.jobs, results=aws.results,
                      describe_fn=lambda _: None) for i in (1, 2, 3)]
    handled = 0
    while handled < 9:
        progress = sum(w.run_once(wait_s=0) for w in workers)
        assert progress, "queue drained early"
        handled += progress
    attempts, _ = aws.db.list_attempts(100)
    assert len(attempts) == 9  # each job handled exactly once
    assert set(Counter(a["worker"] for a in attempts)) == {"w1", "w2", "w3"}


def test_job_from_crashed_worker_is_redelivered(aws) -> None:
    queue_jobs(aws, 1)
    (msg,) = aws.jobs.receive(wait_s=0)  # "worker A" takes the job, then dies without deleting it
    assert aws.jobs.receive(wait_s=0) == []  # invisible while A holds it
    time.sleep(1.2)  # visibility timeout (1 s in the test queue) expires
    b = Worker(worker_id="worker-B", db=aws.db, blobs=aws.blobs, jobs=aws.jobs, results=aws.results,
               describe_fn=lambda _: None)
    assert b.run_once(wait_s=0) == 1
    (attempt,), _ = aws.db.list_attempts(10)
    assert attempt["worker"] == "worker-B" and attempt["id"] == msg.body["job_id"]


def test_duplicate_delivery_logs_and_advances_once(aws) -> None:
    alice = user_with_password(aws.db, "alice", {"1": 0, "2": 1})
    job = {"type": "unlock", "job_id": "0000000000002-bbbbbb", "image_id": 5, "s3_key": "captures/x.jpg",
           "received_at": time.time()}
    aws.blobs.put(job["s3_key"], public_fixture("Victory.jpg"))
    kw = dict(db=aws.db, blobs=aws.blobs, results=aws.results, describe_fn=lambda _: np.array(sign(0)))
    handle(job, worker_id="w1", **kw)
    handle(job, worker_id="w2", **kw)
    assert len(aws.db.list_attempts(10)[0]) == 1 and len(aws.db.user_logs(alice["id"])) == 1
    assert aws.db.get_progress(alice["id"])["position"] == 1  # not 2
    outcomes = [m.body["outcome"] for m in aws.results.receive(max_messages=10, wait_s=0)]
    assert outcomes == ["neutral", "neutral"]  # the device is answered both times


def test_failing_job_stays_queued(aws) -> None:
    queue_jobs(aws, 1)

    def broken(_):
        raise RuntimeError("S3 hiccup")

    w = Worker(worker_id="w1", db=aws.db, blobs=aws.blobs, jobs=aws.jobs, results=aws.results, describe_fn=broken)
    assert w.run_once(wait_s=0) == 0 and w.failures == 1
    time.sleep(1.2)
    assert len(aws.jobs.receive(wait_s=0)) == 1  # still there for another worker


def test_heartbeats_listed(aws) -> None:
    for i in (1, 2):
        Worker(worker_id=f"w{i}", db=aws.db, blobs=aws.blobs, jobs=aws.jobs, results=aws.results).heartbeat()
    assert [w["id"] for w in aws.db.workers()] == ["w1", "w2"]
    queue_jobs(aws, 2)
    assert aws.jobs.depth() == (2, 0)


def test_delete_user_removes_account_signs_log_and_photos(aws) -> None:
    alice = user_with_password(aws.db, "alice", {"1": 0, "2": 1, "3": 2})
    aws.blobs.put(f"gestures/{alice['id']}/slot1/a.jpg", b"x")
    aws.blobs.put("gestures/someone-else/slot1/b.jpg", b"y")
    aws.db.put_attempt({"id": "0000000000003-dddddd", "at": "2026-01-01T00:00:00+00:00", "user_id": alice["id"],
                        "kind": "unlock", "device": "approved"})
    aws.db.set_admin(alice["id"])
    assert aws.db.get_user(alice["id"])["is_admin"] is True

    assert aws.db.delete_user(alice["id"])["username"] == "alice"
    assert aws.blobs.delete_prefix(f"gestures/{alice['id']}/") == 1
    assert aws.db.get_user(alice["id"]) is None and aws.db.find_user("alice") is None
    assert aws.db.user_logs(alice["id"]) == []
    assert aws.db.get_attempt("0000000000003-dddddd") is not None  # shared history is kept
    assert aws.blobs.get("gestures/someone-else/slot1/b.jpg") == b"y"
    assert aws.db.delete_user(alice["id"]) is None
    aws.db.create_user("alice", "h")  # the username can be reused


def test_gateway_reports_connected_devices(aws) -> None:
    from webapi.store import AwsWebStore

    clock = [1000.0]
    gw = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=lambda *_: None, now=lambda: clock[0])
    store = AwsWebStore(aws.db, aws.blobs, aws.jobs)
    aws.db.heartbeat("w1", 0)

    def device(now: float) -> dict:
        import time as _time

        real = _time.time
        _time.time = lambda: now
        try:
            return store.components()
        finally:
            _time.time = real

    assert device(1000.0)["device"]["connected"] is False and device(1000.0)["broker"] is False
    gw.on_broker_clients(b"2")  # the gateway + the lock
    c = device(1005.0)
    assert c["broker"] is True and c["device"] == {"connected": True, "clients": 1, "last_photo_s": None}
    gw.on_broker_clients(b"1")  # only the gateway: the lock disconnected
    assert device(1006.0)["device"]["connected"] is False
    gw.on_broker_clients(b"not a number")  # ignored
    gw.on_broker_clients(b"2")
    assert device(1050.0)["broker"] is False  # no report for 45 s: broker or gateway down
    gw.broker_connected, clock[0] = True, 1045.0
    gw.report_presence()  # still connected, count unchanged: refresh the report
    assert device(1050.0)["broker"] is True and device(1050.0)["device"]["connected"] is True
    gw.broker_connected = False
    gw.report_presence()  # disconnected: no refresh, the report will go stale
    aws.db.touch_device(1040.0)
    assert device(1050.0)["device"]["last_photo_s"] == 10
    assert aws.db.device_status()["clients"] == 1  # photo timestamps don't erase the connection count


def test_gateway_main_wires_callbacks_and_reaches_connect(aws, monkeypatch) -> None:
    """Runs the gateway's startup up to the MQTT connect (catches wiring bugs in main())."""
    from cluster import gateway as gw_mod

    class Stop(Exception):
        pass

    class FakeClient:
        def connect(self, *_a, **_k):
            assert callable(self.on_connect) and callable(self.on_message) and callable(self.on_disconnect)
            raise Stop

    for k, v in {"LOCKMAXX_TABLE": "lock", "LOCKMAXX_BUCKET": "photos", "LOCKMAXX_REGION": REGION,
                 "LOCKMAXX_JOBS_QUEUE_URL": aws.jobs.url, "LOCKMAXX_RESULTS_QUEUE_URL": aws.results.url}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gw_mod, "client_from_args", lambda *_a, **_k: FakeClient())
    monkeypatch.setattr(gw_mod.signal, "signal", lambda *_a, **_k: None)
    with pytest.raises(Stop):
        gw_mod.main(["--broker", "localhost", "--port", "8883", "--insecure"])
