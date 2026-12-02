# Lockmaxxing: gesture-PIN smart lock

An ESP32-CAM lock that opens when you show the right **sequence of hand gestures**.
Each button press captures a photo, sends it over MQTT to AWS IoT Core, and a
Lambda recognizes the gesture with MediaPipe. A correct sequence grants access
(green LED; a refusal sounds the buzzer); every attempt is logged in DynamoDB and shown on a web dashboard.
Everything is designed to deploy inside **AWS Academy Learner Lab**.

```mermaid
flowchart LR
  FW[ESP32-CAM] -- "MQTT lock/{thing}/image" --> IOT[AWS IoT Core]
  IOT -- "IoT Rule -> Lambda action" --> REC[Recognizer Lambda<br/>MediaPipe, LabRole]
  REC --> S3[(S3 captures)]
  REC <--> DDB[(DynamoDB)]
  REC -- "/feedback, /decision" --> IOT --> FW
  USER[Browser] --> CF[CloudFront dashboard] --> API[HTTP API] --> DDB
```

## Layout

| Path | Contents |
|---|---|
| `infra/` | AWS CDK app (Python), role-free bootstrap template, CDK tests |
| `backend/` | Lambda code: `recognizer/`, `api/`, `tests/` (Tasks 2-6) |
| `dashboard/` | Static web dashboard (Task 7) |
| `firmware/` | PlatformIO project for the ESP32-CAM (Tasks 8-9) |
| `tools/` | Lab check, bootstrap, deploy, and (later) provisioning/simulator scripts |

## Status

- [x] Task 1: Learner Lab deployment spike and scaffold
- [x] Task 2: Local gesture recognition
- [x] Task 3: Gesture-PIN state machine
- [x] Task 4: Recognizer Lambda on AWS (deployed and verified end-to-end)
- [ ] Task 5: IoT Core + laptop simulator
- [ ] Task 6: Dashboard API + auth
- [ ] Task 7: Web dashboard
- [ ] Tasks 8-9: Firmware
- [ ] Task 10: Hardening and handoff

### Current direction: distributed version + frontend

The real device uses the `hardwareFirmware/` protocol (Mosquitto broker over mTLS,
verified end-to-end with hardware; see [broker/README.md](broker/README.md)). For
the distributed-computing class, recognition is being split across several EC2
workers, and a REST API feeds the frontend:

```
ESP32 -> broker + gateway (reassemble) -> SQS job queue -> N worker EC2s (MediaPipe)
Browser (frontend on the friend's PC) -> webapi (API Gateway + Lambda) -> DynamoDB (accounts, slots, logs) + S3 (photos)
```

```bash
python tools/clusterctl.py bootstrap && python tools/clusterctl.py deploy-web   # once
python tools/clusterctl.py up --workers 2    # each session; prints the device broker URI
python tools/clusterctl.py down              # end of every session (EC2 bills per hour)
```

- [x] Custom hand signs: enroll from photos, match by hand geometry ([backend/signs](backend/signs))
- [x] Web API (spec v2) on AWS for the friend's frontend (CORS + cross-site cookie): accounts, 3-slot gesture password ([backend/webapi/README.md](backend/webapi/README.md))
- [x] Split the bridge into gateway + queue workers (load balancing, horizontal scaling)
- [x] AWS store for the API (DynamoDB, S3, SQS) and Lambda deploy
- [x] Cluster deploy/teardown (`tools/clusterctl.py`); load test 1/2/3 workers and worker-failure demo:
      9.8 -> 18.9 -> 29.0 captures/s, 0 lost when a worker is killed ([backend/cluster/README.md](backend/cluster/README.md))
- [ ] Re-test with the real ESP32 (point it at the broker URI printed by `clusterctl.py up`)

## Prerequisites

- Python 3.12 or newer (the Lambdas run on Python 3.12)
- Node.js LTS (needed by the CDK, including `pytest` for the CDK tests): https://nodejs.org
- AWS CLI v2
- Docker Desktop (from Task 4 onward)

## Setup (once)

All commands run from the `Lockmaxxing` folder in PowerShell.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r infra\requirements-dev.txt -r backend\requirements-dev.txt -r tools\requirements.txt

