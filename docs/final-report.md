# Lockmaxxing — Final Project Report

**A hand-sign smart lock with a distributed recognition backend on AWS**

Team: Guilherme (backend and cloud) · Caio and Gabriel (hardware and firmware) · Maxim (frontend)
Course: [Distributed Computing course name] · Date: December 2026

---

## 1. Summary

Lockmaxxing is a door lock that opens with a **hand-sign password**. A camera board at the door (ESP32-S3 with an OV5640 camera) takes a burst of 3 photos, 3 seconds apart, and sends them over MQTT with mutual TLS to AWS. There, a pool of stateless worker machines finds the hand in each photo with MediaPipe, describes its shape with 21 geometric features, and checks whether the 3 photos show one user's 3 registered signs in the right order. The decision (`aprovado` / `reprovado`) goes back to the board in about one second, and the board signals it with a green LED (granted), or a red LED and a buzzer (denied). Users register their own signs (any hand shape, no model training) on a web application, where they also see every access attempt.

The backend was built to show the core ideas of distributed computing:
- **pull-based load balancing** through a shared queue,
- **horizontal scaling** by adding identical stateless workers,
- **fault tolerance** through message redelivery,
- **exactly-once logging** on top of at-least-once delivery.

**Main results:**
- **Scaling:** throughput grew almost linearly with the number of workers (9.8 → 18.9 → 29.0 photos/s for 1 → 2 → 3 workers).
- **Fault tolerance:** no photo was lost when a worker was killed under load (1356 of 1356 answered).
- **Real hardware:** in 117 bursts from the board over 3 test days, the lock unlocked 7 times for the right user, and never for anyone else.
- **Speed:** a worker decides a burst in 0.28 s (median), and the board gets its answer about 1 s after sending.

## 2. Goals and constraints

| Goal / constraint | How it was addressed |
|---|---|
| Open a physical lock with a hand sign; all evaluation in the cloud | The board only captures, sends and signals; recognition and decisions run on AWS |
| Distribute the work across several computers; graded on load balancing and horizontal distribution | Gateway plus N workers sharing an SQS queue; measured scaling and failure tests |
| Simple design | One queue, stateless workers, a single DynamoDB table, a single CLI to operate it |
| Custom hand signs per user | Landmark-geometry matching: no training, one photo per sign |
| Frontend developed by a teammate against an agreed API | We implemented the frontend's API specification (7 endpoints) |
| AWS Academy Learner Lab, $50 budget | No IAM resources (everything runs under the provided LabRole); EC2 shut down after every session |

## 3. Architecture

![Architecture](architecture.png)

| Component | Technology | Role | State |
|---|---|---|---|
| Lock device | ESP32-S3 CAM N16R8, OV5640, buzzer, RGB LED; ESP-IDF/FreeRTOS | Captures the 3-photo burst, filters bad photos, sends them, signals the answer | — |
| Broker node (1 × EC2 t3.small) | Mosquitto 2.0.18 (Docker) + Python gateway | Terminates mTLS MQTT; joins the 2 KB chunks; stores photos in S3; turns each burst into one job; sends the answer back; reports device presence | Only short-lived reassembly buffers |
| SQS jobs queue | Amazon SQS | Shared work queue for burst jobs and sign-enrollment jobs; visibility timeout 15 s; dead-letter queue after 3 failed deliveries | Messages |
| Workers (N × EC2 t3.small) | Python 3.12, MediaPipe 1.1.1, NumPy | Take jobs, recognize the signs, decide, log the attempt, answer | **Stateless** |
| SQS results queue | Amazon SQS | Worker decisions back to the gateway | Messages |
| DynamoDB (single table, on-demand) | Amazon DynamoDB | Accounts, sign templates, attempt log, worker heartbeats, device status, settings | Persistent |
| S3 (private) | Amazon S3 | Captured photos (expire after 14 days) and sign photos; served through temporary signed URLs | Persistent |
| Web API + website | API Gateway (HTTP API) + Lambda (Python 3.12, Flask) | Accounts, sign upload, status, logs, admin; also serves the web page | Stateless |

