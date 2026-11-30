# Public gesture fixtures

From Google's MediaPipe gesture recognizer samples
(`https://storage.googleapis.com/mediapipe-tasks/gesture_recognizer/`):

| Fixture | Source |
|---|---|
| `Thumb_Up.jpg` | `thumbs_up.jpg` |
| `Thumb_Down.jpg` | `thumbs_down.jpg` |
| `Victory.jpg` | `victory.jpg` |
| `Pointing_Up.jpg` | `pointing_up.jpg` |

Each was center-cropped and resized to 640x480 and saved as a quality-80 JPEG, to look
like an ESP32-CAM (OV2640 VGA) frame. No public samples exist for Closed_Fist,
Open_Palm or ILoveYou; those are covered by your own photos in `../user/`.

Regenerate (from the `Lockmaxxing` folder; source checksums are verified):

```powershell
python tools\fetch_fixtures.py --force
```
