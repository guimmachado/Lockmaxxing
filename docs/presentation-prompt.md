# Prompt: Lockmaxxing engineering presentation

Copy everything below the line into the slide-generating AI.

---

You are creating a slide deck for a university engineering presentation. Build the slides from the facts below. Do not invent numbers, features or results. Where a fact is missing, put a clearly marked placeholder like **[TO MEASURE: ...]** instead of making something up.

## Presentation settings

- **Audience:** professors and classmates of a Distributed Computing course (also relevant to an IoT/embedded course). They are technical. They will grade the design, mainly load balancing, horizontal distribution and fault tolerance, so those points must be clear and backed by the measured numbers.
- **Goal:** explain the engineering of the project: design decisions, architecture, communication between the parts, how hand signs are evaluated, and the measured performance.
- **Length:** 15–18 slides, about 15–20 minutes. Put details in speaker notes rather than on the slides.
- **Language:** English. *(Change to Portuguese if the class requires it.)*
- **Style:** clean, technical, dark-on-light. One idea per slide. Diagrams over bullet walls; at most ~5 short bullets per slide. Use tables for metrics. Speaker notes on every slide (2–5 sentences) with the explanation and the numbers.
- **Team slide:** use placeholders: [Name] backend & cloud, [Name] firmware & hardware, [Name] frontend.

## 1. The project in one paragraph

Lockmaxxing is a smart door lock that opens with a **hand-sign password**. An ESP32-S3 camera board takes a burst of 3 photos, 3 s apart, and sends them to AWS. There, a pool of worker machines recognizes the hand in each photo with MediaPipe and checks whether the 3 photos show the user's 3 registered signs in the right order. The answer goes back to the board in about 1 s: the servo opens the lock, or the buzzer and a red LED signal a refusal. Users register their own custom signs (any hand shape, no training needed) on a web page and see every access attempt in a log. All evaluation runs in the cloud; the board only captures, sends and acts.

## 2. Hardware and firmware (device side)

- **Board:** ESP32-S3 CAM N16R8 (16 MB flash, 8 MB PSRAM) with an **OV5640** camera.
- **Actuators:** SG90 servo on GPIO 21 (LEDC PWM, 50 Hz, 13-bit; 0° = 0.5 ms pulse, 180° = 2.4 ms). Active buzzer on GPIO 3. WS2812 RGB status LED on GPIO 48 (RMT).
- **Images:** VGA 640×480, grayscale on the sensor, JPEG quality 12, typically **15–30 KB** per photo.
- **On-device quality filter:** brightness and sharpness (variance of the Laplacian) are checked before sending. A rejected photo is retaken, up to 5 attempts per photo.
- **Firmware structure:** ESP-IDF on FreeRTOS, with separate tasks for communication, camera, actuators and MQTT, coordinated by queues. An explicit state machine:
  `IDLE → BURST_CAPTURING ⇄ BURST_INTERVAL → SENDING → WAITING → APPLYING → IDLE` (plus `BURST_FAILED` and `ERROR`).
- **Cycle:** a burst starts every 30 s (`CAPTURE_INTERVAL`). The device then waits up to **10 s** for the answer.
- **Feedback:** each photo gives a short beep plus 2 orange LED flashes. Approved: green LED and the servo turns to 180° for ~2.3 s, then back. Refused: red LED and a 3 s buzzer.
- **Other features:** OTA firmware updates, a Wi-Fi provisioning portal, a local HTTPS `/status` endpoint, remote config via `/admin/config` (token-protected), a factory reset button, boot self-tests (LED, buzzer, servo sweep, test photo) and firmware rollback.

## 3. Architecture (cloud side)

Make one main diagram slide. Mermaid version:

```mermaid
flowchart LR
  ESP[ESP32-S3 camera board] -- "MQTT over mTLS :8883<br/>3 photos in 2 KB chunks" --> BRK[Broker EC2<br/>Mosquitto + gateway]
  BRK -- "photos" --> S3[(S3)]
  BRK -- "1 job per burst" --> Q[[SQS jobs queue]]
  Q --> W1[Worker EC2 #1<br/>MediaPipe]
  Q --> W2[Worker EC2 #2<br/>MediaPipe]
  Q --> WN[Worker EC2 #N]
  W1 & W2 & WN <--> DDB[(DynamoDB)]
  W1 & W2 & WN -- "decision" --> R[[SQS results queue]]
  R --> BRK -- "aprovado / reprovado" --> ESP
  U[Browser] -- HTTPS --> API[API Gateway + Lambda<br/>Flask web API + web page]
  API <--> DDB
  API -- "gesture photo -> enroll job" --> Q
  Q -.-> DLQ[[Dead-letter queue]]
```

