"""Tests for the web API (spec v2), called cross-origin by the friend's frontend.

Part 1 uses the in-memory store (what `python -m webapi` uses locally).
Part 2 runs the whole system on simulated AWS (moto): the web API, a live
worker thread with the real MediaPipe model, the gateway and the device.
"""

from __future__ import annotations

import io
import re
import threading
import time

import numpy as np
import pytest
from PIL import Image

from conftest import jpeg_bytes, public_fixture
from webapi import create_app

FRONTEND_ORIGIN = "http://localhost:5000"


def login(client, username="alice", password="secret1"):
    return client.post("/api/login", json={"username": username, "password": password})


def register(client, username="alice", password="secret1"):
    return client.post("/api/register", json={"username": username, "password": password})


def upload(client, slot, data: bytes, name="sign.jpg", origin=None):
    return client.post("/api/upload-gesture", data={"gesture_id": str(slot), "gesture_image": (io.BytesIO(data), name)},
                       content_type="multipart/form-data", headers={"Origin": origin} if origin else {})


# ======================= part 1: local (in-memory) mode ===========================


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("LOCKMAXX_WEB_MODE", raising=False)
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def test_register_starts_session(client) -> None:
    r = register(client)
    assert r.status_code == 201 and r.get_json() == {"success": True, "redirect_url": "/profile"}
    assert client.get("/api/status").get_json()["username"] == "alice"


def test_cors_preflight_and_headers(client) -> None:
    pre = client.options("/api/login", headers={"Origin": FRONTEND_ORIGIN, "Access-Control-Request-Method": "POST",
                                                "Access-Control-Request-Headers": "content-type"})
    assert pre.status_code == 204
    assert pre.headers["Access-Control-Allow-Origin"] == FRONTEND_ORIGIN
    assert pre.headers["Access-Control-Allow-Credentials"] == "true"
    assert "POST" in pre.headers["Access-Control-Allow-Methods"]
    assert pre.headers["Access-Control-Allow-Headers"] == "Content-Type"
    r = client.post("/api/register", json={"username": "alice", "password": "secret1"},
                    headers={"Origin": FRONTEND_ORIGIN})
    assert r.status_code == 201 and r.headers["Access-Control-Allow-Origin"] == FRONTEND_ORIGIN
    assert "Origin" in r.headers["Vary"]


def test_cors_other_origins_refused(client) -> None:
    evil = "https://evil.example"
    pre = client.options("/api/login", headers={"Origin": evil, "Access-Control-Request-Method": "POST"})
    assert "Access-Control-Allow-Origin" not in pre.headers
    register(client)  # logged in (no Origin: like curl)
    r = upload(client, 1, public_fixture("Victory.jpg"), origin=evil)  # cross-site form post with the cookie
    assert r.status_code == 403 and "not allowed" in r.get_json()["error"]
    assert client.get("/api/gestures").get_json()["gestures"]["1"] is None
    get = client.get("/api/status", headers={"Origin": evil})
    assert "Access-Control-Allow-Origin" not in get.headers  # the browser hides the response


def test_cors_origins_from_env(monkeypatch) -> None:
    monkeypatch.delenv("LOCKMAXX_WEB_MODE", raising=False)
    monkeypatch.setenv("LOCKMAXX_CORS_ORIGINS", "http://192.168.0.10:5000/, https://lock.example")
    client = create_app().test_client()
    for origin in ("http://192.168.0.10:5000", "https://lock.example"):
        assert client.get("/api/status", headers={"Origin": origin}).headers["Access-Control-Allow-Origin"] == origin
    assert "Access-Control-Allow-Origin" not in client.get("/api/status", headers={"Origin": FRONTEND_ORIGIN}).headers


def test_trailing_slash_and_unknown_paths(client) -> None:
    r = client.post("/api/register/", json={"username": "alice", "password": "secret1"})
    assert r.status_code == 201
    missing = client.post("/register", json={})
    assert missing.status_code == 404
    body = missing.get_json()
    assert body["error"] == "No endpoint POST /register" and "POST /api/register" in body["endpoints"]
    wrong_method = client.get("/api/register")
    assert wrong_method.status_code == 405 and "POST /api/register" in wrong_method.get_json()["endpoints"]


def test_simple_web_ui_is_served_with_csp(client) -> None:
    page = client.get("/")
    assert page.status_code == 200 and b"<title>Lockmaxxing</title>" in page.data
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    assert page.headers["Permissions-Policy"].startswith("camera=(self)")
    assert client.get("/static/app.js").status_code == 200
    # the page posts back to its own origin: allowed even though it is not in the CORS list
    r = client.post("/api/register", json={"username": "alice", "password": "secret1"},
                    headers={"Origin": "http://localhost"})
    assert r.status_code == 201