Everything is defined as infrastructure as code with the AWS CDK (Python). An operations tool, `tools/clusterctl.py`, deploys and runs the system:

| Command | What it does |
|---|---|
| `bootstrap`, `deploy-web` | Bootstrap the account and deploy the serverless half |
| `up --workers N`, `scale N` | Start the broker and N workers; change the number of workers |
| `kill-worker` | Terminate a worker (failure demo) |
| `status`, `watch` | Show nodes, heartbeats and queue depth; show decisions live |
| `update-code` | Push new code to the running nodes through SSM, without changing the broker's IP |
| `make-admin` | Give an account admin rights |
| `down`, `destroy` | Stop all EC2 costs; also delete the data |

## 4. Communication

**One unlock attempt:**

```
Board  --/request + /image chunks (x3, MQTT QoS 1, mTLS)-->  Mosquitto --> Gateway
Gateway: reassemble 3 photos -> store in S3 -> send ONE job {burst_id, 3 S3 keys} to SQS
Any free worker: long-poll SQS -> download -> MediaPipe -> match -> decide -> log -> SQS results
Gateway <-- result --  ;  Gateway --/result {"burst_id": N, "resultado": "aprovado"|"reprovado"}--> Board
```

- **Device protocol** (defined by the firmware):
  - Topics `lockmaxxing/camera/request`, `/image` and `/result`.
  - Each photo is announced with JSON `{id, burst_id, position, size, chunks}`, then sent in 2 KB binary chunks with an 8-byte big-endian header `[id u32][index u16][total u16]`.
  - The device waits up to 10 s for one answer per burst, matched by `burst_id`.
- **Security on that link:** mutual TLS. The device and the broker each present a certificate signed by the project's own CA. The broker's certificate is created for its Elastic IP at deploy time, and only port 8883 is open.
- **Robustness:**
  - If a photo of a burst never arrives, the gateway answers `reprovado` after 15 s, so the device never hangs.
  - A duplicate photo (an MQTT QoS 1 redelivery) is ignored, so it cannot trigger a second answer.
- **Device presence:** the gateway reads Mosquitto's `$SYS` client count and stores it every 10 s. The website's status bar shows whether the lock is connected.
- **Web:**
  - HTTPS JSON API with a signed session cookie.
  - CORS allows only the frontend's origins.
  - The API also serves its own website (same origin).

## 5. Distributed-systems design

1. **Load balancing without a load balancer.** All workers long-poll the same SQS queue and each takes one job at a time, so whichever worker is free takes the next burst. There's no scheduler and no worker registry.
2. **Horizontal scaling.** Workers share only the queue and the database, so adding an EC2 adds capacity (`clusterctl.py scale N`). A new worker starts taking jobs as soon as it boots, and nothing else is reconfigured.
3. **Fault tolerance.**
   - A job is deleted from the queue only after it is fully handled.
   - If a worker dies, SQS makes its job visible again after 15 s and another worker completes it.
   - A job that keeps failing goes to a dead-letter queue after 3 attempts instead of looping forever.
4. **Exactly-once logging on at-least-once delivery.**
   - The attempt record is written with a "must not already exist" condition, so a redelivered job never logs twice.
   - It re-sends the stored decision, so the device still gets its answer.
5. **Stateful vs stateless split.** Only the gateway keeps state (chunk reassembly, because all chunks of a photo must meet in one place). All heavy computation is in stateless workers, which is what makes them freely scalable.
6. **Concurrency control.** In the single-photo mode, a user's password progress is shared by all workers and saved with an optimistic version check. When two workers race, the loser re-reads the progress and decides again.
7. **Observability.** Workers write heartbeats every 10 s. Every attempt records which worker decided it and how long it took. `clusterctl.py watch` streams the decisions live.

One trade-off was made on purpose: a burst is one job, so its 3 photos are processed by one worker, sequentially (about 0.3 s). The parallelism is *across* bursts and devices. That kept the design simple and avoided distributed aggregation.