Components:

| Component | Count | Role | Holds state? |
|---|---|---|---|
| Broker + gateway (EC2 t3.small) | 1 | Mosquitto 2.0.18 in Docker (mTLS only). The gateway reassembles the chunked photos, stores them in S3, groups the 3 photos of a burst into one job, and sends answers back to the device | Only short-lived reassembly buffers (seconds) |
| Workers (EC2 t3.small) | 1..N (tested with 1, 2, 3) | Take jobs from the shared queue: MediaPipe hand landmarks, sign matching, password decision, attempt log, answer. Also turn uploaded gesture photos into signs | **Stateless** |
| SQS jobs queue | 1 | Competing-consumer queue. Visibility timeout 15 s; after 3 failed deliveries a job goes to a dead-letter queue | Messages |
| SQS results queue | 1 | Workers → gateway | Messages |
| DynamoDB (single table, on-demand) | 1 | Accounts, gesture templates, attempt log, worker heartbeats (TTL), device status, settings | Yes |
| S3 (private) | 1 | Captured photos (expire after 14 days) and gesture photos | Yes |
| Web API: API Gateway HTTP API + Lambda (Python 3.12, Flask) | serverless | Accounts, sign upload, status, logs, admin; also serves the web page | No |

Platform: AWS Academy Learner Lab (us-east-1, $50 budget). No IAM resources can be created, so everything runs under the provided LabRole, with infrastructure as code in AWS CDK (Python). An operations CLI (`clusterctl.py`) handles `up` / `scale N` / `kill-worker` / `watch` (live decisions) / `update-code` / `down`.

## 4. Communication (protocol details)

Make a sequence-diagram slide:

```mermaid
sequenceDiagram
  participant D as ESP32
  participant G as Broker + gateway
  participant Q as SQS jobs
  participant W as Worker (any)
  participant R as SQS results
  D->>G: /request {id, burst_id, position, size, chunks} (x3)
  D->>G: /image chunks [id u32][idx u16][total u16][JPEG bytes] (x3 photos)
  G->>G: reassemble, store in S3, wait for all 3 photos
  G->>Q: burst job {burst_id, s3_keys[3]}
  W->>Q: long-poll, take job
  W->>W: MediaPipe + matching + decision, write attempt log
  W->>R: {burst_id, outcome}
  R->>G: result
  G->>D: /result {"burst_id": N, "resultado": "aprovado" | "reprovado"}
```

