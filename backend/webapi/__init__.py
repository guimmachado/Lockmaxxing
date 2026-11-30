"""Lockmaxxing web API (spec v2): a standalone Flask app, deployed on AWS Lambda.

The frontend runs elsewhere (the friend's machine) and calls this API from the
browser, cross-origin, with ``credentials: 'include'``. Environment:

  LOCKMAXX_WEB_MODE     "memory" (default: local development, no AWS) or "aws"
  LOCKMAXX_SECRET_KEY   signs the session cookie (required in aws mode)
  LOCKMAXX_CORS_ORIGINS comma-separated origins allowed to call the API from a browser
                        (default http://localhost:5000,http://127.0.0.1:5000)
  LOCKMAXX_TIMEZONE     time zone of log timestamps (default America/Sao_Paulo)
  + the cluster variables (LOCKMAXX_TABLE, ...) in aws mode, see cluster.config
"""

from __future__ import annotations

import os
import secrets
from datetime import timedelta

from flask import Flask, current_app, jsonify, request

from .cors import DEFAULT_ORIGINS, Cors
from .images import MAX_UPLOAD_BYTES
from .routes import bp, too_large
from .store import default_store


def create_app(store=None) -> Flask:
    app = Flask(__name__)
    init_app(app, store)
    return app


def init_app(app: Flask, store=None) -> None:
    store = store if store is not None else default_store()
    secret = os.environ.get("LOCKMAXX_SECRET_KEY")
    if not secret:
        if store.mode == "aws":
            raise RuntimeError("LOCKMAXX_SECRET_KEY must be set in aws mode")
        secret = secrets.token_hex(16)  # local dev: sessions reset when the server restarts
    app.secret_key = secret
    cross_site = store.mode == "aws"  # the frontend's origin is a different site than the API
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        # Cross-site fetches only carry the cookie with SameSite=None (which needs Secure/HTTPS).
        # Partitioned (CHIPS) keeps it working in browsers that block third-party cookies.
        SESSION_COOKIE_SAMESITE="None" if cross_site else "Lax",
        SESSION_COOKIE_SECURE=cross_site,
        SESSION_COOKIE_PARTITIONED=cross_site,
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES + 64 * 1024,  # photo + multipart overhead
    )
    origins = os.environ.get("LOCKMAXX_CORS_ORIGINS") or ",".join(DEFAULT_ORIGINS)
    Cors([o for o in origins.split(",") if o.strip()]).install(app)
    app.extensions["lockmaxx_store"] = store
    app.url_map.strict_slashes = False  # "/api/register/" works too
    app.register_blueprint(bp)
    app.register_error_handler(413, too_large)
    app.register_error_handler(404, not_found)
    app.register_error_handler(405, not_found)
    app.after_request(log_request)


def log_request(resp):
    """One line per request in CloudWatch (method, path, status): enough to debug clients."""
    print(f"{request.method} {request.path} -> {resp.status_code}", flush=True)
    return resp


def not_found(err):
    endpoints = sorted(f"{sorted(r.methods - {'HEAD', 'OPTIONS'})[0]} {r.rule}"
                       for r in current_app.url_map.iter_rules() if r.endpoint.startswith("webapi."))
    return jsonify({"success": False, "error": f"No endpoint {request.method} {request.path}",
                    "endpoints": endpoints}), err.code
