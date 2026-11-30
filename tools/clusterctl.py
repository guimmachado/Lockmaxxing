"""Deploy and operate the distributed LockMaxxing cluster in the Learner Lab.

    python tools/clusterctl.py bootstrap          # once per lab account (CDK asset bucket, no IAM)
    python tools/clusterctl.py deploy-web         # DynamoDB, S3, SQS, web API (Flask on Lambda + HTTPS)
                                                  #   --cors-origins: where the frontend runs
    python tools/clusterctl.py up --workers 2     # broker+gateway EC2 + N worker EC2s
    python tools/clusterctl.py scale 3            # add/remove workers (horizontal scaling)
    python tools/clusterctl.py kill-worker        # terminate one worker (fault-tolerance demo)
    python tools/clusterctl.py status             # nodes, worker heartbeats, queue depth
    python tools/clusterctl.py watch              # door decisions live (Ctrl+C stops)
    python tools/clusterctl.py make-admin NAME    # admin rights on the web page (creates NAME if missing)
    python tools/clusterctl.py update-code        # new backend code on running nodes (same IP, lock stays connected)
    python tools/clusterctl.py down               # terminate all EC2 nodes (stops the hourly cost)
    python tools/clusterctl.py destroy            # down + delete the serverless stack and its data

Local state (web URL, session secret, stack outputs, broker IP) is kept in .cluster/state.json
(gitignored). Nodes run as LabRole via LabInstanceProfile; the broker opens only
8883 (mTLS), workers accept no inbound connections.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import deploy_broker as db_tools  # helpers shared with the single-broker deploy

ROOT = db_tools.ROOT
BACKEND = ROOT / "backend"
INFRA = ROOT / "infra"
STATE_DIR = ROOT / ".cluster"
STATE_FILE = STATE_DIR / "state.json"
WEB_BUILD = INFRA / "build" / "web_lambda"
sys.path.insert(0, str(BACKEND))

STACK = "LockmaxxingCluster"
DEFAULT_CORS_ORIGINS = "http://localhost:5000,http://127.0.0.1:5000"  # Flask dev server on the friend's PC
BOOTSTRAP_STACK = "LockmaxxingBootstrap"
PREFIX = "cluster-deploy"
CLUSTER_TAG = {"Key": "lockmaxx-cluster", "Value": "1"}
WORKER_SG = "lockmaxx-worker-sg"
NODE_TYPE = "t3.small"
USER_DATA = """#!/bin/bash
set -xe
exec > /var/log/lockmaxx-bootstrap.log 2>&1
until aws s3 cp "s3://{bucket}/{prefix}/setup_node.sh" /opt/setup_node.sh --region "{region}"; do sleep 5; done
bash /opt/setup_node.sh {role} "{bucket}" "{region}" "{prefix}"
"""


# --- state & AWS helpers ---------------------------------------------------------

def load_state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.is_file() else {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def aws_env(session) -> dict:
    """Environment for subprocesses (aws CLI, cdk) using the same credentials."""
    creds = session.get_credentials().get_frozen_credentials()
    env = {**os.environ, "AWS_ACCESS_KEY_ID": creds.access_key, "AWS_SECRET_ACCESS_KEY": creds.secret_key,
           "AWS_REGION": session.region_name, "AWS_DEFAULT_REGION": session.region_name}
    if creds.token:
        env["AWS_SESSION_TOKEN"] = creds.token
    env.pop("AWS_PROFILE", None)
    return env


def account_of(session) -> str:
    return session.client("sts").get_caller_identity()["Account"]


def assets_bucket(session) -> str:
    return f"cdk-{db_tools.QUALIFIER}-assets-{account_of(session)}-{session.region_name}"


def nodes(ec2, role: str | None = None, states=("pending", "running")) -> list[dict]:
    filters = [{"Name": f"tag:{CLUSTER_TAG['Key']}", "Values": [CLUSTER_TAG["Value"]]},
               {"Name": "instance-state-name", "Values": list(states)}]
    if role:
        filters.append({"Name": "tag:Role", "Values": [role]})
    out = [i for r in ec2.describe_instances(Filters=filters)["Reservations"] for i in r["Instances"]]
    return sorted(out, key=lambda i: i["LaunchTime"])


def require_outputs(state: dict) -> dict:
    if not state.get("outputs"):
        sys.exit("No cluster stack outputs yet. Run: python tools/clusterctl.py deploy-web")
    return state["outputs"]


# --- bootstrap & serverless stack -----------------------------------------------

def cmd_bootstrap(args, session) -> int:
    aws = shutil.which("aws") or sys.exit("AWS CLI v2 not found on PATH")
    subprocess.run([aws, "cloudformation", "deploy", "--stack-name", BOOTSTRAP_STACK,
                    "--template-file", str(INFRA / "bootstrap" / "lab-bootstrap.yaml"),
                    "--parameter-overrides", f"Qualifier={db_tools.QUALIFIER}",
                    "--no-fail-on-empty-changeset"], check=True, env=aws_env(session))
    print(f"Bootstrap ready: s3://{assets_bucket(session)}")
    return 0


def build_web_package() -> Path:
    """Lambda zip contents: `webapi`, the data layer, and Linux x86_64 / py3.12
    wheels (Flask, apig-wsgi, Pillow, tzdata). No MediaPipe, no frontend."""
    if WEB_BUILD.exists():
        shutil.rmtree(WEB_BUILD)
    WEB_BUILD.mkdir(parents=True)
    # Lambda python3.12 = Amazon Linux 2023 (glibc 2.34): manylinux_2_28 wheels (newer Pillow) work too.
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--target", str(WEB_BUILD),
                    "--platform", "manylinux_2_28_x86_64", "--platform", "manylinux2014_x86_64",
                    "--implementation", "cp", "--python-version", "3.12",
                    "--only-binary=:all:", "-r", str(BACKEND / "webapi" / "requirements.txt")], check=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "README.md", "requirements.txt", ".idea", "client")
    shutil.copytree(BACKEND / "webapi", WEB_BUILD / "webapi", ignore=ignore)
    (WEB_BUILD / "cluster").mkdir()
    for name in ("__init__.py", "aws.py", "config.py", "db.py"):  # the data layer only
        shutil.copy2(BACKEND / "cluster" / name, WEB_BUILD / "cluster" / name)
    return WEB_BUILD


def cmd_deploy_web(args, session) -> int:
    state = load_state()
    state.setdefault("secret_key", secrets.token_hex(32))
    if args.cors_origins:
        state["cors_origins"] = ",".join(o.strip().rstrip("/") for o in args.cors_origins.split(",") if o.strip())
    origins = state.get("cors_origins", DEFAULT_CORS_ORIGINS)
    print("Building the web app Lambda package ...")
    code_dir = build_web_package()
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        sys.exit("Node.js (npx) not found; install Node.js LTS")
    env = aws_env(session)
    env.update(CDK_DEFAULT_ACCOUNT=account_of(session), CDK_DEFAULT_REGION=session.region_name)
    env["PATH"] = str(ROOT / ".venv" / "Scripts") + os.pathsep + str(ROOT / ".venv" / "bin") + os.pathsep + env["PATH"]
    outputs_file = STATE_DIR / "cdk-outputs.json"
    STATE_DIR.mkdir(exist_ok=True)
    subprocess.run([npx, "cdk", "deploy", STACK, "--require-approval", "never",
                    "-c", f"cluster:webCodeDir={code_dir}", "-c", f"cluster:secretKey={state['secret_key']}",
                    "-c", f"cluster:corsOrigins={origins}",
                    "--outputs-file", str(outputs_file)], check=True, cwd=INFRA, env=env)
    state["outputs"] = json.loads(outputs_file.read_text())[STACK]
    save_state(state)
    print(f"\nWeb API: {state['outputs']['ApiUrl']}  (frontend origins allowed: {origins})")
    return 0


# --- EC2 nodes --------------------------------------------------------------------

def package_backend() -> bytes:
    model = BACKEND / "recognizer" / "models" / "gesture_recognizer.task"
    if not model.is_file():
        sys.exit(f"Model missing at {model}. Run: python tools/download_model.py")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for pkg in ("recognizer", "signs", "bridge", "cluster"):
            db_tools._add_tree(tar, BACKEND / pkg, f"backend/{pkg}")
        tar.add(BACKEND / "requirements.txt", arcname="backend/requirements.txt")
    return buf.getvalue()


def cluster_env(outputs: dict, region: str, neutral_result: str = "reprovado") -> bytes:
    lines = {"LOCKMAXX_REGION": region, "AWS_DEFAULT_REGION": region, "LOCKMAXX_TABLE": outputs["TableName"],
             "LOCKMAXX_BUCKET": outputs["BucketName"], "LOCKMAXX_JOBS_QUEUE_URL": outputs["JobsQueueUrl"],
             "LOCKMAXX_RESULTS_QUEUE_URL": outputs["ResultsQueueUrl"],
             # firmware word for "no decision yet" (no hand, correct intermediate sign)
             "LOCKMAXX_NEUTRAL_RESULT": neutral_result}
    return "".join(f"{k}={v}\n" for k, v in lines.items()).encode()


def upload_node_files(session, outputs: dict, with_certs: bool, neutral_result: str = "reprovado") -> str:
    bucket = assets_bucket(session)
    s3 = session.client("s3")
    s3.put_object(Bucket=bucket, Key=f"{PREFIX}/backend.tar.gz", Body=package_backend())
    s3.put_object(Bucket=bucket, Key=f"{PREFIX}/cluster.env", Body=cluster_env(outputs, session.region_name, neutral_result))
    s3.put_object(Bucket=bucket, Key=f"{PREFIX}/setup_node.sh", Body=(ROOT / "tools" / "setup_node.sh").read_bytes())
    if with_certs:
        s3.put_object(Bucket=bucket, Key=f"{PREFIX}/certs.tar.gz", Body=db_tools.package_certs())
    return bucket


def ensure_worker_sg(ec2) -> str:
    found = ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [WORKER_SG]}])["SecurityGroups"]
    if found:
        return found[0]["GroupId"]
    vpc = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"][0]["VpcId"]
    return ec2.create_security_group(GroupName=WORKER_SG, VpcId=vpc,
                                     Description="LockMaxxing workers: no inbound, outbound to AWS APIs only",
                                     TagSpecifications=[{"ResourceType": "security-group", "Tags": [db_tools.TAG]}])["GroupId"]


def launch(ec2, session, role: str, sg_id: str, count: int, bucket: str) -> list[str]:
    if count <= 0:
        return []
    resp = ec2.run_instances(
        ImageId=db_tools.latest_ami(ec2), InstanceType=NODE_TYPE, MinCount=count, MaxCount=count,
        SubnetId=db_tools.default_subnet(ec2), SecurityGroupIds=[sg_id],
        IamInstanceProfile={"Name": "LabInstanceProfile"},
        UserData=USER_DATA.format(bucket=bucket, region=session.region_name, prefix=PREFIX, role=role),
        BlockDeviceMappings=[{"DeviceName": "/dev/xvda",
                              "Ebs": {"VolumeSize": 16, "VolumeType": "gp3", "DeleteOnTermination": True}}],
        TagSpecifications=[{"ResourceType": "instance", "Tags": [
            db_tools.TAG, CLUSTER_TAG, {"Key": "Role", "Value": role}, {"Key": "Name", "Value": f"lockmaxx-{role}"}]}],
    )
    ids = [i["InstanceId"] for i in resp["Instances"]]
    print(f"Launched {role} node(s): {', '.join(ids)}")
    return ids


def ensure_eip(ec2) -> tuple[str, str]:
    for a in ec2.describe_addresses(Filters=[{"Name": "tag:Name", "Values": ["lockmaxx-broker"]}])["Addresses"]:
        return a["PublicIp"], a["AllocationId"]
    a = ec2.allocate_address(Domain="vpc", TagSpecifications=[{"ResourceType": "elastic-ip",
                                                               "Tags": [db_tools.TAG, db_tools.NAME_TAG]}])
    return a["PublicIp"], a["AllocationId"]


def cmd_up(args, session) -> int:
    state = load_state()
    outputs = require_outputs(state)
    state["neutral_result"] = args.neutral_result
    save_state(state)
    ec2 = session.client("ec2")
    broker = nodes(ec2, "broker")
    bucket = assets_bucket(session)
    if broker:
        print(f"Broker already running: {broker[0]['InstanceId']} ({state.get('broker_ip')})")
        upload_node_files(session, outputs, with_certs=False, neutral_result=state['neutral_result'])
    else:
        ip, alloc = ensure_eip(ec2)
        db_tools.mint_server_cert(ip)
        upload_node_files(session, outputs, with_certs=True, neutral_result=state['neutral_result'])
        (broker_id,) = launch(ec2, session, "broker", db_tools.ensure_security_group(ec2), 1, bucket)
        ec2.get_waiter("instance_running").wait(InstanceIds=[broker_id])
        ec2.associate_address(InstanceId=broker_id, AllocationId=alloc)
        state["broker_ip"] = ip
        save_state(state)
    scale_to(ec2, session, args.workers, bucket)
    print(f"\nDevice broker URI: mqtts://{state['broker_ip']}:8883")
    if args.wait:
        wait_ready(session, state, args.workers)
    return 0


def scale_to(ec2, session, n: int, bucket: str) -> None:
    running = nodes(ec2, "worker")
    if n > len(running):
        launch(ec2, session, "worker", ensure_worker_sg(ec2), n - len(running), bucket)
    elif n < len(running):
        extra = [i["InstanceId"] for i in running[n:]]  # newest first out
        ec2.terminate_instances(InstanceIds=extra)
        print(f"Terminating worker(s): {', '.join(extra)}")
    else:
        print(f"Already {n} worker(s).")


def cmd_scale(args, session) -> int:
    require_outputs(load_state())
    scale_to(session.client("ec2"), session, args.workers, assets_bucket(session))
    if args.wait:
        wait_ready(session, load_state(), args.workers)
    return 0


def cmd_kill_worker(args, session) -> int:
    ec2 = session.client("ec2")
    running = nodes(ec2, "worker", states=("running",))
    if not running:
        sys.exit("No running workers.")
    victim = running[0]["InstanceId"]
    ec2.terminate_instances(InstanceIds=[victim])
    print(f"Terminated worker {victim} (worker-{victim[-6:]}); its in-flight job returns to the queue within 15 s.")
    return 0


def online_workers(state: dict, session) -> list[dict]:
    from cluster.db import LockDb

    db = LockDb(state["outputs"]["TableName"], resource=session.resource("dynamodb"))
    return [w for w in db.workers() if time.time() - w["last_heartbeat"] < 30]


def wait_ready(session, state: dict, workers: int, timeout_s: int = 900) -> None:
    print(f"Waiting for the broker and {workers} worker(s) (installs take ~4-6 min) ...")
    deadline = time.time() + timeout_s
    broker_ok = False
    while time.time() < deadline:
        if not broker_ok:
            try:
                socket.create_connection((state["broker_ip"], 8883), timeout=5).close()
                broker_ok = True
                print("  broker port 8883 open")
            except OSError:
                pass
        alive = online_workers(state, session)
        if broker_ok and len(alive) >= workers:
            print(f"  {len(alive)} worker(s) online: {', '.join(w['id'] for w in alive)}")
            return
        time.sleep(15)
    print("Timed out waiting; check `python tools/clusterctl.py status`.", file=sys.stderr)


def cmd_status(args, session) -> int:
    state = load_state()
    ec2 = session.client("ec2")
    rows = nodes(ec2, states=("pending", "running", "shutting-down", "stopping", "stopped"))
    print(f"{'role':7} {'instance':20} {'state':14} {'public ip':16} launched")
    for i in rows:
        role = next((t["Value"] for t in i.get("Tags", []) if t["Key"] == "Role"), "?")
        print(f"{role:7} {i['InstanceId']:20} {i['State']['Name']:14} {i.get('PublicIpAddress', '-'):16} "
              f"{i['LaunchTime']:%H:%M:%S}")
    if state.get("outputs"):
        from cluster.aws import Queue
        from cluster.db import LockDb

        db = LockDb(state["outputs"]["TableName"], resource=session.resource("dynamodb"))
        for w in db.workers():
            age = time.time() - w["last_heartbeat"]
            print(f"  {w['id']:16} {'online' if age < 30 else 'offline':8} jobs_done={w['jobs_done']:<5} "
                  f"last heartbeat {age:.0f}s ago")
        waiting, in_flight = Queue(state["outputs"]["JobsQueueUrl"], client=session.client("sqs")).depth()
        print(f"  jobs queue: {waiting} waiting, {in_flight} in flight")
        print(f"  api: {state['outputs']['ApiUrl']}  broker: mqtts://{state.get('broker_ip', '-')}:8883")
    return 0


UPDATE_SCRIPT = """set -e
cd /opt/lockmaxx
aws s3 cp "s3://{bucket}/{prefix}/backend.tar.gz" backend.tar.gz --region {region} --only-show-errors
aws s3 cp "s3://{bucket}/{prefix}/cluster.env" cluster.env --region {region} --only-show-errors
tar xzf backend.tar.gz -C /opt/lockmaxx
for s in lockmaxx-gateway lockmaxx-worker; do
  if systemctl is-enabled --quiet "$s" 2>/dev/null; then systemctl restart "$s"; echo "restarted $s"; fi
