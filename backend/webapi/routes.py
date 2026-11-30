"""The 7 endpoints of 'Lockmaxxing Backend API Specification (v2)', as a Flask blueprint.

Request/response shapes follow the spec exactly. The logged-in user is
``session['user_id']`` (Flask's signed session cookie); nothing in the request
body or form identifies the user.
"""

from __future__ import annotations

import io
import re

from flask import Blueprint, current_app, jsonify, request, send_file, session

from .images import MAX_UPLOAD_BYTES, normalize_photo
from .store import SLOTS, StoreError

bp = Blueprint("webapi", __name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD = 6


def store():
    return current_app.extensions["lockmaxx_store"]


def fail(message: str, status: int):
    return jsonify({"success": False, "error": message}), status


def current_user_id() -> str | None:
    uid = session.get("user_id")
    if uid and store().get_user(uid) is None:  # account gone (e.g. database reset)
        session.clear()
        return None
    return uid


def start_session(user: dict) -> None:
    session.clear()
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session.permanent = True


# --- 1-2. login / register ---------------------------------------------------------

@bp.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    user = store().authenticate(str(data.get("username", "")).strip(), str(data.get("password", "")))
    if user is None:
        return fail("Invalid username or password", 401)
    start_session(user)
    return jsonify({"success": True, "redirect_url": "/profile"}), 200


@bp.post("/api/register")
def register():
    data = request.get_json(silent=True) or {}
    username, password = str(data.get("username", "")).strip(), str(data.get("password", ""))
    if not USERNAME_RE.match(username):
        return fail("Username must be 3-32 characters: letters, digits, '.', '_' or '-'", 400)
    if len(password) < MIN_PASSWORD:
        return fail(f"Password must be at least {MIN_PASSWORD} characters", 400)
    try:
        user = store().register(username, password)
    except StoreError as err:
        return fail(err.message, err.status)
    start_session(user)
    return jsonify({"success": True, "redirect_url": "/profile"}), 201


# --- 3-4. gesture slots -------------------------------------------------------------

@bp.get("/api/gestures")
def gestures():
    uid = current_user_id()
    if not uid:
        return fail("Not logged in", 401)
    try:
        return jsonify({"gestures": {s: absolute(u) for s, u in store().gesture_urls(uid).items()}}), 200
    except Exception:
        current_app.logger.exception("gestures failed")
        return fail("Unable to retrieve gestures", 500)


@bp.post("/api/upload-gesture")
def upload_gesture():
    uid = current_user_id()
    if not uid:
        return fail("Not logged in", 401)
    slot = str(request.form.get("gesture_id", "")).strip()
    if slot not in SLOTS:
        return fail("gesture_id must be 1, 2 or 3", 400)
    file = request.files.get("gesture_image")
    if file is None:
        return fail("No image file provided", 400)
    try:
        jpeg = normalize_photo(file.read(MAX_UPLOAD_BYTES + 1))
    except ValueError:
        return fail("Invalid image file. Upload a JPEG, PNG or WEBP photo.", 400)
    try:
        url = store().upload_gesture(uid, slot, jpeg)
    except StoreError as err:
        return fail(err.message, err.status)
    return jsonify({"success": True, "image_url": absolute(url)}), 200


# --- 5-6. status / logs ---------------------------------------------------------------

@bp.get("/api/status")
def status():
    uid = current_user_id()
    if not uid:
        return jsonify({"system_active": False, "status_text": "Offline"}), 401
    try:
        components = store().components()
        active, text = store().system_status(components)
        return jsonify({"system_active": active, "status_text": text, "username": session.get("username"),
                        "active_slots": store().active_slots(uid), "total_slots": len(SLOTS),
                        "is_admin": bool((store().get_user(uid) or {}).get("is_admin")),
                        "components": components}), 200
    except Exception:
        current_app.logger.exception("status failed")
        return jsonify({"system_active": False, "status_text": "Offline"}), 500


@bp.get("/api/logs")
def logs():
    uid = current_user_id()
    if not uid:
        return fail("Not logged in", 401)
    try:
        return jsonify({"logs": store().user_logs(uid)}), 200
    except Exception:
        current_app.logger.exception("logs failed")
        return fail("Unable to retrieve access logs", 500)


# --- 7. change password ----------------------------------------------------------------

@bp.post("/api/change-password")
def change_password():
    uid = current_user_id()
    if not uid:
        return fail("Not logged in", 401)
    data = request.get_json(silent=True) or {}
    current, new = str(data.get("current_password", "")), str(data.get("new_password", ""))
    if not current or not new:
        return fail("Missing fields", 400)
    if len(new) < MIN_PASSWORD:
        return fail(f"New password must be at least {MIN_PASSWORD} characters", 400)
    if not store().change_password(uid, current, new):
        return fail("Current password is incorrect", 401)
    return jsonify({"success": True, "message": "Password successfully updated!"}), 200


# --- admin (not in the spec) ------------------------------------------------------------------
# Admins are marked only from the operator's CLI (tools/clusterctl.py make-admin).


def require_admin():
    """(user, None) for a logged-in admin, else (None, error response)."""
    uid = current_user_id()
    if not uid:
        return None, fail("Not logged in", 401)
    user = store().get_user(uid)
    if not user or not user.get("is_admin"):
        return None, fail("Admin only", 403)
    return user, None


@bp.get("/api/admin/users")
def admin_users():
    _admin, err = require_admin()
    if err:
        return err
    return jsonify({"users": store().list_users()}), 200


@bp.post("/api/admin/delete-user")
def admin_delete_user():
    admin, err = require_admin()
    if err:
        return err
    target_id = str((request.get_json(silent=True) or {}).get("user_id", ""))
    target = store().get_user(target_id) if target_id else None
    if target is None:
        return fail("User not found", 404)
    if target.get("is_admin"):
        return fail("Admin accounts cannot be deleted here", 400)
    store().delete_user(target_id)
    print(f"ADMIN {admin['username']} deleted user {target['username']} ({target_id})", flush=True)
    return jsonify({"success": True, "deleted": target["username"]}), 200


# --- extras (not in the spec) ---------------------------------------------------------------

@bp.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"success": True, "redirect_url": "/login"}), 200


@bp.get("/api/local-gesture/<slot>")
def local_gesture(slot: str):
    """Serves uploaded photos in local (memory) mode; on AWS the URLs point at S3."""
    uid = current_user_id()
    entry = getattr(store(), "images", {}).get((uid, slot)) if uid else None
    if entry is None:
        return fail("Not found", 404)
    return send_file(io.BytesIO(entry[0]), mimetype="image/jpeg")


# The page may load scripts only from this API, images also from S3 (presigned URLs),
# and cannot be framed by another site.
PAGE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' https://*.amazonaws.com blob: data:; media-src 'self' blob: mediastream:; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


@bp.get("/")
def home():
    """Simple web UI (register, upload signs, logs) for testing without the frontend."""
    resp = current_app.send_static_file("index.html")
    resp.headers["Content-Security-Policy"] = PAGE_CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"  # "Take photo" only
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def absolute(url: str | None) -> str | None:
    """The frontend is on another origin, so a path on this API needs its host."""
    return request.host_url.rstrip("/") + url if url and url.startswith("/") else url


def too_large(_err):
    if request.path.startswith("/api/"):
        return fail(f"Image too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)", 413)
    return "Request too large", 413
