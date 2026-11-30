# webapi: the Lockmaxxing web API

The 7 endpoints of **"Lockmaxxing Backend API Specification (v2)"**, with the
spec's request and response shapes, as a standalone Flask app on AWS (Lambda
behind API Gateway, HTTPS). The frontend runs on its own machine and calls
the API from the browser. The logged-in user is kept in a session cookie that
the API sets.

## Built-in web page

The API also serves its own page at `/`, in the frontend's design (Bootstrap 5.3,
sidebar, profile cards, upload modal). It is useful for testing without the frontend:

- **Login / Register**, **Profile** (3 sign cards; upload a file or **Take photo** with the
  camera), **Logs**, **Settings** (change password).
- A **status bar** on every page: server, workers online, broker, and whether the lock
  device is connected, with the time of its last photos (from `components` in `/api/status`).
- **Users** (admins only): list accounts and delete them, including their signs, photos and log.
  Admins are set only from the operator's CLI: `python tools/clusterctl.py make-admin NAME`
  (creates NAME with a random password if missing; `--revoke` removes the rights).

Files: `static/index.html`, `static/app.js`, `static/styles.css` (plus a local copy of
`bootstrap.min.css`). The page has a strict Content-Security-Policy and allows the camera
only for itself.

Extra endpoints (not in the spec): `GET /api/admin/users`, `POST /api/admin/delete-user`
`{"user_id"}` (403 unless admin), `POST /api/logout`. `GET /api/status` also returns
`is_admin` and `components`:
`{"server", "workers": <online>, "broker": <bool>, "device": {"connected", "clients", "last_photo_s"}}`.

## Connecting the frontend

The frontend's JS calls relative URLs (`fetch('/api/login')`), which go to its
own Flask server. Four changes point it at the API:

1. **Add the client helper.** Copy [client/api.js](client/api.js) to
   `app/static/js/api.js` and set `API_BASE` to the URL we send you (printed by
   `python tools/clusterctl.py deploy-web`, like
   `https://abc123.execute-api.us-east-1.amazonaws.com`).
2. **Load it first** in `login.html`, `profile.html`, `logs.html` and
   `settings.html`, before the page's own script:
   ```html
   <script src="{{ url_for('static', filename='js/api.js') }}"></script>
   ```
3. **Use `apiFetch` instead of `fetch`** for every `/api/...` call, with the same
   arguments. For example, in `login.js`, `fetch('/api/login', {...})` becomes
   `apiFetch('/api/login', {...})`. `apiFetch` adds the API address and
   `credentials: 'include'`, which makes the browser send the login cookie. It
   also sends the user to `/login` when the API answers 401 (not logged in).
4. **Run the frontend on `http://localhost:5000`** (`python run.py`). The API only
   accepts browser requests from `http://localhost:5000` and
   `http://127.0.0.1:5000`. Any other address or port needs to be added on our
   side (`deploy-web --cors-origins ...`), or the browser blocks every call
   with a CORS error.

The stub `/api/*` routes in `app/routes.py` are no longer called and can be deleted.

### Error handling to fix

The offline fallbacks now hide real errors from the user. Show the server's
message instead. `apiError(response)` from `api.js` returns it:

| File | Today | Change |
|---|---|---|
| `login.js` | Redirects to `/profile` on a wrong password (401) or a taken username (400) | `alert(await apiError(response))` and stay on the page |
| `modal.js` | Shows `[Mock Success]` for any failed upload | `alert(await apiError(response))` and keep the modal open |
| `settings.js` | Shows `[Mock Success]` when the request fails | Show `await apiError(response)` |
| `logs.js` | Shows mock logs on any error | Show "Could not load logs" (a 401 already goes to `/login`) |
| `profile.js` | No change needed | |

**Logout:** call `apiFetch('/api/logout', {method: 'POST'})`, then go to `/login`.
The sidebar has no logout link yet.

**Page protection:** the frontend's Flask server doesn't know who is logged in,
because the session lives on the API. A logged-out user can open `/profile`.
The page's first API call gets a 401, and `apiFetch` sends them to `/login`.

**Uploads take 1-3 s,** because a recognition worker builds the sign before
answering. Disable the button or show "Uploading..." while waiting.

## Behavior details the spec leaves open

