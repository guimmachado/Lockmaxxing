# cluster — the distributed backend

```
ESP32 ──mTLS MQTT──► broker EC2: Mosquitto + gateway ──► SQS jobs queue ──┬─► worker EC2 #1 ─┐
  ▲                     (reassemble chunks, photo→S3)                      ├─► worker EC2 #2 ─┤ MediaPipe +
  └──── aprovado/reprovado ◄── gateway ◄── SQS results queue ◄─────────────┴─► worker EC2 #N ─┘ sign matching
Browser ──HTTPS──► API Gateway + Lambda (webapi) ──────────────────► DynamoDB (accounts, slots, progress, logs) + S3
                                └── gesture photos ──► SQS jobs queue ──► (same workers)
```

## Roles

| Node | Count | What it does | State |
|---|---|---|---|
| Broker + gateway | 1 | Mosquitto (mTLS :8883); `cluster.gateway` reassembles the firmware's 2 KB chunks, stores the photos in S3, queues one `burst` job per burst of 3 photos (or an `unlock` job per photo in single-shot mode), forwards decisions back to the device | Reassembly and burst buffers (seconds) |
| Worker | 1..N | `cluster.worker` takes jobs from the shared queue: runs MediaPipe, matches the capture against every user's gesture slots, advances the gesture password (`cluster.sequence`), logs the attempt, sends the decision; also turns uploaded gesture photos into signs (`enroll` jobs) | None (stateless) |
| Web API | serverless | `webapi` on Lambda, called by the frontend from the browser: accounts, gesture uploads, status, logs ([../webapi/README.md](../webapi/README.md)) | None |

**Gesture password across workers (single-shot mode):** consecutive captures of the same person can
land on different workers. Each user's progress lives in DynamoDB and is
written with a version check. If two workers race on the same user, the loser
re-reads the progress and decides again, so a step is never counted twice.

## Device modes

**Burst mode (firmware default since 2026-11-18).** Every cycle
(`CONFIG_LOCKMAXXING_CAPTURE_INTERVAL_MS`, default 30 s) the device takes 3
photos 3 s apart, sends them with the same `burst_id` and `position` 0-2, and
waits 10 s for one `{"burst_id", "resultado"}`. A burst is one password attempt
(`cluster.burst`):

- The gateway collects the photos and queues one `burst` job; any worker takes it.
- Photo 1 must show the user's slot 1, photo 2 slot 2, photo 3 slot 3: `aprovado`.
  Anything else is `reprovado`. A user needs all 3 slots registered.
