"""Burst mode: protocol fields, the per-burst decision, and gateway + worker end to end (moto)."""

from __future__ import annotations

import json

import pytest

from bridge import protocol
from bridge.firmware_sim import publish_burst, publish_image
from cluster.burst import decide_burst
from cluster.gateway import Gateway
from cluster.sequence import Candidate
from cluster.worker import Worker
from conftest import public_fixture
from test_cluster import Device, ShowSigns, aws, user_with_password  # noqa: F401  (fixture)

T, M = 1.7, 0.15
SEQS = {"alice": ["1", "2", "3"], "bob": ["1", "2", "3"]}
SIGNS = {("alice", "1"): "V", ("alice", "2"): "T", ("alice", "3"): "P",
         ("bob", "1"): "F", ("bob", "2"): "O", ("bob", "3"): "L"}


def photo(shown: str | None, near: float = 0.3):
    """Candidates for a photo showing sign `shown` (None = no hand)."""
    if shown is None:
        return None
    return [Candidate(u, s, near if sign == shown else 4.0) for (u, s), sign in SIGNS.items()]


# --- protocol --------------------------------------------------------------------------


def test_request_with_burst_fields() -> None:
    meta = protocol.parse_request(b'{"id":7,"burst_id":3,"position":2,"size":100,"chunks":1}')
    assert (meta.image_id, meta.burst_id, meta.position) == (7, 3, 2)
    assert protocol.parse_request(b'{"id":7,"size":100,"chunks":1}').burst_id is None


@pytest.mark.parametrize("extra", ['"burst_id":0,"position":0', '"burst_id":2', '"burst_id":2,"position":-1',
                                   '"burst_id":2,"position":10', '"burst_id":true,"position":0'])
def test_bad_burst_fields_rejected(extra) -> None:
    with pytest.raises(protocol.ProtocolError):
        protocol.parse_request(('{"id":7,"size":100,"chunks":1,%s}' % extra).encode())


def test_burst_result_payload() -> None:
    assert json.loads(protocol.burst_result_payload(9, True)) == {"burst_id": 9, "resultado": "aprovado"}


# --- decision ----------------------------------------------------------------------------


def test_signs_in_order_unlock() -> None:
    out = decide_burst([photo("V"), photo("T"), photo("P")], SEQS, threshold=T, margin=M)
    assert (out.kind, out.device, out.user_id, out.status) == ("unlock", "approved", "alice", "Success")
    assert out.details == "Unlocked: slots 1, 2, 3 matched in order"


def test_wrong_order() -> None:
    out = decide_burst([photo("V"), photo("P"), photo("T")], SEQS, threshold=T, margin=M)
    assert (out.kind, out.device, out.user_id, out.slot) == ("wrong_sign", "denied", "alice", "2")
    assert out.details == "Photo 2 of 3: showed slot 3, expected slot 2"


def test_missing_hand_and_unknown_sign() -> None:
    out = decide_burst([photo("V"), None, photo("P")], SEQS, threshold=T, margin=M)
    assert out.details == "Photo 2 of 3: no hand detected (expected slot 2)" and out.device == "denied"
    out = decide_burst([photo("V"), photo("T"), photo("X")], SEQS, threshold=T, margin=M)
    assert out.details == "Photo 3 of 3: sign not recognized (expected slot 3)"


def test_mixing_two_users_signs_is_denied_and_logged_for_the_majority() -> None:
    out = decide_burst([photo("V"), photo("O"), photo("P")], SEQS, threshold=T, margin=M)
    assert (out.user_id, out.device) == ("alice", "denied")
    assert out.details == "Photo 2 of 3: sign not recognized (expected slot 2)"


def test_nobody_recognized_is_logged_for_nobody() -> None:
    assert decide_burst([None, None, None], SEQS, threshold=T, margin=M).kind == "no_hand"
    out = decide_burst([photo("X"), None, photo("Y")], SEQS, threshold=T, margin=M)
    assert (out.kind, out.user_id, out.device) == ("no_match", None, "denied")
    assert decide_burst([photo("V")] * 3, {}, threshold=T, margin=M).kind == "no_users"


def test_password_must_have_all_signs() -> None:
    out = decide_burst([photo("V"), photo("T"), photo("P")], {"alice": ["1", "2"], "bob": SEQS["bob"]},
                       threshold=T, margin=M)
    assert (out.kind, out.user_id) == ("incomplete_password", "alice")
    assert out.details == "2 of 3 signs registered: register all 3 to unlock"


def test_repeated_sign_in_password() -> None:
    signs = {("carol", "1"): "V", ("carol", "2"): "T", ("carol", "3"): "V"}
    cands = lambda shown: [Candidate(u, s, 0.3 if g == shown else 4.0) for (u, s), g in signs.items()]  # noqa: E731
    out = decide_burst([cands("V"), cands("T"), cands("V")], {"carol": ["1", "2", "3"]}, threshold=T, margin=M)
    assert out.kind == "unlock"


def test_ambiguous_photo_counts_as_unrecognized() -> None:
    close = [Candidate("alice", "1", 0.5), Candidate("bob", "1", 0.55)] + photo("X")
    out = decide_burst([close, photo("T"), photo("P")], SEQS, threshold=T, margin=M)
    assert out.device == "denied" and out.details.startswith("Photo 1 of 3: sign not recognized")


# --- gateway + worker (simulated AWS) ----------------------------------------------------