def make_admin(client, username) -> None:
    store = client.application.extensions["lockmaxx_store"]
    store.get_user(store.authenticate(username, "secret1")["id"])["is_admin"] = True


def test_admin_endpoints_need_an_admin(client) -> None:
    assert client.get("/api/admin/users").status_code == 401
    register(client, "bob")
    assert client.get("/api/admin/users").status_code == 403
    assert client.post("/api/admin/delete-user", json={"user_id": "x"}).status_code == 403
    assert client.get("/api/status").get_json()["is_admin"] is False


def test_admin_lists_and_deletes_users(client) -> None:
    register(client, "bob")
    upload(client, 1, public_fixture("Victory.jpg"))
    client.post("/api/logout")
    register(client, "boss")
    make_admin(client, "boss")
    assert client.get("/api/status").get_json()["is_admin"] is True
    users = {u["username"]: u for u in client.get("/api/admin/users").get_json()["users"]}
    assert set(users) == {"bob", "boss"} and users["bob"]["active_slots"] == 1 and users["boss"]["is_admin"]
    assert all("password_hash" not in u for u in users.values())

    r = client.post("/api/admin/delete-user", json={"user_id": users["bob"]["id"]})
    assert r.status_code == 200 and r.get_json() == {"success": True, "deleted": "bob"}
    assert [u["username"] for u in client.get("/api/admin/users").get_json()["users"]] == ["boss"]
    assert client.post("/api/admin/delete-user", json={"user_id": users["bob"]["id"]}).status_code == 404
    assert client.post("/api/admin/delete-user", json={"user_id": users["boss"]["id"]}).status_code == 400
    client.post("/api/logout")
    assert login(client, "bob").status_code == 401  # gone
    assert register(client, "bob").status_code == 201  # the name is free again


def test_deleted_users_session_ends(client) -> None:
    other = create_app().test_client()  # a second browser, logged in as bob
    store = client.application.extensions["lockmaxx_store"]
    other.application.extensions["lockmaxx_store"] = store
    register(other, "bob")
    register(client, "boss")
    make_admin(client, "boss")
    bob = next(u for u in client.get("/api/admin/users").get_json()["users"] if u["username"] == "bob")
    client.post("/api/admin/delete-user", json={"user_id": bob["id"]})
    assert other.get("/api/gestures").status_code == 401


def test_image_urls_are_absolute(client) -> None:
    register(client)
    url = upload(client, 1, public_fixture("Victory.jpg")).get_json()["image_url"]
    assert url.startswith("http://localhost/api/local-gesture/1")
    assert client.get("/api/gestures").get_json()["gestures"]["1"] == url


@pytest.mark.parametrize(("username", "password", "error"), [
    ("al", "secret1", "Username must be"), ("bad name!", "secret1", "Username must be"), ("alice", "123", "Password must be"),
])
def test_register_validation(client, username, password, error) -> None:
    r = register(client, username, password)
    assert r.status_code == 400 and r.get_json()["success"] is False and error in r.get_json()["error"]


def test_duplicate_username(client) -> None:
    register(client)
    client.post("/api/logout")
    r = register(client, "ALICE")
    assert r.status_code == 400 and r.get_json() == {"success": False, "error": "Username already exists"}


def test_login(client) -> None:
    register(client)
    client.post("/api/logout")
    bad = login(client, password="wrong")
    assert bad.status_code == 401 and bad.get_json() == {"success": False, "error": "Invalid username or password"}
    ok = login(client)
    assert ok.status_code == 200 and ok.get_json() == {"success": True, "redirect_url": "/profile"}
    assert client.get("/api/gestures").status_code == 200


def test_api_requires_session(client) -> None:
    assert client.get("/api/gestures").status_code == 401
    assert client.get("/api/logs").status_code == 401
    assert client.post("/api/change-password", json={}).status_code == 401
    assert upload(client, 1, public_fixture("Victory.jpg")).status_code == 401
    r = client.get("/api/status")
    assert r.status_code == 401 and r.get_json() == {"system_active": False, "status_text": "Offline"}


def test_upload_and_gestures(client) -> None:
    register(client)
    assert client.get("/api/gestures").get_json() == {"gestures": {"1": None, "2": None, "3": None}}
    r = upload(client, 2, public_fixture("Victory.jpg"))
    assert r.status_code == 200 and r.get_json()["success"] is True
    url = r.get_json()["image_url"]
    gestures = client.get("/api/gestures").get_json()["gestures"]
    assert gestures["1"] is None and gestures["3"] is None and gestures["2"] == url
    img = client.get(url)
    assert img.status_code == 200 and img.data[:2] == b"\xff\xd8"


