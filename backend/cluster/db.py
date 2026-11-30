"""DynamoDB access for the whole system (one table, ``pk``/``sk`` string keys).

Item layout:

  pk="USER"         sk=<user_id>      username, password_hash, created_at,
                                      slots: {"1": {...}, "2": {...}, "3": {...}}
  pk="USERNAME"     sk=<username>     user_id  (makes usernames unique)
  pk="PROGRESS"     sk=<user_id>      sequence progress at the door (position, times, version)
  pk="ATTEMPT"      sk=<attempt_id>   every capture the device sent; ids start with a
                                      13-digit millisecond timestamp, so sk order = time order
  pk="ULOG#<user>"  sk=<attempt_id>   copy of the attempts attributed to that user (fast /api/logs)
  pk="SETTINGS"     sk="SETTINGS"     match_threshold, step_timeout_s, lock_enabled
  pk="WORKER"       sk=<worker_id>    last_heartbeat, jobs_done (TTL: expires_at)
  pk="DEVICE"       sk="DEVICE"       last_seen

A slot is {"s3_key", "template" (JSON list of descriptors), "updated_at"} once a
worker enrolled it; "pending_job"/"last_error" track an upload in progress.

No numpy/MediaPipe dependency, so the web Lambda stays small: templates are
stored and returned as JSON lists.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

SLOTS = ("1", "2", "3")
DEFAULT_SETTINGS = {"match_threshold": 1.7, "step_timeout_s": 15.0, "lock_enabled": True}
WORKER_TTL_S = 300


class UsernameTaken(Exception):
    pass


def iso_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _to_db(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return Decimal(str(round(value, 6)))
    if isinstance(value, dict):
        return {k: _to_db(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_to_db(v) for v in value]
    return value


def _from_db(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _from_db(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_from_db(v) for v in value]
    return value


def _condition_failed(err: ClientError) -> bool:
    code = err.response.get("Error", {}).get("Code")
    if code == "TransactionCanceledException":
        return any(r.get("Code") == "ConditionalCheckFailed"
                   for r in err.response.get("CancellationReasons", []))
    return code == "ConditionalCheckFailedException"


def new_id(prefix: str = "") -> str:
    """Time-ordered unique id: 13-digit epoch ms + 6 random hex chars."""
    return f"{prefix}{int(time.time() * 1000):013d}-{uuid.uuid4().hex[:6]}"


def _strip(item: dict) -> dict:
    out = _from_db(item)
    out["id"] = out.pop("sk")
    out.pop("pk", None)
    return out


class LockDb:
    def __init__(self, table_name: str, resource: Any = None, region: str | None = None) -> None:
        self._resource = resource or boto3.resource("dynamodb", region_name=region)
        self._table = self._resource.Table(table_name)
        self._name = table_name

    # --- accounts ------------------------------------------------------------

    def _user(self, item: dict) -> dict:
        u = _strip(item)
        slots = u.get("slots") or {}
        for slot in slots.values():
            if isinstance(slot.get("template"), str):
                slot["template"] = json.loads(slot["template"])
        u["slots"] = slots
        return u

    def create_user(self, username: str, password_hash: str) -> dict:
        """Atomically reserve the username and create the user. Raises UsernameTaken."""
        user_id = f"u_{uuid.uuid4().hex[:10]}"

        def put(item: dict, cond: str) -> dict:
            # resource.meta.client already converts Python values to DynamoDB types
            return {"Put": {"TableName": self._name, "ConditionExpression": cond, "Item": item}}

        try:
            self._resource.meta.client.transact_write_items(TransactItems=[
                put({"pk": "USERNAME", "sk": username.lower(), "user_id": user_id}, "attribute_not_exists(pk)"),
                put({"pk": "USER", "sk": user_id, "username": username, "password_hash": password_hash,
                     "created_at": iso_time(time.time()), "slots": {}}, "attribute_not_exists(pk)"),
            ])
        except ClientError as err:
            if _condition_failed(err):
                raise UsernameTaken(username) from None
            raise
        return self.get_user(user_id)

    def find_user(self, username: str) -> dict | None:
        item = self._table.get_item(Key={"pk": "USERNAME", "sk": username.lower()}).get("Item")
        return self.get_user(item["user_id"]) if item else None

    def get_user(self, user_id: str) -> dict | None:
        item = self._table.get_item(Key={"pk": "USER", "sk": user_id}).get("Item")
        return self._user(item) if item else None

    def list_users(self) -> list[dict]:
        items, kwargs = [], {"KeyConditionExpression": Key("pk").eq("USER")}
        while True:
            resp = self._table.query(**kwargs)
            items.extend(resp["Items"])
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return sorted((self._user(i) for i in items), key=lambda u: u["created_at"])

    def set_password_hash(self, user_id: str, password_hash: str) -> None:
        self._table.update_item(Key={"pk": "USER", "sk": user_id},
                                UpdateExpression="SET password_hash = :h",
                                ExpressionAttributeValues={":h": password_hash})

    def set_admin(self, user_id: str, admin: bool = True) -> None:
        """Only from the operator's CLI (clusterctl.py make-admin); no API can grant it."""
        self._table.update_item(Key={"pk": "USER", "sk": user_id}, UpdateExpression="SET is_admin = :a",
                                ConditionExpression=Attr("pk").exists(), ExpressionAttributeValues={":a": admin})

    def delete_user(self, user_id: str) -> dict | None:
        """Remove the account, its username, door progress and its log copy. Returns the deleted
        user (None if it did not exist). The shared attempt history (pk=ATTEMPT) is kept."""
        user = self.get_user(user_id)
        if user is None:
            return None
        keys = [{"pk": "USER", "sk": user_id}, {"pk": "USERNAME", "sk": user["username"].lower()},
                {"pk": "PROGRESS", "sk": user_id}]
        kwargs: dict[str, Any] = {"KeyConditionExpression": Key("pk").eq(f"ULOG#{user_id}"),
                                  "ProjectionExpression": "pk, sk"}
        while True:
            resp = self._table.query(**kwargs)
            keys += [{"pk": i["pk"], "sk": i["sk"]} for i in resp["Items"]]
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        with self._table.batch_writer() as batch:
            for key in keys:
                batch.delete_item(Key=key)
        return user

    # --- gesture slots -------------------------------------------------------

    def set_slot_pending(self, user_id: str, slot: str, job_id: str) -> None:
        """Mark an upload in progress. The previous sign stays active until it succeeds."""
        current = (self.get_user(user_id) or {}).get("slots", {}).get(slot, {})
        current = {k: v for k, v in current.items() if k != "last_error"}
        if isinstance(current.get("template"), list):
            current["template"] = json.dumps(current["template"])
        self._table.update_item(
            Key={"pk": "USER", "sk": user_id},
            UpdateExpression="SET slots.#s = :v",
            ExpressionAttributeNames={"#s": slot},
            ExpressionAttributeValues={":v": _to_db({**current, "pending_job": job_id})},
        )

    def set_slot_enrolled(self, user_id: str, slot: str, job_id: str, s3_key: str,
                          template: list[list[float]]) -> bool:
        """Replace the slot's sign; ignored if a newer upload replaced this job."""
        return self._finish_slot(user_id, slot, job_id, {
            "s3_key": s3_key, "template": json.dumps(template), "updated_at": iso_time(time.time())})

    def set_slot_failed(self, user_id: str, slot: str, job_id: str, error: str,
                        similar_to: str | None = None) -> bool:
        """Record why an upload failed; the previous sign (if any) stays active."""
        current = (self.get_user(user_id) or {}).get("slots", {}).get(slot, {})
        keep = {k: v for k, v in current.items() if k in ("s3_key", "template", "updated_at")}
        if isinstance(keep.get("template"), list):
            keep["template"] = json.dumps(keep["template"])
        return self._finish_slot(user_id, slot, job_id,
                                 {**keep, "last_error": {"error": error, "similar_to": similar_to, "job": job_id}})

    def _finish_slot(self, user_id: str, slot: str, job_id: str, value: dict) -> bool:
        try:
            self._table.update_item(
                Key={"pk": "USER", "sk": user_id},
                UpdateExpression="SET slots.#s = :v",
                ConditionExpression=Attr(f"slots.{slot}.pending_job").eq(job_id),
                ExpressionAttributeNames={"#s": slot},
                ExpressionAttributeValues={":v": _to_db(value)},
            )
            return True
        except ClientError as err:
            if _condition_failed(err):
                return False
            raise

    # --- sequence progress -------------------------------------------------

    def get_progress(self, user_id: str) -> dict:
        item = self._table.get_item(Key={"pk": "PROGRESS", "sk": user_id}).get("Item")
        p = _from_db(item) if item else {}
        return {"position": int(p.get("position", 0)), "last_step_at": float(p.get("last_step_at", 0.0)),
                "last_capture_at": float(p.get("last_capture_at", 0.0)), "version": int(p.get("version", 0))}

    def save_progress(self, user_id: str, progress: dict, expected_version: int) -> bool:
        """Optimistic write: False if another worker updated the progress first."""
        item = {"pk": "PROGRESS", "sk": user_id, "position": progress["position"],
                "last_step_at": progress["last_step_at"], "last_capture_at": progress["last_capture_at"],
                "version": expected_version + 1}
        cond = Attr("version").eq(expected_version) if expected_version else Attr("pk").not_exists()
        try:
            self._table.put_item(Item=_to_db(item), ConditionExpression=cond)
            return True
        except ClientError as err:
            if _condition_failed(err):
                return False
            raise

    # --- settings ------------------------------------------------------------

    def get_settings(self) -> dict:
        item = self._table.get_item(Key={"pk": "SETTINGS", "sk": "SETTINGS"}).get("Item") or {}
        stored = _from_db(item)
        return {k: stored.get(k, v) for k, v in DEFAULT_SETTINGS.items()}

    def update_settings(self, **changes: Any) -> dict:
        merged = {**self.get_settings(), **{k: v for k, v in changes.items() if v is not None}}
        self._table.put_item(Item={"pk": "SETTINGS", "sk": "SETTINGS", **_to_db(merged)})
        return merged

    # --- attempt log ---------------------------------------------------------

    def put_attempt(self, attempt: dict) -> bool:
        """Write once: False if this attempt id already exists (a redelivered job).

        Attempts attributed to a user are copied under that user's log partition.
        """
        body = _to_db({k: v for k, v in attempt.items() if k != "id"})
        try:
            self._table.put_item(Item={"pk": "ATTEMPT", "sk": attempt["id"], **body},
                                 ConditionExpression=Attr("sk").not_exists())
        except ClientError as err:
            if _condition_failed(err):
                return False
            raise
        if attempt.get("user_id"):
            self._table.put_item(Item={"pk": f"ULOG#{attempt['user_id']}", "sk": attempt["id"], **body})
        return True

    def get_attempt(self, attempt_id: str) -> dict | None:
        item = self._table.get_item(Key={"pk": "ATTEMPT", "sk": attempt_id}).get("Item")
        return _strip(item) if item else None

    def user_logs(self, user_id: str, limit: int = 50) -> list[dict]:
        resp = self._table.query(KeyConditionExpression=Key("pk").eq(f"ULOG#{user_id}"),
                                 ScanIndexForward=False, Limit=limit)
        return [_strip(i) for i in resp["Items"]]

    def list_attempts(self, limit: int, before: str | None = None) -> tuple[list[dict], bool]:
        """All attempts, newest first, older than ``before``. Returns (items, more_available)."""
        cond = Key("pk").eq("ATTEMPT") & (Key("sk").lt(before) if before else Key("sk").gt(" "))
        resp = self._table.query(KeyConditionExpression=cond, ScanIndexForward=False, Limit=limit)
        return [_strip(i) for i in resp["Items"]], "LastEvaluatedKey" in resp

    # --- workers & device ----------------------------------------------------

    def heartbeat(self, worker_id: str, jobs_done: int) -> None:
        now = time.time()
        self._table.put_item(Item={"pk": "WORKER", "sk": worker_id, "last_heartbeat": _to_db(now),
                                   "jobs_done": jobs_done, "expires_at": int(now + WORKER_TTL_S)})

    def workers(self) -> list[dict]:
        resp = self._table.query(KeyConditionExpression=Key("pk").eq("WORKER"))
        out = [{"id": w["sk"], "last_heartbeat": float(w["last_heartbeat"]), "jobs_done": int(w["jobs_done"])}
               for w in (_from_db(i) for i in resp["Items"])]
        return sorted(out, key=lambda w: w["id"])

    def touch_device(self, at: float | None = None) -> None:
        """The device sent a photo."""
        self._table.update_item(Key={"pk": "DEVICE", "sk": "DEVICE"}, UpdateExpression="SET last_seen = :t",
                                ExpressionAttributeValues={":t": _to_db(at or time.time())})

    def set_device_clients(self, clients: int, at: float | None = None) -> None:
        """How many devices are connected to the broker right now (reported by the gateway)."""
        self._table.update_item(Key={"pk": "DEVICE", "sk": "DEVICE"},
                                UpdateExpression="SET clients = :c, clients_at = :t",
                                ExpressionAttributeValues={":c": int(clients), ":t": _to_db(at or time.time())})

    def device_status(self) -> dict:
        """{"last_seen": last photo, "clients": connected devices, "clients_at": when the broker reported it}."""
        item = self._table.get_item(Key={"pk": "DEVICE", "sk": "DEVICE"}).get("Item") or {}
        return {k: (float(item[k]) if k in item else None) for k in ("last_seen", "clients", "clients_at")}

    def device_last_seen(self) -> float | None:
        return self.device_status()["last_seen"]
