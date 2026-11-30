"""CORS for a browser frontend served from another origin, using the session cookie.

- Only the configured origins may read responses (no wildcard: cookies are involved).
- Preflights (``OPTIONS``, sent before JSON POSTs) are answered here.
- A POST whose ``Origin`` is not allowed is refused (403). The cookie is
  ``SameSite=None``, so without this any website could make a logged-in browser
  submit a form (e.g. upload a gesture photo). Requests with no ``Origin`` header
  (curl, scripts) carry no browser cookies and are let through.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from flask import Flask, jsonify, make_response, request

DEFAULT_ORIGINS = ("http://localhost:5000", "http://127.0.0.1:5000")
ALLOWED_METHODS = "GET, POST, OPTIONS"
ALLOWED_HEADERS = "Content-Type"


def same_origin(origin: str) -> bool:
    """The API's own page (``/``) posting back to it: browsers send Origin on same-origin POSTs too."""
    return urlsplit(origin).netloc.lower() == request.host.lower()


class Cors:
    def __init__(self, origins) -> None:
        self.origins = {o.strip().rstrip("/") for o in origins if o.strip()}

    def install(self, app: Flask) -> None:
        app.before_request(self.before)
        app.after_request(self.after)
        app.extensions["lockmaxx_cors_origins"] = sorted(self.origins)

    def allowed(self, origin: str | None) -> bool:
        return origin is not None and origin.rstrip("/") in self.origins

    def before(self):
        origin = request.headers.get("Origin")
        if request.method == "OPTIONS":
            resp = make_response("", 204)
            if self.allowed(origin):
                resp.headers["Access-Control-Allow-Methods"] = ALLOWED_METHODS
                resp.headers["Access-Control-Allow-Headers"] = ALLOWED_HEADERS
                resp.headers["Access-Control-Max-Age"] = "600"
            return resp  # after() adds the origin headers
        if request.method == "POST" and origin is not None and not self.allowed(origin) and not same_origin(origin):
            return jsonify({"success": False, "error": f"Origin {origin} is not allowed"}), 403
        return None

    def after(self, resp):
        origin = request.headers.get("Origin")
        if self.allowed(origin):
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Credentials"] = "true"
        resp.vary.add("Origin")
        return resp
