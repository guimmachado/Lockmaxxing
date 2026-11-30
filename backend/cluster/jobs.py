"""What a worker does with one job from the queue.

Job bodies (JSON on the jobs queue):

  {"type": "burst", "job_id", "burst_id", "s3_keys", "received_at"}      from the gateway (burst mode)
  {"type": "unlock", "job_id", "image_id", "s3_key", "received_at"}      from the gateway (single-shot)
  {"type": "enroll", "job_id", "user_id", "slot", "s3_key"}               from the web API

Burst jobs produce {"job_id", "burst_id", "outcome": approved|denied}, unlock
jobs {"job_id", "image_id", "outcome": approved|denied|neutral}, on the results
queue; the gateway turns them into the firmware's answer.

At-least-once safety: SQS may deliver a job twice, or a worker may die halfway
and SQS redelivers it. The attempt item (id = job_id) is written with a "must
not exist" condition, so a second delivery never logs twice; it re-sends the
stored outcome so the device still gets its answer. Sequence progress is saved
with an optimistic version check and the decision is recomputed on a conflict,
so two workers handling the same user's captures cannot both advance it.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from .aws import Blobs, Queue
from .db import LockDb, iso_time
from .burst import decide_burst
from .sequence import Candidate, Progress, decide

logger = logging.getLogger(__name__)

ATTRIBUTED = ("unlock", "step", "restart", "wrong_order", "near_miss")  # shown in that user's log
MATCH_MARGIN = 0.15
SAVE_RETRIES = 3


def _templates(users: list[dict]) -> list[tuple[str, str, list]]:
    """(user_id, slot, samples) for every enrolled slot."""
    return [(u["id"], slot, s["template"]) for u in users
            for slot, s in sorted(u.get("slots", {}).items()) if s.get("template")]


def _sequences(users: list[dict]) -> dict[str, list[str]]:
    return {u["id"]: [slot for slot, s in sorted(u.get("slots", {}).items()) if s.get("template")] for u in users}


def _default_describe(jpeg: bytes):
    from signs.pipeline import describe

    return describe(jpeg)


def _default_enroll(key: str, images: list[bytes], others):
    from signs.pipeline import enroll_images, photo_variants

    photos = photo_variants(images[0]) if len(images) == 1 else images
    return enroll_images(key, photos, others)


def _distance(a, b) -> float:
    from signs.features import distance

    return distance(a, b)


def handle_unlock(job: dict, *, db: LockDb, blobs: Blobs, results: Queue, worker_id: str,
                  describe_fn: Callable = _default_describe, now: Callable[[], float] = time.time) -> dict:
    """Decide one capture, log it once, update the user's progress, answer the device."""
    existing = db.get_attempt(job["job_id"])
    if existing is not None:  # redelivery: answer again, never log or advance twice
        results.send({"job_id": job["job_id"], "image_id": job["image_id"], "outcome": existing["device"]})
        return existing

    settings = db.get_settings()
    attempt: dict[str, Any] = {"id": job["job_id"], "at": iso_time(job["received_at"]), "worker": worker_id,
                               "image_id": job["image_id"], "s3_key": job["s3_key"]}
    if not settings["lock_enabled"]:
        attempt.update(kind="lock_disabled", device="denied")
    else:
        try:
            descriptor = describe_fn(blobs.get(job["s3_key"]))
        except ValueError as err:  # undecodable capture
            logger.warning("job %s: image not usable: %s", job["job_id"], err)
            descriptor, attempt["kind"], attempt["device"] = None, "error", "neutral"
        if "kind" not in attempt:
            attempt.update(_decide_and_save(db, descriptor, job["received_at"], now(), settings))

    attempt["decision"] = "approved" if attempt["device"] == "approved" else "denied"
    attempt["latency_ms"] = int(max(0.0, now() - job["received_at"]) * 1000)
    if not db.put_attempt(attempt):  # another worker finished the same job first
        attempt = db.get_attempt(job["job_id"]) or attempt
    results.send({"job_id": job["job_id"], "image_id": job["image_id"], "outcome": attempt["device"]})
    return attempt


def _decide_and_save(db: LockDb, descriptor, captured_at: float, now: float, settings: dict) -> dict:
    for _ in range(SAVE_RETRIES):
        users = db.list_users()
        names = {u["id"]: u["username"] for u in users}
        candidates = None
        if descriptor is not None:
            candidates = [Candidate(uid, slot, min(_distance(descriptor, s) for s in samples))
                          for uid, slot, samples in _templates(users)]
        versions: dict[str, int] = {}

        def progress_of(uid: str) -> Progress:
            p = db.get_progress(uid)
            versions[uid] = p.pop("version")
            return Progress(**p)

        out = decide(candidates, _sequences(users), progress_of, now=now, captured_at=captured_at,
                     threshold=float(settings["match_threshold"]), margin=MATCH_MARGIN,
                     step_timeout_s=float(settings["step_timeout_s"]))
        if out.new_progress is not None and out.user_id:
            p = out.new_progress
            saved = db.save_progress(out.user_id, {"position": p.position, "last_step_at": p.last_step_at,
                                                   "last_capture_at": p.last_capture_at}, versions[out.user_id])
            if not saved:  # another worker moved this user's progress: decide again on fresh state
                continue
        fields: dict[str, Any] = {"kind": out.kind, "device": out.device}
        if out.distance is not None:
            fields["distance"] = round(float(out.distance), 3)
        if out.kind in ATTRIBUTED:
            fields.update(user_id=out.user_id, username=names.get(out.user_id), slot=out.slot,
                          status=out.status, details=out.details(), step=out.step, steps_total=out.steps_total)
        return fields
    return {"kind": "conflict", "device": "neutral"}