## 6. Hand-sign recognition

- **No training.** MediaPipe's Gesture Recognizer is used only to detect the hand and its 21 3D landmarks. The detection confidence is lowered to 0.3, because the device's grayscale photos need it.
- **Descriptor (21 numbers):** 15 finger-joint bend angles, 4 finger-spread angles, and the hand's orientation (2 values, weighted ×2, so thumbs-up and thumbs-down differ). Angles don't change with the hand's position, distance, in-plane rotation or left vs right hand. That's what lets a sign registered from a laptop webcam (color) match the ESP32's grayscale photos.
- **Registration:** from one uploaded photo (a file, or the browser camera), the worker builds 4 samples: the original, two copies tilted ±10°, and a grayscale copy. The sign is refused when no hand is found, when the samples disagree, or when it's too close to **another user's** sign.
- **Matching:** the Euclidean distance between the photo's descriptor and each stored sample, keeping the closest. A photo shows a sign if the distance is **≤ 1.7** and that user beats every other user by at least **0.15**.
- **Password rule:** photo 1 must show the user's slot 1, photo 2 slot 2 and photo 3 slot 3. Every attempt is logged with its reason, for example "Photo 1 of 3: showed slot 2, expected slot 1".

## 7. Web application

**Frontend:** the teammate's design (Bootstrap 5.3, dark sidebar).
- **Pages:** Login/Register; Profile with 3 sign cards (upload a file or take a photo with the camera); Access Logs; Settings (change password); Users (admins only: list and delete accounts).
- **Live status bar:** server, workers online, broker, and whether the lock is connected, with the time of its last photos.

**API:** the 7 endpoints of the frontend's specification, plus `logout`, admin and status extras. Admin rights can only be granted from the operator's command line, never through the API.

## 8. Security

- **Device link:** mutual TLS with a project CA; workers accept no inbound connections.
- **Passwords:** hashed with scrypt.
- **Session cookie:** signed, HttpOnly, Secure, SameSite=None, Partitioned.
- **Browser protections:** CORS allowlist; POST requests from foreign sites refused (CSRF protection); a strict Content-Security-Policy; the camera allowed only for our own page.
- **Photos:** a private S3 bucket with 1-hour signed URLs; captured photos expire after 14 days.
- **Repository:** the git repository excludes credentials, private keys, deployment state, the model file and personal photos.

## 9. Testing and results

### 9.1 Automated tests

- **Tests:** 227 backend tests and 23 infrastructure tests, all passing. AWS is simulated offline (moto).
- **Gateway and worker logic:** load spread across workers, redelivery after a crash, duplicate delivery logged once, burst handling, timeouts and presence reports.
- **Web API:** CORS rules and cookie flags.
- **Full system with the real MediaPipe model:** register → enroll 3 signs → bursts through the gateway and a worker → logs.
- **Website:** clicked through in headless Chrome, both locally and against AWS (25 steps, including the camera), with no JavaScript or security-policy errors.

### 9.2 Horizontal scaling (load test, 2026-11-17)

24 simulated devices; each is a separate mTLS connection sending photos in a closed loop (single-photo mode), from a laptop in Brazil to us-east-1, 45 s per run.

| Workers | Throughput | Median latency | p95 latency | Timeouts | Jobs per worker |
|---:|---:|---:|---:|---:|---|
| 1 | 9.8 photos/s | 1949 ms | 5655 ms | 0 | 100% |
| 2 | 18.9 photos/s | 1006 ms | 2884 ms | 0 | 51% / 49% |
| 3 | 29.0 photos/s | 753 ms | 1355 ms | 0 | 33% / 34% / 33% |

Throughput scaled by ×1.93 with 2 workers and ×2.97 with 3, and the queue split the work evenly with no scheduler. With 8 devices, 1 worker reached 9.5/s (760 ms median) and 3 workers 17.0/s (430 ms median); there the limit was the internet round trip, not the workers.