- The attempt is logged for the user most photos point to ("Photo 2 of 3: showed
  slot 3, expected slot 2"). Bursts with no known sign are logged for nobody.
- If a photo is missing after 15 s, the gateway answers `reprovado`.
- The photo count comes from `--burst-size` / `LOCKMAXX_BURST_SIZE` (default 3);
  it must equal the firmware's `CONFIG_LOCKMAXXING_BURST_COUNT`.

An empty scene also gets `reprovado`, so the buzzer sounds after each idle
burst. Avoiding that needs a firmware change (a third result word, or starting
a burst only when someone is there).

**Single-shot mode** (`#define SINGLE_SHOT` in the firmware's `config.h`; also
what `tools/load_test.py` simulates): one photo per cycle, one answer per
photo, and the user's progress through the password is kept between captures
(`cluster.sequence`, 15 s step timeout). Intermediate steps get the
`--neutral-result` word (default `reprovado`).

## How the distribution works

- **Load balancing:** all workers long-poll the same SQS queue and each takes one
  job at a time, so whichever worker is free takes the next capture. There is no
  central scheduler and no worker list to maintain.
- **Horizontal scaling:** workers share nothing but the queue and DynamoDB, so
  adding an EC2 adds throughput: `python tools/clusterctl.py scale 3`. New workers
  start taking jobs as soon as they are up; nothing else is reconfigured.
- **Fault tolerance:** a job is deleted from the queue only after it is handled.
  If a worker dies mid-job, SQS makes the job visible again after 15 s (the
  visibility timeout) and another worker finishes it. That is still inside the
  firmware's 30 s result timeout. After 3 failed deliveries a job goes to the
  dead-letter queue instead of looping forever.
- **Exactly-once log, at-least-once answer:** a job can be delivered twice. The
  attempt record is written with "only if it does not exist", so a second
  delivery never logs twice; it re-sends the stored decision, so the device
  still gets an answer.
- **Observability:** each worker writes a heartbeat (jobs done) every 10 s;
  `GET /status` and `clusterctl.py status` show live workers and queue depth.
  Each log entry records which worker handled it and the latency.

## Measured results (2026-11-17, `t3.small` nodes, us-east-1)

Load generator: `tools/load_test.py` on a laptop in Brazil. Each simulated device
is a separate mTLS connection running the firmware protocol in a closed loop
(send a capture, wait for the answer, send the next one). Images alternate
between an enrolled sign and two strangers' signs.

**Horizontal scaling** (24 simulated devices, 45 s each):

| Workers | Throughput | Median latency | p95 latency | Timeouts | Jobs per worker |
|---:|---:|---:|---:|---:|---|
| 1 | 9.8 /s | 1949 ms | 5655 ms | 0 | 100% |
| 2 | 18.9 /s | 1006 ms | 2884 ms | 0 | 51% / 49% |
| 3 | 29.0 /s | 753 ms | 1355 ms | 0 | 33% / 34% / 33% |

Throughput grows about linearly (x1.93 with 2 workers, x2.97 with 3), and the
queue spreads the jobs almost evenly with no scheduler. At 8 devices, 1 worker
sustained 9.5/s (median 760 ms) and 3 workers 17.0/s (median 430 ms); there the
floor is the internet round-trip from Brazil, not the workers.

**Worker failure** (3 workers, 24 devices, 60 s): one worker was terminated
15 s into the run. It had done 163 jobs; the other two took over (44% each).
All 1356 captures got an answer: 0 timeouts, slowest answer 4.0 s
(the firmware waits up to 30 s).

Live end-to-end check: a custom sign enrolled through the deployed API
(4 photos, done by a worker in 1.4 s) unlocked the simulated device
(distance 0.21), while an unregistered sign was denied (distance 2.74).

## Operate

```bash
python tools/clusterctl.py bootstrap        # once per lab account
python tools/clusterctl.py deploy-web       # serverless half (prints the API URL for the frontend)
python tools/clusterctl.py up --workers 2   # EC2 nodes; prints the device broker URI
python tools/clusterctl.py scale 3
python tools/clusterctl.py watch            # every door decision live: time, answer, user, reason, worker, latency
python tools/clusterctl.py update-code      # push new backend code to running nodes (via SSM; same broker IP)
python tools/clusterctl.py make-admin NAME  # admin rights on the web page (list/delete users)
python tools/load_test.py --clients 8 --duration 60
python tools/clusterctl.py kill-worker      # while a load test runs: no capture is lost
python tools/clusterctl.py down             # ALWAYS at the end of a session (EC2 costs per hour)
```

Cost: each node is a `t3.small` (~$0.026/h with its public IP), so a broker plus
3 workers is ~$0.11/h. The serverless half costs cents when idle.
`down` stops all EC2 cost; `destroy` also deletes the table, bucket, and queues.

## Point the real ESP32 at it

`up` prints `mqtts://<elastic-ip>:8883`. Set it on the device via its portal or
`/admin/config` (no reflash). The broker certificate is regenerated for that IP
and signed by the firmware's CA. The IP changes after `down` unless you pass
`--keep-ip` (about $3.6/month while idle).

## Tests

`backend/tests/test_cluster.py` runs the gateway, several workers, and the API
against simulated AWS (moto), offline: load spread across 3 workers, a crashed
worker's job being redelivered, duplicate deliveries logged once, and a full
real-model run (enroll through the API, unlock through gateway + workers).
