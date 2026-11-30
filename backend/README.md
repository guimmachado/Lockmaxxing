# backend

Python code for the Lambdas.

- `recognizer/` - MediaPipe gesture recognition (Task 2); gesture-PIN state machine (Task 3)
- `bridge/` - MQTT analysis service that speaks the `hardwareFirmware/` protocol
  (chunked images over a Mosquitto-style broker). See [bridge/README.md](bridge/README.md).
- `signs/` - custom hand signs: enroll a user's own sign from photos, match captures
  (see "Custom hand signs" below)
- `webapi/` - the web API (spec v2) for the frontend, a Flask app on Lambda called cross-origin. See [webapi/README.md](webapi/README.md).
- `cluster/` - distributed backend: gateway, workers, gesture-password logic. See [cluster/README.md](cluster/README.md).
- `tests/` - pytest suites

## Setup

From the `Lockmaxxing` folder, with the venv active:

```powershell
python -m pip install -r backend\requirements-dev.txt
python tools\download_model.py    # 8.4 MB, SHA-256 verified, skips if present
```

The model lands in `backend\recognizer\models\gesture_recognizer.task` (gitignored).
Set `GESTURE_MODEL_PATH` to use a different file.

## Usage

```python
from recognizer import recognize, GESTURES

gesture, score = recognize(jpeg_bytes)   # e.g. ("Victory", 0.91)
```

- Returns the top gesture of the most confident hand (up to 2 hands; a real gesture
  beats a `"None"` from the other hand).
- No hand: `("None", 0.0)`. A hand with no known gesture: `("None", <score>)`.
- `GESTURES`: `Closed_Fist`, `Open_Palm`, `Pointing_Up`, `Thumb_Down`, `Thumb_Up`,
  `Victory`, `ILoveYou`.
- Raises `ValueError` for empty or undecodable bytes, and `FileNotFoundError` if the
  model is missing.
- The recognizer is created once and reused (fast Lambda warm starts).

CLI, from `backend\`:

```powershell
python -m recognizer.cli tests\fixtures\public\Victory.jpg tests\fixtures\public\Thumb_Down.jpg
# Victory.jpg: Victory 0.91 (67 ms)
# Thumb_Down.jpg: Thumb_Down 0.70 (50 ms)
```

The model load time is printed to stderr.

## Tests

```powershell
cd backend
python -m pytest -q
```

- `tests\fixtures\public\` holds 4 of Google's MediaPipe sample photos (Thumb_Up,
  Thumb_Down, Victory, Pointing_Up), cropped to 640x480 q80 like the ESP32-CAM. They are
  committed; regenerate with `python tools\fetch_fixtures.py --force`.
- Closed_Fist, Open_Palm and ILoveYou have no public samples, so they are covered only by
  your photos in `tests\fixtures\user\`. Those tests skip while the folder is empty.
- A missing model or public fixture fails the tests (with the command to fix it).

## Capture your own samples

```powershell
python -m pip install -r tools\requirements.txt
python tools\capture_samples.py
```

The webcam preview steps through the 7 gestures plus a no-hand shot (SPACE saves,
N next, Q quits). Files are saved as `<Gesture>_<n>.jpg` / `NoHand_<n>.jpg` in
`backend\tests\fixtures\user\`. Fill a good part of the frame with your hand: in testing,
small (letterboxed) hands were not detected. Keep this in mind for the ESP32-CAM placement.

## Gesture-PIN state machine (Task 3)

`recognizer/pin.py` decides unlock/deny from a stream of recognized gestures.
Pure logic: the caller passes the current `PinState` and `now`, so the Lambda
(Task 4) can keep the state in DynamoDB and the tests need no clock or model.

```python
from recognizer import PinConfig, PinState, step, config_from_env