### 9.3 Fault tolerance (worker killed under load)

3 workers, 24 devices, 60 s. One worker was terminated 15 s into the run, after it had done 163 jobs; the other two took over (44% each). **All 1356 photos were answered: 0 lost, 0 timeouts, slowest answer 4.0 s.**

### 9.4 End-to-end tests on AWS (simulated device)

| Test | Result |
|---|---|
| Register a user and upload 3 signs through the API | Each sign enrolled by a worker in 1.1–1.7 s |
| A second user uploads a sign already used by the first | Refused: "too similar to another user's sign" |
| Burst with the 3 signs in order | `aprovado` (2 of 2) |
| Wrong order / a photo without a hand / an empty scene | `reprovado`, with the right reason; the empty scene is logged for nobody |
| Time from the device sending its photos to receiving the answer | 0.63–1.11 s |

### 9.5 Real hardware (from the DynamoDB attempt log)

The attempt log holds **117 bursts sent by the real board** in 4 sessions on 3 days (2026-11-25, 11-30, 12-01), for 351 photos. That's in addition to 11 bursts from the simulator.

**Decisions:**

| Outcome | Bursts | Share |
|---|---:|---:|
| Empty scene (no hand in any photo) | 54 | 46% |
| A hand, but no registered sign | 29 | 25% |
| No signs registered yet (the first 5 bursts) | 5 | 4% |
| A user's signs seen, wrong order or a missing sign | 22 | 19% |
| **Unlocked** (all 3 photos matched, in order) | **7** | **6%** |

- **Security:** all 7 unlocks were for the account that owned the signs. **No burst ever opened the lock for another user's signs.**
- **One unlock used signs registered from a sample photo:** on 11-25 an account whose signs came from a MediaPipe *sample photo* (Victory) was unlocked by a real hand in front of the ESP32's grayscale camera. That confirms the geometric features carry over between cameras.
- **Most of the 22 denials that recognized a user's signs were order mistakes:** in 14 of them the photo showed another of the same user's own signs (most often "Photo 1 of 3: showed slot 2, expected slot 1", 7 times), which suggests the user often started the sequence one photo late. The other 8 were a photo without a detected hand (4) or with an unrecognized sign (4).
- **Per-session results:** in the 11-30 session, the user unlocked on the 3rd attempt, 45 s after the first one; on 12-01, on the 2nd attempt.

**Photo-level recognition (138 photos with a detected hand):**

| Distance to the closest registered sign | Photos | Classified as |
|---|---:|---|
| 0.0–1.0 | 42 | match |
| 1.0–1.5 | 28 | match |
| 1.5–1.7 | 5 | match |
| 1.7–2.0 | 3 | no match |
| 2.0–3.0 | 27 | no match |
| > 3.0 | 32 | no match |

- **Matched photos:** distances 0.18–1.67 (median 0.90).
- **Hands that matched no sign:** distances 1.83–4.57 (median 3.01).
- **The threshold works in practice:** the 1.7 threshold falls in a natural gap, with no photo between 1.67 and 1.83. On the 7 successful unlocks, the per-photo distances were 0.71–1.40.
- **Hand detection:** a hand was found in 39% of all photos. That's expected, since 46% of the bursts were empty scenes.

**Timing (real board):**

| Measure | Value |
|---|---|
| Worker decision time per burst | median **275 ms**, mean 281 ms, p95 364 ms, max 455 ms |
| Interval between bursts (firmware cycle, same session) | median **22.8 s** (19.5–58 s) |
| Answer received by the device after sending (measured with the simulator) | ≈ 1 s |
| Time to unlock, estimated | ≈ 7–10 s from the first photo to the green LED (3 photos 3 s apart + ≈ 1 s), plus up to ≈ 23 s waiting for the next burst to start |

**Distribution on the real runs:** 2 workers shared the board's bursts in every session (35/55, 10/7 and 6/4 bursts). With a single device sending one burst at a time, whichever worker is polling takes it, so the split isn't exactly even, but both took part every time.