# Pinned CDK CLI (aws-cdk 2.1144.0) installed locally into infra\node_modules
cd infra; npm ci; cd ..
```

If PowerShell refuses to run scripts, allow them for the current window only:
`Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`.

## Learner Lab credentials (every session)

The project keeps its own credentials in `Lockmaxxing\.aws\credentials` (gitignored),
separate from your user-wide `%USERPROFILE%\.aws`. Lab credentials expire after about
4 hours. At the start of each session:

1. In the Learner Lab page, click **Start Lab** and wait for the dot to turn green.
2. Click **AWS Details**, then **AWS CLI: Show**, and copy the whole `[default]` block.
3. In PowerShell, from the `Lockmaxxing` folder (note the leading `. `):
   ```powershell
   . .\tools\lab_env.ps1 -Edit
   ```
   Notepad opens the project credentials file. Paste the block (replace any old one),
   save, and close Notepad.
4. Check it works: `aws sts get-caller-identity`

`lab_env.ps1` sets `AWS_SHARED_CREDENTIALS_FILE` and `AWS_CONFIG_FILE` (region us-east-1)
for that PowerShell window only. In a new window, run `. .\tools\lab_env.ps1` again
before using `aws` directly. `bootstrap.ps1`, `deploy.ps1`, `deploy_fallback.ps1`, and
`check_lab.py` find the project file on their own.

Never commit these credentials or paste them into code.

## Task 1: verify the lab

### Local checks (no AWS needed)

```powershell
cd infra
python -m pytest -q    # asserts zero IAM roles/policies, LabRole on the Lambda, python3.12
npx cdk synth          # writes infra\cdk.out
cd ..
```

### Against your lab account

These create real resources in your lab account, so run them with fresh credentials.

```powershell
# 1. Which services does the lab allow? Creates and deletes temporary
#    lockmaxxing-check-* resources (IoT policy, Cognito pool/domain, ECR repo, SSM param).
python tools\check_lab.py

# 2. Role-free bootstrap: one S3 staging bucket + one SSM parameter, no IAM.
.\tools\bootstrap.ps1

# 3. Deploy the hello Lambda (uses LabRole) and invoke it.
.\tools\deploy.ps1
```

Expected: `check_lab.py` prints a PASS/FAIL table, the IoT endpoint, and whether to
use Cognito or the token fallback for the dashboard. `deploy.ps1` ends with
`"message": "Hello from Lockmaxxing! Role-free deploy works."`.

### If the bootstrap is blocked

```powershell
.\tools\deploy_fallback.ps1
```

This skips the bootstrap stack: it creates a plain `lockmaxxing-assets-<account>-us-east-1`
bucket, synthesizes with `-c lab:assetsBucket=<bucket>`, uploads assets with
`tools\publish_assets.py`, and deploys with `aws cloudformation deploy`.

## Task 2: local gesture recognition

No AWS needed. From the `Lockmaxxing` folder:

```powershell
python -m pip install -r backend\requirements-dev.txt
python tools\download_model.py       # MediaPipe model, SHA-256 verified
python tools\fetch_fixtures.py       # optional: public sample photos (already committed)

cd backend
python -m recognizer.cli tests\fixtures\public\Victory.jpg   # Victory.jpg: Victory 0.91 (67 ms)
python -m pytest -q                  # your-own-photo tests skip until you capture some
cd ..