- **Device ↔ broker:** MQTT 3.1.1, QoS 1, topics `lockmaxxing/camera/request`, `/image`, `/result`. Photos are split into **2 KB chunks** with an 8-byte big-endian header. **Mutual TLS:** the device and the broker each present a certificate signed by the project's own CA. The broker's certificate is minted for its Elastic IP at deploy time.
- **One answer per burst**, keyed by `burst_id`. If a photo is missing after 15 s, the gateway answers `reprovado`, so the device never hangs.
- **Device presence:** the gateway reads Mosquitto's `$SYS` client count and saves it every 10 s, so the web page shows live whether the lock is connected.
- **Browser ↔ API:** HTTPS JSON API (7 endpoints from the frontend's API spec plus admin, logout and status extras), with a signed session cookie.

## 5. Distributed-systems design (the graded part: give it 3–4 slides)

- **Load balancing without a load balancer:** all workers long-poll the same SQS queue and each takes one job at a time, so whichever worker is free takes the next burst. There's no central scheduler and no worker registry to keep up to date. This is pull-based (competing consumers) load balancing.
- **Horizontal scaling:** workers share only the queue and the database, so adding an EC2 adds throughput (`clusterctl.py scale 3`). New workers start taking jobs as soon as they boot; nothing else is reconfigured.
- **Fault tolerance:** a job is deleted from the queue only after it is fully handled. If a worker dies mid-job, SQS makes the job visible again after 15 s and another worker finishes it, still inside the device's timeout. A job that fails 3 times goes to the dead-letter queue instead of looping forever.
- **Exactly-once logging with at-least-once delivery:** SQS can deliver a job twice. The attempt record is written with a "must not already exist" condition, so a duplicate never logs twice; it re-sends the stored answer, so the device still gets one.
- **Concurrency safety:** in the single-photo mode, password progress is shared across workers and saved with an optimistic version check. If two workers race, the loser re-reads and decides again, so a step is never counted twice.
- **Stateful vs stateless split:** only the gateway holds state (chunk reassembly, because MQTT chunks of one photo must meet in one place). All compute-heavy work (MediaPipe) is in stateless workers, which is what makes them freely scalable.
- **Observability:** worker heartbeats every 10 s (jobs done), queue depth, a per-attempt log with worker id and latency, and a live decision view (`clusterctl.py watch`).
- **Design trade-off to mention:** a burst is one job, so a single burst is processed by one worker (~0.3 s). The parallelism is across bursts and devices, which keeps the design simple and avoids distributed aggregation.

## 6. How a hand sign is evaluated (2–3 slides)

- **No training, no per-user model.** MediaPipe's Gesture Recognizer (mediapipe 1.1.1) is used only to find the hand and its **21 3D landmarks**. Hand detection confidence is lowered to 0.3, because grayscale captures need it.
- **Descriptor: 21 numbers that describe the hand shape:**
  - 15 finger-joint bend angles (3 per finger),
  - 4 finger-spread angles (between neighbouring fingers),
  - the hand's orientation (2 values, weighted ×2), so thumbs-up and thumbs-down differ.
  Because these are angles, they don't change with the hand's position in the photo, its distance from the camera, rotation in the image plane, or left vs right hand. That's why a sign registered from a color laptop webcam photo still matches the ESP32's grayscale photos.
- **Registering a sign:** from one uploaded photo (file or browser camera), the worker builds 4 samples: the original, ±10° tilted copies and a grayscale copy. The sign is refused if no hand is found, if the samples disagree, or if it's too close to **another user's** sign. That keeps every sign unambiguous, while one user may reuse a sign in several slots.
- **Matching:** the Euclidean distance between the capture's descriptor and each stored sample, keeping the closest sample per sign. A photo "shows" a sign if the distance is **≤ 1.7** (threshold) and that user is closer than any other user by at least **0.15** (margin), so ambiguous photos are rejected.
- **Password rule (burst mode):** photo 1 must match slot 1, photo 2 slot 2 and photo 3 slot 3 → `aprovado`. Anything else → `reprovado`. The attempt is logged for the user most photos point to, with the reason, e.g. "Photo 2 of 3: showed slot 3, expected slot 2" or "Photo 3 of 3: no hand detected". Bursts with no known sign (an empty scene) are logged for nobody.

## 7. Metrics (use tables; keep the honesty notes)

### 7.1 Horizontal scaling (load test, 2026-11-17)

Setup: t3.small nodes in us-east-1. The load generator ran on a laptop in Brazil: 24 simulated devices, each a separate mTLS connection running the firmware protocol in a closed loop (single-photo mode), 45 s per run.

| Workers | Throughput | Median latency | p95 latency | Timeouts | Jobs per worker |
|---:|---:|---:|---:|---:|---|
| 1 | 9.8 captures/s | 1949 ms | 5655 ms | 0 | 100% |
| 2 | 18.9 captures/s | 1006 ms | 2884 ms | 0 | 51% / 49% |
| 3 | 29.0 captures/s | 753 ms | 1355 ms | 0 | 33% / 34% / 33% |

Takeaways: throughput scales almost linearly (×1.93 with 2 workers, ×2.97 with 3), and the queue spreads the work almost evenly with no scheduler. With 8 devices: 1 worker gave 9.5/s at a 760 ms median, 3 workers 17.0/s at a 430 ms median. There the floor is the internet round trip from Brazil, not the workers. Suggest a line chart of throughput and a bar chart of the job split.

### 7.2 Fault tolerance (worker killed during load)

3 workers, 24 devices, 60 s. One worker was terminated 15 s into the run, after it had done 163 jobs; the other two took over (44% each). **All 1356 captures got an answer: 0 lost, 0 timeouts, slowest answer 4.0 s** (the device's limit is 10 s in burst mode).

### 7.3 Latency end to end (cloud deployment, 2026-11-25)

| Step | Measured |
|---|---|
| Worker decision time for one burst (3 photos: download, MediaPipe, matching, log) | 0.22–0.34 s |
| Device sends its 3 photos → answer received (simulated device over the internet, Brazil → us-east-1) | 0.63–1.11 s (5 bursts) |
| Registering a sign on the web page (upload → worker enrolls → photo shown) | 1.1–1.7 s |
| Device answer timeout (firmware) | 10 s |

**Time to unlock (estimate from the timings):** the 3 photos take ~6–9 s (3 s between photos, plus quality-filter retries), the answer ~1 s, the servo ~0.8 s to open. So **~8–11 s from the first photo to an open lock**. Because a burst starts every 30 s, a person may wait up to ~30 s for the next burst to begin. **[TO MEASURE: time to unlock with a stopwatch on the real device]**

### 7.4 Recognition accuracy

- **Offline calibration** (public MediaPipe sample photos with augmentations): genuine attempts landed at distance **0.3–0.9**, other signs at **2.4 or more**, so the 1.7 threshold sits in a wide gap.
- **End-to-end test on AWS** with real photos: the correct order was approved (2 of 2), the wrong order denied, a burst missing a hand denied, an empty scene denied and logged for nobody. A second user registering an already-used sign was refused.
- **First real-hardware test (2026-11-25):** the ESP32 board connected to the cloud broker and a real burst unlocked (`APROVADO`), next to correctly refused out-of-order bursts.
- **Honesty note for the slide:** systematic accuracy on the real camera (false-accept and false-reject rates) hasn't been measured yet. Show **[TO MEASURE: FAR / FRR over N attempts per sign with the ESP32 camera]**, and mention the project ships a calibration tool (`tools/calibrate_signs.py`) for exactly this.

### 7.5 Quality and cost

- **Automated tests:** 227 backend tests and 23 infrastructure tests. AWS is simulated offline (moto), including a full-system test with the real MediaPipe model: register → enroll 3 signs → bursts through the gateway and workers → logs.
- **Cost:** each node is a t3.small, about $0.026/h with its public IP. Broker + 3 workers ≈ **$0.11/h**. The serverless half (Lambda, API Gateway, DynamoDB on-demand, S3, SQS) costs cents when idle. The whole project fits in a $50 lab budget; nodes are shut down after each session.

## 8. Security (1 slide)

- **Device:** mutual TLS with a project CA; the broker accepts only certificate-authenticated clients on port 8883. Workers accept no inbound connections at all.
- **Web:** passwords hashed with scrypt; signed HttpOnly session cookie (Secure, SameSite=None, Partitioned); CORS allowlist; POSTs from foreign origins refused (CSRF protection); strict Content-Security-Policy; camera allowed only for the page itself.
- **Data:** private S3 with temporary signed URLs (1 h); captures expire after 14 days. Admin rights can only be granted from the operator's command line, never through the API.

## 9. Web application (1 slide, screenshots if available)

The web app follows the frontend design (Bootstrap 5.3, dark sidebar):
- **Login / Register.**
- **Profile:** 3 gesture-slot cards, each uploaded from a file or captured with the browser camera.
- **Access logs:** time, Success/Failed, slot, reason.
- **Settings:** change password.
- **Users:** admin-only; list and delete accounts.
- **Live status bar:** server, workers online, broker, and whether the lock device is connected, with the time of its last photos.

The frontend team wrote the API specification (7 endpoints); the backend implements it.

## 10. Project evolution and lessons learned (1–2 slides)

- **v1:** AWS IoT Core + one Lambda container recognizing MediaPipe's 7 built-in gestures as a gesture PIN.
- **v2:** the real firmware speaks a chunked MQTT protocol over mTLS, so a Mosquitto broker and gateway moved to EC2.
- **v3 (this course):** split into a gateway plus a pool of stateless queue workers; custom signs instead of built-in gestures; accounts and web app.
- **v4:** the firmware switched to 3-photo bursts with one answer, so the backend now treats a burst as one password attempt.

Lessons:
- Learner Lab restrictions: no IAM roles, CodeBuild denied, credentials that expire every 4 h.
- MediaPipe inside Lambda needed GL libraries and a CPU-info shim, which pushed the heavy compute onto EC2 workers.
- Grayscale cameras need a lower hand-detection confidence.
- A pull-based queue gives load balancing and fault tolerance almost for free.
- Idempotent writes are essential with at-least-once delivery.

## 11. Suggested slide order

1. Title (Lockmaxxing: a hand-sign smart lock on a distributed cloud backend), team placeholders
2. Problem and idea (one photo or illustration of the lock)
3. Demo flow in 4 steps: register signs → stand at the lock → 3 photos → open
4. Architecture diagram (section 3)
5. Hardware and firmware (section 2: board, state machine diagram)
6. Communication protocol (section 4: sequence diagram, chunk format, mTLS)
7. Distributed design: load balancing and scaling (section 5)
8. Distributed design: fault tolerance and exactly-once logging (section 5)
9. How signs are evaluated: landmarks → 21-number descriptor (section 6, hand-skeleton illustration)
10. Matching and the password rule (section 6, threshold/margin visual)
11. Metrics: scaling table and chart (7.1)
12. Metrics: worker-failure test (7.2)
13. Metrics: latency and time to unlock (7.3)
14. Metrics: accuracy, with the honest "to measure" items (7.4)
15. Security (section 8)
16. Web app screenshots (section 9)
17. Evolution and lessons learned (section 10)
18. Conclusion and next steps: measure FAR/FRR on the real camera; a presence-triggered burst instead of the 30 s timer; a "no decision" answer so empty scenes don't buzz; autoscaling workers on queue depth

Deliver the deck with speaker notes. Put any **[TO MEASURE]** placeholders in a visible accent color so the team can fill them in.