def run_bursts(aws, bursts: list[list[int | None]], *, worker=None, burst_size=3) -> tuple[Device, Gateway]:
    device = Device()
    gw = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=device.publish, burst_size=burst_size)
    shown = [s for b in bursts for s in b]
    worker = worker or Worker(worker_id="w1", db=aws.db, blobs=aws.blobs, jobs=aws.jobs, results=aws.results,
                              describe_fn=ShowSigns(shown))
    jpeg = public_fixture("Victory.jpg")
    for n, b in enumerate(bursts, start=1):
        publish_burst(sink(gw), n, 10 * n, [jpeg] * len(b))
        assert worker.run_once(wait_s=0) == 1
        gw.forward_results_once(aws.results, wait_s=0)
    return device, gw


def sink(gw: Gateway):
    from types import SimpleNamespace

    return SimpleNamespace(publish=lambda topic, payload, qos: (
        gw.on_request(payload) if topic == protocol.TOPIC_REQUEST else gw.on_image(payload)))


def test_burst_unlocks_with_one_answer(aws) -> None:
    alice = user_with_password(aws.db, "alice", {"1": 0, "2": 1, "3": 2})
    device, _ = run_bursts(aws, [[0, 1, 2]])
    assert device.received == [{"burst_id": 1, "resultado": "aprovado"}]
    [log] = aws.db.user_logs(alice["id"])
    assert (log["status"], log["details"], log["kind"]) == ("Success", "Unlocked: slots 1, 2, 3 matched in order",
                                                            "unlock")
    assert len(log["s3_keys"]) == 3 and [p["slots"] for p in log["photos"]] == [["1"], ["2"], ["3"]]


def test_burst_wrong_order_and_empty_scene(aws) -> None:
    alice = user_with_password(aws.db, "alice", {"1": 0, "2": 1, "3": 2})
    device, _ = run_bursts(aws, [[0, 2, 1], [None, None, None]])
    assert device.received == [{"burst_id": 1, "resultado": "reprovado"}, {"burst_id": 2, "resultado": "reprovado"}]
    assert [a["details"] for a in aws.db.user_logs(alice["id"])] == ["Photo 2 of 3: showed slot 3, expected slot 2"]


def test_burst_waits_for_all_photos(aws) -> None:
    user_with_password(aws.db, "alice", {"1": 0, "2": 1, "3": 2})
    device = Device()
    gw = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=device.publish)
    jpeg = public_fixture("Victory.jpg")
    publish_image(sink(gw), 1, jpeg, burst_id=5, position=0)
    publish_image(sink(gw), 2, jpeg, burst_id=5, position=1)
    assert aws.jobs.receive(max_messages=10, wait_s=0) == []  # not queued yet
    publish_image(sink(gw), 3, jpeg, burst_id=5, position=2)
    [msg] = aws.jobs.receive(max_messages=10, wait_s=0)
    assert msg.body["type"] == "burst" and msg.body["burst_id"] == 5 and len(msg.body["s3_keys"]) == 3
    assert [k.rsplit("-", 1)[1] for k in msg.body["s3_keys"]] == ["0.jpg", "1.jpg", "2.jpg"]


def test_incomplete_burst_times_out_with_reprovado(aws) -> None:
    device = Device()
    clock = [1000.0]
    gw = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=device.publish, now=lambda: clock[0])
    publish_image(sink(gw), 1, public_fixture("Victory.jpg"), burst_id=4, position=0)
    clock[0] += 10
    gw.sweep_timeouts()
    assert device.received == []
    clock[0] += 10
    gw.sweep_timeouts()
    assert device.received == [{"burst_id": 4, "resultado": "reprovado"}]


def test_duplicate_photo_after_burst_is_ignored(aws) -> None:
    device = Device()
    clock = [1000.0]
    gw = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=device.publish, now=lambda: clock[0])
    jpeg = public_fixture("Victory.jpg")
    publish_burst(sink(gw), 6, 1, [jpeg] * 3)
    publish_image(sink(gw), 3, jpeg, burst_id=6, position=2)  # QoS 1 redelivery
    clock[0] += 30
    gw.sweep_timeouts()
    assert device.received == []  # no stray "reprovado" for burst 6
    assert len(aws.jobs.receive(max_messages=10, wait_s=0)) == 1


def test_redelivered_burst_job_logs_once(aws) -> None:
    alice = user_with_password(aws.db, "alice", {"1": 0, "2": 1, "3": 2})
    from cluster.jobs import handle

    aws.blobs.put("captures/b-0.jpg", b"x")
    job = {"type": "burst", "job_id": "0000000000009-cccccc", "burst_id": 2,
           "s3_keys": ["captures/b-0.jpg"] * 3, "received_at": 1000.0}
    for _ in range(2):
        handle(job, db=aws.db, blobs=aws.blobs, results=aws.results, worker_id="w", describe_fn=ShowSigns([0, 1, 2]))
    assert len(aws.db.user_logs(alice["id"])) == 1
    answers = [m.body for m in aws.results.receive(max_messages=10, wait_s=0)]
    assert answers == [{"job_id": job["job_id"], "burst_id": 2, "outcome": "approved"}] * 2


def test_single_shot_still_works_next_to_bursts(aws) -> None:
    user_with_password(aws.db, "alice", {"1": 0})
    device = Device()
    gw = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=device.publish)
    worker = Worker(worker_id="w1", db=aws.db, blobs=aws.blobs, jobs=aws.jobs, results=aws.results,
                    describe_fn=ShowSigns([0]))
    device.send(gw, 42, public_fixture("Victory.jpg"))
    worker.run_once(wait_s=0)
    gw.forward_results_once(aws.results, wait_s=0)
    assert device.received == [{"id": 42, "resultado": "aprovado"}]