done
"""


def cmd_update_code(args, session) -> int:
    """Push the current backend code to the running nodes and restart their services (via SSM).
    The broker keeps its IP and Mosquitto keeps running, so the lock stays connected."""
    state = load_state()
    outputs = require_outputs(state)
    ec2, ssm = session.client("ec2"), session.client("ssm")
    ids = [i["InstanceId"] for i in nodes(ec2, states=("running",))]
    if not ids:
        sys.exit("No running nodes. Use: python tools/clusterctl.py up")
    bucket = upload_node_files(session, outputs, with_certs=False, neutral_result=state.get("neutral_result", "reprovado"))
    script = UPDATE_SCRIPT.format(bucket=bucket, prefix=PREFIX, region=session.region_name)
    cmd = ssm.send_command(InstanceIds=ids, DocumentName="AWS-RunShellScript", Comment="lockmaxx update-code",
                           Parameters={"commands": script.splitlines()})["Command"]["CommandId"]
    print(f"Updating {len(ids)} node(s) ...")
    pending, failed = set(ids), 0
    deadline = time.time() + 180
    while pending and time.time() < deadline:
        time.sleep(3)
        for iid in list(pending):
            try:
                inv = ssm.get_command_invocation(CommandId=cmd, InstanceId=iid)
            except ssm.exceptions.InvocationDoesNotExist:
                continue
            if inv["Status"] in ("Pending", "InProgress", "Delayed"):
                continue
            pending.discard(iid)
            ok = inv["Status"] == "Success"
            failed += not ok
            out = (inv["StandardOutputContent"] or inv["StandardErrorContent"]).strip().replace("\n", "; ")
            print(f"  {iid}: {inv['Status']}  {out}")
    for iid in pending:
        print(f"  {iid}: no answer within 3 min")
    return 1 if failed or pending else 0


def cmd_make_admin(args, session) -> int:
    """Give an account admin rights (list/delete users on the web page). Creates it if missing,
    with a random password printed once. The web API itself can never grant admin."""
    from werkzeug.security import generate_password_hash

    from cluster.db import LockDb

    db = LockDb(require_outputs(load_state())["TableName"], resource=session.resource("dynamodb"))
    user = db.find_user(args.username)
    if user is None:
        password = secrets.token_urlsafe(12)
        user = db.create_user(args.username, generate_password_hash(password))
        print(f"Created account '{user['username']}' with password: {password}")
        print("  (shown only now; change it with POST /api/change-password)")
    db.set_admin(user["id"], not args.revoke)
    print(f"'{user['username']}' is {'no longer' if args.revoke else 'now'} an admin.")
    return 0


def cmd_watch(args, session) -> int:
    """Print every door decision as workers log it (polls DynamoDB once a second; Ctrl+C stops)."""
    from datetime import datetime

    from cluster.db import LockDb

    db = LockDb(require_outputs(load_state())["TableName"], resource=session.resource("dynamodb"))

    def show(a: dict) -> None:
        at = datetime.fromisoformat(a["at"]).astimezone().strftime("%H:%M:%S")
        what = f"burst {a['burst_id']}" if "burst_id" in a else f"photo {a.get('image_id', '?')}"
        answer = "APROVADO " if a.get("device") == "approved" else "reprovado"
        who = a.get("username") or "-"
        print(f"{at}  {what:<11} {answer}  {who:<14} {a.get('details') or a.get('kind', '')}"
              f"   [{a.get('worker', '?')}, {a.get('latency_ms', '?')} ms]", flush=True)

    recent, _ = db.list_attempts(args.last)
    for a in reversed(recent):
        show(a)
    last = recent[0]["id"] if recent else ""
    print(f"--- watching for new decisions (Ctrl+C to stop) ---", flush=True)
    try:
        while True:
            time.sleep(1)
            new, _ = db.list_attempts(50)
            new = [a for a in new if a["id"] > last]
            for a in reversed(new):
                show(a)
            if new:
                last = new[0]["id"]
    except KeyboardInterrupt:
        return 0


def cmd_down(args, session) -> int:
    ec2 = session.client("ec2")
    ids = [i["InstanceId"] for i in nodes(ec2, states=("pending", "running", "stopping", "stopped"))]
    if ids:
        ec2.terminate_instances(InstanceIds=ids)
        print(f"Terminating {len(ids)} node(s): {', '.join(ids)}")
    if not args.keep_ip:
        for a in ec2.describe_addresses(Filters=[{"Name": "tag:Name", "Values": ["lockmaxx-broker"]}])["Addresses"]:
            if a.get("AssociationId"):
                ec2.disassociate_address(AssociationId=a["AssociationId"])
            ec2.release_address(AllocationId=a["AllocationId"])
            print(f"Released Elastic IP {a['PublicIp']}")
        state = load_state()
        state.pop("broker_ip", None)
        save_state(state)
    return 0


def cmd_destroy(args, session) -> int:
    args.keep_ip = False
    cmd_down(args, session)
    state = load_state()
    if state.get("outputs"):
        bucket = session.resource("s3").Bucket(state["outputs"]["BucketName"])
        bucket.objects.all().delete()
        cf = session.client("cloudformation")
        cf.delete_stack(StackName=STACK)
        print(f"Deleting stack {STACK} ...")
        cf.get_waiter("stack_delete_complete").wait(StackName=STACK)
        state.pop("outputs", None)
        save_state(state)
    print("Serverless stack deleted.")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="LockMaxxing cluster tool")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--profile", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("bootstrap")
    web = sub.add_parser("deploy-web")
    web.add_argument("--cors-origins", help="comma-separated frontend origins allowed to call the API "
                     f"(remembered; default {DEFAULT_CORS_ORIGINS})")
    up = sub.add_parser("up")
    up.add_argument("--workers", type=int, default=2)
    up.add_argument("--no-wait", dest="wait", action="store_false")
    up.add_argument("--neutral-result", default="reprovado",
                    help="firmware word for 'no decision yet' captures (once the firmware supports one)")
    sc = sub.add_parser("scale")
    sc.add_argument("workers", type=int)
    sc.add_argument("--no-wait", dest="wait", action="store_false")
    sub.add_parser("kill-worker")
    sub.add_parser("status")
    sub.add_parser("update-code", help="push the backend code to running nodes and restart them")
    ma = sub.add_parser("make-admin", help="give an account admin rights (creates it if missing)")
    ma.add_argument("username")
    ma.add_argument("--revoke", action="store_true", help="remove admin rights instead")
    wt = sub.add_parser("watch", help="print door decisions live")
    wt.add_argument("--last", type=int, default=5, help="also show the last N decisions (default 5)")
    dn = sub.add_parser("down")
    dn.add_argument("--keep-ip", action="store_true", help="keep the Elastic IP (device URI stays the same; ~$3.6/month)")
    sub.add_parser("destroy")
    args = p.parse_args(argv)

    session = db_tools._session(args.region, args.profile)
    handlers = {"bootstrap": cmd_bootstrap, "deploy-web": cmd_deploy_web, "up": cmd_up, "scale": cmd_scale,
                "kill-worker": cmd_kill_worker, "status": cmd_status, "watch": cmd_watch, "make-admin": cmd_make_admin, "update-code": cmd_update_code, "down": cmd_down, "destroy": cmd_destroy}
    return handlers[args.cmd](args, session)


if __name__ == "__main__":
    raise SystemExit(main())