def test_upload_accepts_png_and_shrinks(client) -> None:
    register(client)
    big = Image.new("RGB", (3000, 2000), (200, 150, 100))
    buf = io.BytesIO()
    big.save(buf, "PNG")
    r = upload(client, 1, buf.getvalue(), "big.png")
    assert r.status_code == 200
    stored = Image.open(io.BytesIO(client.get(r.get_json()["image_url"]).data))
    assert stored.format == "JPEG" and max(stored.size) == 1024


@pytest.mark.parametrize(("form", "error"), [
    ({"gesture_id": "4"}, "gesture_id must be 1, 2 or 3"),
    ({"gesture_id": "1"}, "No image file provided"),
    ({"gesture_id": "1", "gesture_image": (io.BytesIO(b"not an image"), "x.jpg")}, "Invalid image file"),
])
def test_upload_validation(client, form, error) -> None:
    register(client)
    r = client.post("/api/upload-gesture", data=form, content_type="multipart/form-data")
    assert r.status_code == 400 and error in r.get_json()["error"]


def test_upload_too_large(client) -> None:
    register(client)
    r = upload(client, 1, b"\xff\xd8" + b"\x00" * (5 * 1024 * 1024))
    assert r.status_code == 413 and r.get_json()["success"] is False


def test_status(client) -> None:
    register(client)
    upload(client, 1, public_fixture("Victory.jpg"))
    upload(client, 3, public_fixture("Thumb_Up.jpg"))
    assert client.get("/api/status").get_json() == {"system_active": True, "status_text": "Active (local mock)",
                                                    "username": "alice", "active_slots": 2, "total_slots": 3,
                                                    "is_admin": False, "components": {
                                                        "server": True, "workers": 1, "broker": True,
                                                        "device": {"connected": True, "clients": 1,
                                                                   "last_photo_s": None}}}


def test_logs_format(client) -> None:
    register(client)
    logs = client.get("/api/logs").get_json()["logs"]
    assert logs and all(set(e) == {"timestamp", "status", "gesture_id", "details"} for e in logs)
    assert all(re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", e["timestamp"]) for e in logs)
    assert {e["status"] for e in logs} <= {"Success", "Failed"}


def test_change_password(client) -> None:
    register(client)
    wrong = client.post("/api/change-password", json={"current_password": "nope", "new_password": "newpass1"})
    assert wrong.status_code == 401 and wrong.get_json() == {"success": False, "error": "Current password is incorrect"}
    assert client.post("/api/change-password", json={"current_password": "secret1"}).status_code == 400
    ok = client.post("/api/change-password", json={"current_password": "secret1", "new_password": "newpass1"})
    assert ok.status_code == 200 and ok.get_json() == {"success": True, "message": "Password successfully updated!"}
    client.post("/api/logout")
    assert login(client).status_code == 401
    assert login(client, password="newpass1").status_code == 200


def test_logout(client) -> None:
    register(client)
    r = client.post("/api/logout")
    assert r.status_code == 200 and r.get_json() == {"success": True, "redirect_url": "/login"}
    assert client.get("/api/gestures").status_code == 401


def test_users_only_see_their_own_photos(client) -> None:
    register(client)
    upload(client, 1, public_fixture("Victory.jpg"))
    client.post("/api/logout")
    register(client, "bob")
    assert client.get("/api/local-gesture/1").status_code == 404
    assert client.get("/api/gestures").get_json()["gestures"]["1"] is None


# =================== part 2: full system on simulated AWS (moto) ===================


@pytest.fixture
def system(monkeypatch):
    from moto import mock_aws

    from cluster.gateway import Gateway
    from cluster.worker import Worker
    from test_cluster import Device, make_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1", "AWS_REGION": "us-east-1", "LOCKMAXX_REGION": "us-east-1",
                 "LOCKMAXX_SECRET_KEY": "test-secret"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    with mock_aws():
        aws = make_aws()
        for k, v in {"LOCKMAXX_WEB_MODE": "aws", "LOCKMAXX_TABLE": "lock", "LOCKMAXX_BUCKET": "photos",
                     "LOCKMAXX_JOBS_QUEUE_URL": aws.jobs.url, "LOCKMAXX_RESULTS_QUEUE_URL": aws.results.url}.items():
            monkeypatch.setenv(k, v)
        app = create_app()
        app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)
        worker = Worker(worker_id="worker-1", db=aws.db, blobs=aws.blobs, jobs=aws.jobs, results=aws.results)
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                worker.heartbeat()
                worker.run_once(wait_s=0)
                time.sleep(0.05)

        device = Device()
        gateway = Gateway(db=aws.db, blobs=aws.blobs, jobs=aws.jobs, publish=device.publish)

        def capture(name_or_bytes) -> str:
            data = public_fixture(name_or_bytes) if isinstance(name_or_bytes, str) else name_or_bytes
            image_id = 500 + len(device.received)
            device.send(gateway, image_id, data)
            deadline = time.time() + 20
            while time.time() < deadline:
                gateway.forward_results_once(aws.results, wait_s=0)
                if device.received and device.received[-1].get("id") == image_id:
                    return device.received[-1]["resultado"]
                time.sleep(0.05)
            raise AssertionError("no result")

        def burst(names: list[str]) -> str:
            from bridge.firmware_sim import publish_burst
            from test_burst import sink

            burst_id = 1 + len(device.received)
            publish_burst(sink(gateway), burst_id, 1000 * burst_id, [public_fixture(n) for n in names])
            deadline = time.time() + 20
            while time.time() < deadline:
                gateway.forward_results_once(aws.results, wait_s=0)
                if device.received and device.received[-1].get("burst_id") == burst_id:
                    return device.received[-1]["resultado"]
                time.sleep(0.05)
            raise AssertionError("no burst result")

        yield {"app": app, "aws": aws, "capture": capture, "burst": burst,
               "start": lambda: threading.Thread(target=loop, daemon=True).start()}
        stop.set()