python tools\capture_samples.py      # optional: webcam photos of your own hand
```

Details: [backend/README.md](backend/README.md).

## Task 4: recognizer Lambda on AWS

Needs the model downloaded (Task 2) and fresh lab credentials.

```powershell
.\tools\deploy.ps1
```

This builds `backend/Dockerfile` (MediaPipe + headless OpenCV + the model),
pushes it to the ECR repo `lockmaxxing/recognizer` (created on first run, unique
tag per build), deploys `LockmaxxingRecognizer` (recognizer Lambda on LabRole,
DynamoDB lock table, private captures bucket), and smoke-tests the Lambda with
`Victory.jpg` — expect `"gesture": "Victory", "decision": "progress"`.

### Building the image without local Docker

The image is ~365 MB (too big for a zip Lambda), so it must be built as a
container. `deploy.ps1` builds it **locally if Docker is installed**, otherwise
it falls back to `tools\build_image.py`, which builds in the cloud on a
throwaway EC2 instance (Amazon Linux 2023, LabRole via `LabInstanceProfile`):
it uploads `backend/` to the bootstrap bucket, the instance installs Docker,
builds, pushes to ECR, and self-terminates (~8 min, no inbound ports, a few
cents). CodeBuild is **not** usable here — the Learner Lab policy `Pvoclabs2`
explicitly denies it.

Run the cloud build directly: `python tools\build_image.py`
(`--keep-on-failure` leaves the instance up for inspection).

### Runtime fixes baked into the image

Getting MediaPipe to run in the Lambda sandbox needed three things, all handled
by `backend/Dockerfile` and the stack env (verified end-to-end on AWS):

- The mesa + libglvnd GL/EGL/GLES libraries — MediaPipe's C bindings `dlopen`
  them even in IMAGE mode, and the Lambda base image lacks them.
- `cpufix.so` (an `LD_PRELOAD` shim, `backend/cpufix.c`) — MediaPipe's bundled
  tcmalloc reads `/sys/devices/system/cpu/possible`, which the Lambda sandbox
  does not expose, and aborts the process. The shim redirects those reads.
- `MPLCONFIGDIR=/tmp` — matplotlib (pulled in by MediaPipe) needs a writable
  config dir.

### Operating the deployed Lambda

- Redeploy without rebuilding the image: `.\tools\deploy.ps1 -SkipImage`
- Test it with fixtures: `python tools\invoke_recognizer.py --function <name>
  --thing t1 backend\tests\fixtures\public\Victory.jpg ...` (sends each image as
  one capture, in order; watch the decisions). Note the default `step_timeout`
  is 15 s, so a cold start between the first two gestures can stale the sequence.
- Change the secret sequence by editing `PIN_SEQUENCE` (and the other `PIN_*`
  vars); keep `LOCK_TABLE`, `CAPTURES_BUCKET`, `LD_PRELOAD`, `MPLCONFIGDIR` when
  you do. A `cdk deploy` resets the env to the stack defaults.
- Event shape and decisions: see [backend/README.md](backend/README.md).

## How the role-free deploy works

Learner Lab blocks creating IAM roles, and a normal `cdk bootstrap` creates five of them.

- Stacks use `CliCredentialsStackSynthesizer`, so the CDK CLI deploys with your lab
  credentials instead of assuming bootstrap roles.
- `infra/bootstrap/lab-bootstrap.yaml` creates only the asset bucket
  (`cdk-lockmaxx-assets-<account>-<region>`) and `/cdk-bootstrap/lockmaxx/version`.
  The qualifier `lockmaxx` is set in `infra/cdk.json`.
- Every Lambda uses the existing `LabRole`, imported with `mutable=False`.
- `NoIamResourcesAspect` (`infra/lockmaxxing/lab.py`) fails `cdk synth` if anything
  adds an IAM role or policy. Constructs that do this implicitly and must be avoided:
  `BucketDeployment`, `AwsCustomResource`, S3 event notifications, Lambda `log_retention`,
  and IoT rule actions that need a `roleArn`.

## Teardown (Tasks 1 + 4 resources)

```powershell
cd infra
$acct = aws sts get-caller-identity --query Account --output text
# Task 4 (empty the captures bucket first: DESTROY policy cannot delete a non-empty bucket)
aws s3 rm "s3://$((Get-Content cdk-outputs.json | ConvertFrom-Json).LockmaxxingRecognizer.CapturesBucketName)" --recursive
npx cdk destroy LockmaxxingRecognizer
aws ecr delete-repository --repository-name lockmaxxing/recognizer --force
cd ..
```

```powershell
cd infra; npx cdk destroy LockmaxxingHello; cd ..
$acct = aws sts get-caller-identity --query Account --output text
aws s3 rm "s3://cdk-lockmaxx-assets-$acct-us-east-1" --recursive
aws cloudformation delete-stack --stack-name LockmaxxingBootstrap
```

If you used the fallback, also run
`aws cloudformation delete-stack --stack-name LockmaxxingHello` and
`aws s3 rb "s3://lockmaxxing-assets-$acct-us-east-1" --force`.