| Endpoint | Notes |
|---|---|
| `POST /api/register` | Returns **201**. Username: 3-32 characters (letters, digits, `.`, `_`, `-`), unique ignoring case. Password: at least 6 characters. Errors are **400** with an `error` message. Registering also logs the user in. |
| `POST /api/login` | Returns **401** `"Invalid username or password"` on failure. |
| `GET /api/gestures` | A slot without a sign is `null`. The URLs are temporary S3 links valid for **1 hour**; reload the page for fresh ones. Use them directly in `<img src>`. |
| `POST /api/upload-gesture` | Accepts JPEG, PNG or WEBP up to **4 MB**. If the sign is rejected, the slot keeps its previous sign. |
| `GET /api/status` | `system_active` is true only when the recognition workers are running **and** the lock device sent a capture in the last 60 s. Otherwise `status_text` says why: `"Offline"` or `"Lock device offline"`. |
| `GET /api/logs` | Newest first, at most 50 entries, only the user's own attempts. Timestamps are in São Paulo time. |
| `POST /api/change-password` | Returns **401** `"Current password is incorrect"`, or **400** if the new password has fewer than 6 characters. |
| `POST /api/logout` | Not in the spec. Ends the session and returns `{"success": true, "redirect_url": "/login"}`. |

Upload errors to show the user (returned in `error`):

| HTTP | `error` |
|---|---|
| 400 | `No hand was detected in the photo. Use a clear, well-lit photo with the whole hand visible.` |
| 400 | `This sign is too similar to another user's sign. Choose a different hand sign.` |
| 400 | `Invalid image file. Upload a JPEG, PNG or WEBP photo.` / `gesture_id must be 1, 2 or 3` |
| 413 | `Image too large (max 4 MB)` |
| 503 | `The recognition service is offline. Try again in a few minutes.` |

## How the 3 slots work at the door

The gesture password is the user's 3 signs **in order**. The lock takes a
burst of 3 photos, 3 s apart. The user shows sign 1, then sign 2, then sign 3,
and gets one answer for the burst:

- All 3 photos match slots 1, 2, 3 in order: the lock opens. The log shows `Success`, "Unlocked: slots 1, 2, 3 matched in order".
- Otherwise: denied. The log shows `Failed` with the first problem, e.g. "Photo 2 of 3: showed slot 3, expected slot 2" or "Photo 3 of 3: no hand detected (expected slot 3)". `gesture_id` is the expected slot.
- A user with fewer than 3 slots registered can't open the lock ("2 of 3 signs registered: register all 3 to unlock").
- A burst with no known sign at all, such as an empty scene, doesn't appear in anyone's log.

## Browser support

The cookie is `SameSite=None; Secure; Partitioned`. Partitioned means it keeps
working in browsers that block third-party cookies, such as Chrome incognito
and Firefox. Use a recent Chrome, Edge or Firefox for the demo. Old Safari
versions (before 18.4) may not send the cookie.

## Running the API locally (no AWS)

```bash
pip install -r backend/webapi/requirements.txt
cd backend
python -m webapi                  # http://localhost:8000  (--port to change)
```

Set `API_BASE = 'http://localhost:8000'` in `api.js`, and open the frontend
as `http://localhost:5000`, not `127.0.0.1`: the local cookie only works when
both use the same host name. This mode uses an in-memory store, so all
accounts are lost on restart. Uploaded photos are saved without hand
recognition, and each account gets two demo log lines.

## Configuration and deploy (backend side)

| Variable | Meaning |
|---|---|
| `LOCKMAXX_WEB_MODE` | `memory` (default) or `aws` |
| `LOCKMAXX_SECRET_KEY` | Signs the session cookie. Required on AWS; `tools/clusterctl.py` generates it. |
| `LOCKMAXX_CORS_ORIGINS` | Frontend origins allowed to call the API, comma-separated (default `http://localhost:5000,http://127.0.0.1:5000`) |
| `LOCKMAXX_TIMEZONE` | Time zone for log timestamps (default `America/Sao_Paulo`) |
| `LOCKMAXX_TABLE`, `LOCKMAXX_BUCKET`, `LOCKMAXX_JOBS_QUEUE_URL`, ... | AWS resources (set by the deploy) |

`python tools/clusterctl.py deploy-web [--cors-origins http://localhost:5000,...]`
bundles `webapi` and the data layer into one Lambda and prints the API URL. The
origins list is remembered for later deploys.

Security: browsers can read API responses only from the allowed origins. A POST
coming from any other website is refused with 403, so a malicious page can't
use a logged-in user's cookie to change their account.
