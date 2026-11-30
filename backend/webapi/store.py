"""Storage behind the web API.

``AwsWebStore`` is the real one (DynamoDB/S3 via cluster.db, enrollment by the
workers through SQS). ``MemoryWebStore`` keeps everything in memory so the
frontend can be developed with ``python run.py`` and no AWS: uploads are
accepted as-is (no recognition) and new accounts get a few demo log lines.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from werkzeug.security import check_password_hash, generate_password_hash

SLOTS = ("1", "2", "3")
TIMEZONE = ZoneInfo(os.environ.get("LOCKMAXX_TIMEZONE", "America/Sao_Paulo"))

ENROLL_ERRORS = {
    "too_few_samples": "No hand was detected in the photo. Use a clear, well-lit photo with the whole hand visible.",
    "inconsistent": "This photo could not be turned into a reliable sign. Try another photo.",
    "too_similar": "This sign is too similar to another user's sign. Choose a different hand sign.",
    "invalid_image": "The image could not be read.",
}


class StoreError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message, self.status = message, status


class UsernameTaken(StoreError):
    def __init__(self) -> None:
        super().__init__("Username already exists", 400)


def local_time(iso: str) -> str:
    """'2026-11-18 14:32:10' in the lock's time zone (the frontend shows it as-is)."""
    return datetime.fromisoformat(iso).astimezone(TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")


def log_entry(attempt: dict) -> dict:
    return {"timestamp": local_time(attempt["at"]), "status": attempt.get("status", "Failed"),
            "gesture_id": int(attempt["slot"]) if attempt.get("slot") else None,
            "details": attempt.get("details", "")}


def user_summary(user: dict) -> dict:
    """What the admin list shows: never the password hash or the sign templates."""
    slots = user.get("slots") or {}
    return {"id": user["id"], "username": user["username"], "created_at": local_time(user["created_at"])
            if user.get("created_at") else None, "is_admin": bool(user.get("is_admin")),
            "active_slots": sum(1 for s in SLOTS if (slots.get(s) or {}).get("template"))}


# --- AWS --------------------------------------------------------------------------

class AwsWebStore:
    mode = "aws"
    WORKER_ONLINE_S = 30
    DEVICE_ONLINE_S = 60

    def __init__(self, db, blobs, jobs, *, wait_s: float = 12.0, poll_s: float = 0.4) -> None:
        self.db, self.blobs, self.jobs = db, blobs, jobs
        self.wait_s, self.poll_s = wait_s, poll_s

    @classmethod
    def from_env(cls) -> AwsWebStore:
        from cluster.aws import Blobs, Queue
        from cluster.config import ClusterConfig
        from cluster.db import LockDb

        cfg = ClusterConfig.from_env()
        return cls(LockDb(cfg.table, region=cfg.region), Blobs(cfg.bucket, region=cfg.region),
                   Queue(cfg.jobs_queue_url, region=cfg.region))

    def register(self, username: str, password: str) -> dict:
        from cluster.db import UsernameTaken as DbTaken

        try:
            return self.db.create_user(username, generate_password_hash(password))
        except DbTaken:
            raise UsernameTaken() from None

    def authenticate(self, username: str, password: str) -> dict | None:
        user = self.db.find_user(username)
        return user if user and check_password_hash(user["password_hash"], password) else None

    def get_user(self, user_id: str) -> dict | None:
        return self.db.get_user(user_id)

    def change_password(self, user_id: str, current: str, new: str) -> bool:
        user = self.db.get_user(user_id)
        if not user or not check_password_hash(user["password_hash"], current):
            return False
        self.db.set_password_hash(user_id, generate_password_hash(new))
        return True

    def _workers_online(self) -> bool:
        return any(time.time() - w["last_heartbeat"] < self.WORKER_ONLINE_S for w in self.db.workers())

    def upload_gesture(self, user_id: str, slot: str, jpeg: bytes) -> str:
        """Store the photo and wait for a worker to turn it into the slot's sign. Returns its URL."""
        from cluster.db import new_id

        if not self._workers_online():
            raise StoreError("The recognition service is offline. Try again in a few minutes.", 503)
        job_id = new_id()
        key = f"gestures/{user_id}/slot{slot}/{job_id}.jpg"
        try:
            self.blobs.put(key, jpeg)
        except Exception as err:
            raise StoreError("Failed to upload image to storage", 500) from err
        self.db.set_slot_pending(user_id, slot, job_id)
        self.jobs.send({"type": "enroll", "job_id": job_id, "user_id": user_id, "slot": slot, "s3_key": key})

        deadline = time.time() + self.wait_s
        while time.time() < deadline:
            s = (self.db.get_user(user_id) or {}).get("slots", {}).get(slot, {})
            if s.get("pending_job") != job_id:  # the worker finished (or a newer upload replaced it)
                err = s.get("last_error") or {}
                if err.get("job") == job_id:
                    raise StoreError(ENROLL_ERRORS.get(err.get("error"), "The sign could not be registered."), 400)
                if s.get("s3_key") == key:
                    return self.blobs.url(key, expires_s=3600)
                raise StoreError("This slot was changed by another upload.", 409)
            time.sleep(self.poll_s)
        raise StoreError("Timed out waiting for the recognition service. Try again.", 503)

    def gesture_urls(self, user_id: str) -> dict[str, str | None]:
        slots = (self.db.get_user(user_id) or {}).get("slots", {})
        return {s: (self.blobs.url(slots[s]["s3_key"], expires_s=3600)
                    if slots.get(s, {}).get("template") and slots[s].get("s3_key") else None) for s in SLOTS}

    def active_slots(self, user_id: str) -> int:
        slots = (self.db.get_user(user_id) or {}).get("slots", {})
        return sum(1 for s in SLOTS if slots.get(s, {}).get("template"))

    def user_logs(self, user_id: str, limit: int = 50) -> list[dict]:
        return [log_entry(a) for a in self.db.user_logs(user_id, limit)]

    def list_users(self) -> list[dict]:
        return [user_summary(u) for u in self.db.list_users()]

    def delete_user(self, user_id: str) -> dict | None:
        user = self.db.delete_user(user_id)
        if user is not None:
            self.blobs.delete_prefix(f"gestures/{user_id}/")
        return user

    BROKER_REPORT_S = 35  # the gateway reports the broker's client count every 10 s

    def components(self) -> dict:
        """Live state of each part, for the status bar."""
        now = time.time()
        workers = sum(1 for w in self.db.workers() if now - w["last_heartbeat"] < self.WORKER_ONLINE_S)
        dev = self.db.device_status()
        broker = dev["clients_at"] is not None and now - dev["clients_at"] < self.BROKER_REPORT_S
        clients = int(dev["clients"] or 0) if broker else 0
        return {"server": True, "workers": workers, "broker": broker,
                "device": {"connected": clients > 0, "clients": clients,
                           "last_photo_s": None if dev["last_seen"] is None else int(max(0, now - dev["last_seen"]))}}

    def system_status(self, components: dict | None = None) -> tuple[bool, str]:
        c = components or self.components()
        if not c["workers"]:
            return False, "Offline"
        if not c["device"]["connected"]:
            last = c["device"]["last_photo_s"]
            if c["broker"] or last is None or last > self.DEVICE_ONLINE_S:  # no broker report: fall back to photos
                return False, "Lock device offline"
        return True, "Active"


# --- in-memory (local frontend development) ------------------------------------

class MemoryWebStore:
    mode = "memory"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._users: dict[str, dict] = {}
        self._by_name: dict[str, str] = {}
        self.images: dict[tuple[str, str], tuple[bytes, int]] = {}  # (user, slot) -> (jpeg, version)

    def register(self, username: str, password: str) -> dict:
        with self._lock:
            if username.lower() in self._by_name:
                raise UsernameTaken()
            uid = f"u_{uuid.uuid4().hex[:10]}"
            now = datetime.now(timezone.utc)
            self._users[uid] = {"id": uid, "username": username, "password_hash": generate_password_hash(password),
                                "logs": [
                                    {"at": now.isoformat(), "status": "Success", "slot": "1",
                                     "details": "Matched slot 1 (step 1 of 3) [demo]"},
                                    {"at": now.isoformat(), "status": "Failed", "slot": "2",
                                     "details": "Wrong order: showed slot 3, expected slot 2 [demo]"},
                                ]}
            self._by_name[username.lower()] = uid
            return dict(self._users[uid])

    def authenticate(self, username: str, password: str) -> dict | None:
        uid = self._by_name.get(username.lower())
        user = self._users.get(uid) if uid else None
        return user if user and check_password_hash(user["password_hash"], password) else None

    def get_user(self, user_id: str) -> dict | None:
        return self._users.get(user_id)

    def change_password(self, user_id: str, current: str, new: str) -> bool:
        user = self._users.get(user_id)
        if not user or not check_password_hash(user["password_hash"], current):
            return False
        user["password_hash"] = generate_password_hash(new)
        return True

    def upload_gesture(self, user_id: str, slot: str, jpeg: bytes) -> str:
        with self._lock:
            version = self.images.get((user_id, slot), (b"", 0))[1] + 1
            self.images[(user_id, slot)] = (jpeg, version)
        return f"/api/local-gesture/{slot}?v={version}"

    def gesture_urls(self, user_id: str) -> dict[str, str | None]:
        return {s: (f"/api/local-gesture/{s}?v={self.images[(user_id, s)][1]}" if (user_id, s) in self.images else None)
                for s in SLOTS}

    def active_slots(self, user_id: str) -> int:
        return sum(1 for s in SLOTS if (user_id, s) in self.images)

    def user_logs(self, user_id: str, limit: int = 50) -> list[dict]:
        return [log_entry(a) for a in self._users.get(user_id, {}).get("logs", [])][:limit]

    def list_users(self) -> list[dict]:
        return [user_summary({**u, "slots": {s: {"template": True} for (uid, s) in self.images if uid == u["id"]}})
                for u in self._users.values()]

    def delete_user(self, user_id: str) -> dict | None:
        with self._lock:
            user = self._users.pop(user_id, None)
            if user is not None:
                self._by_name.pop(user["username"].lower(), None)
                for key in [k for k in self.images if k[0] == user_id]:
                    del self.images[key]
        return user

    def components(self) -> dict:
        return {"server": True, "workers": 1, "broker": True,
                "device": {"connected": True, "clients": 1, "last_photo_s": None}}

    def system_status(self, components: dict | None = None) -> tuple[bool, str]:
        return True, "Active (local mock)"


def default_store():
    return AwsWebStore.from_env() if os.environ.get("LOCKMAXX_WEB_MODE", "memory").lower() == "aws" else MemoryWebStore()