config = config_from_env()          # or PinConfig(sequence=("Victory", "Thumb_Up", "Open_Palm"))
state, decision = step(PinState(), config, "Victory", 0.91, now=time.time())
# decision: progress | unlock | deny | lockout | retry
```

- `retry`: no hand, unknown label, or score < `accept_score` (default 0.6).
  State unchanged - a blurry photo never counts as a failure.
- `deny`: a confident wrong gesture. Progress resets to the start; after
  `max_failures` (default 5) wrong gestures a `lockout` of `lockout_seconds`
  (default 60) begins, during which images are not evaluated.
- Progress goes stale after `step_timeout` (default 15 s) between steps.
- Configure via env vars on the Lambda: `PIN_SEQUENCE` (comma-separated),
  `PIN_ACCEPT_SCORE`, `PIN_STEP_TIMEOUT`, `PIN_MAX_FAILURES`,
  `PIN_LOCKOUT_SECONDS`. Unknown gesture names fail fast at startup.
- `PinState.to_dict()` / `from_dict()` round-trip through a DynamoDB item
  (Decimal-safe).

## Custom hand signs (`signs/`)

Users register their **own** sign (any hand shape) instead of picking one of
MediaPipe's 7 built-in gestures. No training step and no extra model: the
gesture recognizer already returns the 21 hand landmarks, and matching compares
their geometry.

- `features.py` turns a hand into 21 numbers: 15 finger-bend angles, 4 finger-spread
  angles, and the hand's up/down direction (weighted x2). Angles do not change with
  position, distance, rotation or left vs right hand, so a sign enrolled on a laptop
  webcam matches the ESP32's grayscale captures. Direction keeps thumb up and thumb
  down apart.
- `matcher.py`: a user's sign = descriptors of 3-10 enrollment photos. A capture
  unlocks for the nearest user only if the distance is <= `threshold` (1.7) and
  beats the next user by `margin` (0.15). Enrollment drops photos that disagree
  with the others and refuses signs too close to another user's.
- `pipeline.py` connects it to JPEGs (`match_image`, `enroll_images`). Hands are
  detected at confidence 0.3 (instead of 0.5) because grayscale captures need it.

On augmented sample photos, genuine attempts land at distance 0.3-0.9 and other
signs at 2.4+. The defaults come from 4 sample photos, so re-check them on real
captures: `python tools/calibrate_signs.py <folder-with-one-subfolder-per-sign>`.

Known limit: grayscale can still hide a hand (one of the 4 samples is not
detected in grayscale at all). Good, even lighting and a hand that fills the
frame help most.

## Lambda handler (Task 4)

`recognizer/handler.py` is the container-image Lambda entry point
(`recognizer.handler.handler`, built by `backend/Dockerfile`). Event shape
(produced by the Task 5 IoT rule, or by a direct `aws lambda invoke`):

```json
{"thing_name": "esp32-front-door", "image_b64": "<base64 JPEG>"}
```

Per invocation it recognizes the gesture, advances the gesture-PIN state in
DynamoDB (`pk=<thing>`, `sk=STATE`), archives the capture to
`s3://<bucket>/captures/<thing>/...jpg`, logs the attempt
(`sk=ATTEMPT#<ms>#<rand>` for the dashboard), and publishes
`{"decision", "gesture", "score"}` to `lock/<thing>/decision`. An undecodable
image logs decision `error` and leaves the PIN state alone; a failed MQTT
publish is reported in the result, not raised. Env: `LOCK_TABLE`,
`CAPTURES_BUCKET`, optional `PIN_*`.

## Decoder and Lambda notes

- Images are decoded with Pillow: it applies EXIF orientation, converts to RGB, is
  headless and needs no libGL. Images are never resized in `recognize()`.
- Our code never imports `cv2`. But mediapipe 1.1.1 depends on the GUI
  `opencv-contrib-python` and matplotlib, and `import mediapipe` imports both. For the
  Lambda image (Task 4), replace the GUI build with
  `opencv-contrib-python-headless==5.0.0.93`, or install libGL.
- Measured on the dev laptop: model load ~160-190 ms, `recognize()` ~50-190 ms per
  VGA image.