## 10. Problems found and how they were solved

| Problem | Solution |
|---|---|
| Learner Lab forbids creating IAM roles and denies CodeBuild | CDK with a custom role-free bootstrap; everything under LabRole; images built on a temporary EC2 |
| MediaPipe crashed in Lambda (GL libraries, CPU info, matplotlib config) | First version: GL libraries, an `LD_PRELOAD` shim and `MPLCONFIGDIR`; final design moved recognition onto EC2 workers |
| The real firmware uses its own chunked MQTT protocol over mTLS, not AWS IoT Core | Mosquitto broker plus a gateway on EC2, with certificates signed by the firmware's CA |
| Grayscale photos often had no detected hand | Lowered detection confidence to 0.3; grayscale copies added at registration |
| The firmware switched to 3-photo bursts with one answer | Backend adapted: one job per burst, answer keyed by `burst_id`, timeout and duplicate protection |
| The frontend runs on the teammate's PC, the API on AWS | Cross-origin API: CORS allowlist, partitioned cookie, origin check; later a built-in website on the API |
| PowerShell broke the JSON for the board's `/admin/config` | Escaped-quote, file and cmd.exe versions of the command |
| A gateway update crashed on start (≈10 min) | Fixed; a test now runs the gateway's startup; `update-code` deploys without changing the broker's IP |
| Mosquitto reports its client count only when it changes | The gateway refreshes the presence report every 10 s while connected |
| The servo didn't move on approval, even though the firmware path was verified | Hardware changed to buzzer + RGB LED feedback |

## 11. Cost

- **EC2 nodes:** each is a t3.small, about $0.026/h with its public IP. Broker plus 2 workers ≈ $0.08/h; broker plus 3 workers ≈ $0.11/h.
- **Serverless part** (Lambda, API Gateway, DynamoDB on-demand, S3, SQS): costs cents when idle.
- **Budget:** EC2 was shut down after every session and the API was switched off between sessions, so the project stayed well within the $50 lab budget.

## 12. Limitations and future work

- **Presence-triggered bursts:** 46% of bursts were empty scenes, and each one sounds the buzzer. A motion or distance sensor, or a "no decision" answer in the protocol, would avoid that.
- **User guidance:** show a countdown or LED cue for each photo, so users don't start the sequence one photo late (the most common error).
- **Autoscaling:** scale workers automatically from the queue depth, instead of with `clusterctl.py scale`.
- **Process one burst's photos in parallel** across workers, to cut a burst's latency below about 0.3 s if needed.

## 13. Conclusion

The project delivers a complete, working system: an embedded camera lock, a secure device protocol, a horizontally scalable recognition backend and a web application. The distributed design met its goals:
- **Scaling:** linear throughput as workers are added.
- **Load balancing:** an even work split with no scheduler.
- **Fault tolerance:** no work lost when a node fails.

On real hardware, custom hand-sign passwords unlocked the lock only for their owner, with decisions in about 0.3 s and answers back at the door in about 1 s.

---

### Appendix A — Running the system

```bash
python tools/clusterctl.py bootstrap && python tools/clusterctl.py deploy-web   # once
python tools/clusterctl.py up --workers 2       # prints the broker address for the board
python tools/clusterctl.py watch                # live decisions
python tools/clusterctl.py down                 # end of session (stops EC2 cost)
```

Point the board at the broker with its `/admin/config` endpoint. Users register at the API's website. The MediaPipe model is downloaded with `python tools/download_model.py`.

### Appendix B — Data sources

- **Sections 9.2–9.3:** the load-test runs of 2026-11-17 (`tools/load_test.py`).
- **Section 9.4:** the end-to-end runs of 2026-11-25.
- **Section 9.5:** an export of all 128 attempt records in DynamoDB on 2026-12-02. Real-board bursts are told apart from simulator bursts by their `burst_id`: the board restarts at 1 on every boot, and simulator ids are 1000 or higher.