def test_aws_cookie_works_cross_site(system) -> None:
    client = create_app().test_client()  # real aws config (the fixture's app relaxes Secure for plain http)
    r = client.post("/api/register", json={"username": "carol", "password": "secret1"},
                    headers={"Origin": FRONTEND_ORIGIN}, base_url="https://api.example")
    cookie = r.headers["Set-Cookie"]
    assert r.status_code == 201
    assert all(attr in cookie for attr in ("Secure", "HttpOnly", "SameSite=None", "Partitioned")), cookie


def test_upload_needs_running_workers(system) -> None:
    client = system["app"].test_client()
    register(client)
    r = upload(client, 1, public_fixture("Victory.jpg"))
    assert r.status_code == 503 and "offline" in r.get_json()["error"]


@pytest.mark.usefixtures("model_required")
def test_full_system_gesture_password(system) -> None:
    system["start"]()
    client = system["app"].test_client()
    register(client)

    # 1. Register a 3-sign password through the API; a worker builds each sign.
    for slot, name in ((1, "Victory.jpg"), (2, "Thumb_Up.jpg"), (3, "Pointing_Up.jpg")):
        r = upload(client, slot, public_fixture(name))
        assert r.status_code == 200, r.get_json()
        assert "photos" in r.get_json()["image_url"]  # presigned S3 URL
    status = client.get("/api/status").get_json()
    assert status["active_slots"] == 3 and status["username"] == "alice"
    assert status == {**status, "system_active": False, "status_text": "Lock device offline"}  # no capture yet

    # 2. A photo without a hand is refused with a clear message; the slot keeps its sign.
    r = upload(client, 2, jpeg_bytes(np.full((480, 640, 3), 128, dtype=np.uint8)))
    assert r.status_code == 400 and "No hand was detected" in r.get_json()["error"]
    assert client.get("/api/status").get_json()["active_slots"] == 3

    # 3. Another user cannot register a sign that is too close to Alice's.
    client.post("/api/logout")
    register(client, "bob")
    r = upload(client, 1, public_fixture("Victory.jpg"))
    assert r.status_code == 400 and "too similar" in r.get_json()["error"]
    client.post("/api/logout")
    login(client)

    # 4. At the door (firmware burst mode): the three signs in one burst, in order, open the lock.
    burst = system["burst"]
    assert burst(["Victory.jpg", "Thumb_Up.jpg", "Pointing_Up.jpg"]) == "aprovado"
    assert burst(["Victory.jpg", "Pointing_Up.jpg", "Thumb_Up.jpg"]) == "reprovado"  # wrong order
    assert client.get("/api/status").get_json()["system_active"] is True  # device seen, worker online
    # single-shot mode (firmware debug option) still works, one sign per capture
    capture = system["capture"]
    assert [capture(n) for n in ("Victory.jpg", "Thumb_Up.jpg", "Pointing_Up.jpg")] == \
        ["reprovado", "reprovado", "aprovado"]

    logs = client.get("/api/logs").get_json()["logs"]
    assert [(e["status"], e["gesture_id"], e["details"]) for e in reversed(logs)] == [
        ("Success", None, "Unlocked: slots 1, 2, 3 matched in order"),
        ("Failed", 2, "Photo 2 of 3: showed slot 3, expected slot 2"),
        ("Success", 1, "Matched slot 1 (step 1 of 3)"),
        ("Success", 2, "Matched slot 2 (step 2 of 3)"),
        ("Success", 3, "Matched slot 3: unlocked (3 of 3)"),
    ]
    client.post("/api/logout")
    login(client, "bob")
    assert client.get("/api/logs").get_json()["logs"] == []  # Alice's attempts are not Bob's