def handle_burst(job: dict, *, db: LockDb, blobs: Blobs, results: Queue, worker_id: str,
                 describe_fn: Callable = _default_describe, now: Callable[[], float] = time.time) -> dict:
    """Decide one burst (= one gesture-password attempt), log it once, answer the device."""
    def answer(outcome: str) -> None:
        results.send({"job_id": job["job_id"], "burst_id": job["burst_id"], "outcome": outcome})

    existing = db.get_attempt(job["job_id"])
    if existing is not None:  # redelivery: answer again, never log twice
        answer(existing["device"])
        return existing

    settings = db.get_settings()
    attempt: dict[str, Any] = {"id": job["job_id"], "at": iso_time(job["received_at"]), "worker": worker_id,
                               "burst_id": job["burst_id"], "s3_keys": list(job["s3_keys"])}
    if not settings["lock_enabled"]:
        attempt.update(kind="lock_disabled", device="denied")
    else:
        descriptors = []
        for key in job["s3_keys"]:
            try:
                descriptors.append(describe_fn(blobs.get(key)))
            except ValueError as err:  # undecodable photo: counts as "no hand"
                logger.warning("job %s: %s not usable: %s", job["job_id"], key, err)
                descriptors.append(None)
        users = db.list_users()
        templates = _templates(users)
        photo_candidates = [None if d is None else
                            [Candidate(uid, slot, min(_distance(d, s) for s in samples)) for uid, slot, samples in templates]
                            for d in descriptors]
        out = decide_burst(photo_candidates, _sequences(users),
                           threshold=float(settings["match_threshold"]), margin=MATCH_MARGIN)
        attempt.update(kind=out.kind, device=out.device, photos=[
            {"user_id": ph.user_id, "slots": sorted(ph.slots), "hand": ph.hand,
             "distance": None if ph.distance is None else round(float(ph.distance), 3)} for ph in out.photos])
        if out.user_id:
            names = {u["id"]: u["username"] for u in users}
            attempt.update(user_id=out.user_id, username=names.get(out.user_id), slot=out.slot,
                           status=out.status, details=out.details)

    attempt["decision"] = attempt["device"]
    attempt["latency_ms"] = int(max(0.0, now() - job["received_at"]) * 1000)
    if not db.put_attempt(attempt):  # another worker finished the same job first
        attempt = db.get_attempt(job["job_id"]) or attempt
    answer(attempt["device"])
    logger.info("burst %s (job %s): %s %s", job["burst_id"], job["job_id"], attempt["kind"], attempt.get("details", ""))
    return attempt


def handle_enroll(job: dict, *, db: LockDb, blobs: Blobs, enroll_fn: Callable = _default_enroll) -> dict:
    """Turn one uploaded photo into the user's sign for that slot."""
    import numpy as np
    from signs.matcher import SignTemplate

    users = db.list_users()
    if not any(u["id"] == job["user_id"] for u in users):
        return {"status": "skipped", "reason": "user deleted"}
    others = [SignTemplate(f"{uid}#{slot}", tuple(np.array(s, dtype=float) for s in samples))
              for uid, slot, samples in _templates(users) if uid != job["user_id"]]
    try:
        res = enroll_fn(f"{job['user_id']}#{job['slot']}", [blobs.get(job["s3_key"])], others)
    except (ValueError, OSError) as err:  # not an image
        logger.warning("enroll %s: unusable photo: %s", job["job_id"], err)
        db.set_slot_failed(job["user_id"], job["slot"], job["job_id"], "invalid_image")
        return {"status": "failed", "error": "invalid_image"}
    if res.ok:
        template = [[float(v) for v in s] for s in res.template.samples]
        db.set_slot_enrolled(job["user_id"], job["slot"], job["job_id"], job["s3_key"], template)
        return {"status": "enrolled", "samples": len(template)}
    names = {u["id"]: u["username"] for u in users}
    similar = names.get(res.similar_to.split("#")[0]) if res.similar_to else None
    db.set_slot_failed(job["user_id"], job["slot"], job["job_id"], res.error.value, similar)
    return {"status": "failed", "error": res.error.value}


def handle(job: dict, *, db: LockDb, blobs: Blobs, results: Queue, worker_id: str, **fns: Any) -> dict:
    kind = job.get("type")
    if kind == "burst":
        return handle_burst(job, db=db, blobs=blobs, results=results, worker_id=worker_id,
                            **{k: v for k, v in fns.items() if k in ("describe_fn", "now")})
    if kind == "unlock":
        return handle_unlock(job, db=db, blobs=blobs, results=results, worker_id=worker_id,
                             **{k: v for k, v in fns.items() if k in ("describe_fn", "now")})
    if kind == "enroll":
        return handle_enroll(job, db=db, blobs=blobs, **{k: v for k, v in fns.items() if k == "enroll_fn"})
    raise ValueError(f"unknown job type: {kind!r}")
