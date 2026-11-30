# bridge — firmware-protocol analysis service

Speaks the MQTT protocol of the `hardwareFirmware/` ESP32-S3 node and turns each
captured image into an unlock decision. This is the backend that **matches the
real firmware**, as an alternative to the AWS IoT Core + Lambda recognizer: that
firmware talks to a classic MQTT broker over mTLS and streams images in chunks,
which IoT Core + a stateless Lambda can't consume directly.

## Protocol (from `hardwareFirmware/main/config.h` + `tools/mqtt_test_server.py`)

- `lockmaxxing/camera/request` — JSON `{"id","size","chunks","hmac"?}` announces an image.
- `lockmaxxing/camera/image` — binary chunks `[id u32 BE][idx u16 BE][total u16 BE][jpeg]`, 2 KB payloads, reassembled by `id`.
- `lockmaxxing/camera/result` — we publish JSON `{"id","resultado":"aprovado"|"reprovado"}`.
- Optional HMAC-SHA256 over `id ‖ size ‖ chunks ‖ jpeg` (same formula as the reference server).

The firmware captures one image per cycle and expects one `aprovado`/`reprovado`;
it has no multi-step PIN. So authorization here is **one secret hand-sign** (a
configurable set of gestures), not the Task-3 gesture-PIN sequence.

## Layout

- `protocol.py` — pure wire format: request/chunk parsing, `Reassembler`, HMAC, `decide`, result JSON. No MQTT, no model.
- `analyzer.py` — `Analyzer`: consumes request/image messages, runs recognition, publishes the result. Recognizer and publisher are injected (so it's testable without a broker, certs, or MediaPipe).
- `service.py` — paho MQTT wiring + CLI. TLS is optional (see below).
- `firmware_sim.py` — stand-in for the ESP32: chunks a JPEG and sends it like the device, prints the result. Lets you test the full loop with no hardware.

## Run

Install deps (reuses the recognizer runtime):

```powershell
python -m pip install -r backend\bridge\requirements.txt
python tools\download_model.py   # if not already present
```

Against a plaintext broker (any MQTT broker on :1883), from `backend\`:

```powershell
python -m bridge.service --broker localhost --port 1883 --authorized Victory --min-score 0.6
# in another shell, simulate the device:
python -m bridge.firmware_sim --broker localhost --port 1883 tests\fixtures\public\Victory.jpg
# -> result: id=... -> aprovado
```

## TLS/mTLS

The CA material is now available, so mTLS works. The broker config and a
server-cert generator live in [../../broker](../../broker); see its README for
the full loop. The service and simulator take `--ca-cert/--client-cert/
--client-key`:

```powershell
python -m bridge.service --broker localhost --port 8883 `
  --ca-cert ..\broker\certs\ca.crt `
  --client-cert ..\hardwareFirmware\client.crt --client-key ..\hardwareFirmware\client.key `
  --authorized Victory --min-score 0.6
```

If the firmware was built with an HMAC secret, pass the same 64-hex value as
`--hmac-secret`. Still needs a running MQTT broker (Mosquitto) — see the broker
README.

## Tests

```powershell
cd backend
python -m pytest tests\test_bridge.py -q
```

Pure protocol + analyzer coverage with a fake recognizer, an HMAC cross-check
against the reference server's exact formula, and one end-to-end test with the
real model on a fixture image. No broker or certs needed.
