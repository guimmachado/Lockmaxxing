"""Deploy the MQTT broker + analysis bridge on an EC2 instance (for the real device).

The ESP32 firmware needs a classic MQTT broker over mTLS; this stands one up:
  - Allocates an Elastic IP (stable address for the device's broker URI).
  - Mints a broker server cert for that IP, signed by the firmware's CA.
  - Uploads the broker/bridge code + model + certs to the bootstrap S3 bucket.
  - Launches an Amazon Linux 2023 instance (LabRole via LabInstanceProfile) whose
    user-data installs Mosquitto + MediaPipe, runs the broker on :8883 (mTLS,
    require_certificate) and the bridge as a localhost subscriber.
  - Security group: inbound 8883 from 0.0.0.0/0 (gated by mTLS client certs).

Secrets (server.key, client.key) transit a private S3 prefix and are deleted
after the instance pulls them. ca.key never leaves the laptop.

Usage (from repo root):   python tools/deploy_broker.py [--authorized Victory ...]
Teardown:                 python tools/deploy_broker.py --teardown
"""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
BROKER_CERTS = ROOT / "broker" / "certs"
FW_CERTS = ROOT / "hardwareFirmware"  # client.crt/key + ca.key live here
PROJECT_AWS_DIR = ROOT / ".aws"

QUALIFIER = "lockmaxx"
S3_PREFIX = "broker-deploy"
SG_NAME = "lockmaxx-broker-sg"
TAG = {"Key": "project", "Value": "lockmaxxing"}
NAME_TAG = {"Key": "Name", "Value": "lockmaxx-broker"}
INSTANCE_TYPE = "t3.medium"  # MediaPipe needs the RAM/CPU headroom
AMI_NAME_PATTERN = "al2023-ami-2023.*-x86_64"


def _use_project_credentials() -> None:
    cred = PROJECT_AWS_DIR / "credentials"
    if "AWS_SHARED_CREDENTIALS_FILE" not in os.environ and cred.is_file() and cred.stat().st_size > 0:
        os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(cred)
        cfg = PROJECT_AWS_DIR / "config"
        if cfg.is_file():
            os.environ.setdefault("AWS_CONFIG_FILE", str(cfg))


def _session(region: str, profile: str | None) -> boto3.Session:
    _use_project_credentials()
    return boto3.Session(profile_name=profile, region_name=region)


# --- packaging ---------------------------------------------------------------

def _add_tree(tar: tarfile.TarFile, src: Path, arc: str) -> None:
    for path in sorted(src.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            tar.add(path, arcname=f"{arc}/{path.relative_to(src).as_posix()}")


def package_backend() -> bytes:
    model = BACKEND / "recognizer" / "models" / "gesture_recognizer.task"
    if not model.is_file():
        sys.exit(f"Model missing at {model}. Run: python tools/download_model.py")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        _add_tree(tar, BACKEND / "recognizer", "backend/recognizer")
        _add_tree(tar, BACKEND / "bridge", "backend/bridge")
        tar.add(BACKEND / "requirements.txt", arcname="backend/requirements.txt")
    return buf.getvalue()


def package_certs() -> bytes:
    needed = {
        "ca.crt": BROKER_CERTS / "ca.crt",
        "server.crt": BROKER_CERTS / "server.crt",
        "server.key": BROKER_CERTS / "server.key",
        "client.crt": FW_CERTS / "client.crt",
        "client.key": FW_CERTS / "client.key",
    }
    missing = [n for n, p in needed.items() if not p.is_file()]
    if missing:
        sys.exit(f"Missing cert files: {missing}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, path in needed.items():
            tar.add(path, arcname=f"certs/{name}")
    return buf.getvalue()


# --- cert minting ------------------------------------------------------------

def mint_server_cert(public_ip: str) -> None:
    script = ROOT / "broker" / "gen_server_cert.sh"
    print(f"Minting broker server cert for {public_ip} ...")
    subprocess.run(["bash", str(script), public_ip], check=True)


# --- AWS resources -----------------------------------------------------------

def latest_ami(ec2) -> str:
    images = ec2.describe_images(
        Owners=["amazon"],
        Filters=[{"Name": "name", "Values": [AMI_NAME_PATTERN]},
                 {"Name": "state", "Values": ["available"]},
                 {"Name": "architecture", "Values": ["x86_64"]}],
    )["Images"]
    return max(images, key=lambda i: i["CreationDate"])["ImageId"]


def default_subnet(ec2) -> str:
    return ec2.describe_subnets(
        Filters=[{"Name": "default-for-az", "Values": ["true"]}]
    )["Subnets"][0]["SubnetId"]


def ensure_security_group(ec2) -> str:
    existing = ec2.describe_security_groups(
        Filters=[{"Name": "group-name", "Values": [SG_NAME]}]
    )["SecurityGroups"]
    if existing:
        return existing[0]["GroupId"]
    vpc = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"][0]["VpcId"]
    sg_id = ec2.create_security_group(
        GroupName=SG_NAME, Description="LockMaxxing MQTT broker (mTLS :8883)", VpcId=vpc,
        TagSpecifications=[{"ResourceType": "security-group", "Tags": [TAG, {"Key": "Name", "Value": SG_NAME}]}],
    )["GroupId"]
    ec2.authorize_security_group_ingress(
        GroupId=sg_id,
        IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 8883, "ToPort": 8883,
            "IpRanges": [{"CidrIp": "0.0.0.0/0", "Description": "MQTT mTLS (client-cert gated)"}],
        }],
    )
    print(f"Created security group {sg_id} (inbound 8883 from 0.0.0.0/0, mTLS-gated)")
    return sg_id


# user-data just fetches and runs setup_broker.sh (single source of truth).
USER_DATA = r"""#!/bin/bash
set -xe
exec > /var/log/lockmaxx-bootstrap.log 2>&1
until aws s3 cp "s3://{bucket}/{prefix}/setup_broker.sh" /opt/setup_broker.sh --region "{region}"; do sleep 5; done
bash /opt/setup_broker.sh "{bucket}" "{region}" "{authorized}"
"""


def deploy(args) -> int:
    session = _session(args.region, args.profile)
    account = session.client("sts").get_caller_identity()["Account"]
    bucket = f"cdk-{QUALIFIER}-assets-{account}-{args.region}"
    ec2 = session.client("ec2")
    s3 = session.client("s3")

    # 1. Elastic IP (stable address for the server cert + device URI).
    alloc = ec2.allocate_address(Domain="vpc",
        TagSpecifications=[{"ResourceType": "elastic-ip", "Tags": [TAG, NAME_TAG]}])
    eip, alloc_id = alloc["PublicIp"], alloc["AllocationId"]
    print(f"Allocated Elastic IP {eip}")

    try:
        # 2. Server cert for the EIP, then bundle + upload code and certs.
        mint_server_cert(eip)
        print("Uploading backend + certs + setup script to S3 ...")
        s3.put_object(Bucket=bucket, Key=f"{S3_PREFIX}/backend.tar.gz", Body=package_backend())
        s3.put_object(Bucket=bucket, Key=f"{S3_PREFIX}/certs.tar.gz", Body=package_certs())
        s3.put_object(Bucket=bucket, Key=f"{S3_PREFIX}/setup_broker.sh",
                      Body=(ROOT / "tools" / "setup_broker.sh").read_bytes())

        # 3. Security group + instance.
        sg_id = ensure_security_group(ec2)
        user_data = USER_DATA.format(bucket=bucket, region=args.region,
                                     prefix=S3_PREFIX, authorized=" ".join(args.authorized))
        run = ec2.run_instances(
            ImageId=latest_ami(ec2), InstanceType=INSTANCE_TYPE, MinCount=1, MaxCount=1,
            SubnetId=default_subnet(ec2), SecurityGroupIds=[sg_id],
            IamInstanceProfile={"Name": "LabInstanceProfile"},
            UserData=user_data,
            BlockDeviceMappings=[{"DeviceName": "/dev/xvda",
                                  "Ebs": {"VolumeSize": 20, "VolumeType": "gp3", "DeleteOnTermination": True}}],
            TagSpecifications=[{"ResourceType": "instance", "Tags": [TAG, NAME_TAG]}],
        )
        instance_id = run["Instances"][0]["InstanceId"]
        print(f"Launched {instance_id} ({INSTANCE_TYPE}); waiting for running ...")
        ec2.get_waiter("instance_running").wait(InstanceIds=[instance_id])
        ec2.associate_address(InstanceId=instance_id, AllocationId=alloc_id)
        print(f"Associated {eip} with {instance_id}")
    except Exception:
        ec2.release_address(AllocationId=alloc_id)
        raise

    print("\n=== Deployed ===")
    print(f"Broker URI for the device:  mqtts://{eip}:8883")
    print(f"Instance: {instance_id}   Elastic IP: {eip} (alloc {alloc_id})")
    print("Setup runs in user-data (~5-8 min: dnf + pip MediaPipe). Verify with:")
    print(f"  python tools/check_broker.py --host {eip}")
    print("Teardown:  python tools/deploy_broker.py --teardown")
    return 0


def teardown(args) -> int:
    session = _session(args.region, args.profile)
    ec2 = session.client("ec2")
    insts = ec2.describe_instances(
        Filters=[{"Name": "tag:Name", "Values": ["lockmaxx-broker"]},
                 {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}]
    )["Reservations"]
    ids = [i["InstanceId"] for r in insts for i in r["Instances"]]
    if ids:
        ec2.terminate_instances(InstanceIds=ids)
        print(f"Terminating {ids}")
    for a in ec2.describe_addresses(Filters=[{"Name": "tag:Name", "Values": ["lockmaxx-broker"]}])["Addresses"]:
        try:
            ec2.release_address(AllocationId=a["AllocationId"])
            print(f"Released EIP {a['PublicIp']}")
        except ClientError as err:
            print(f"Could not release {a.get('PublicIp')}: {err}")
    print("Security group and S3 objects left in place (reused on next deploy).")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Deploy/teardown the LockMaxxing MQTT broker on EC2")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--profile", default=None)
    p.add_argument("--authorized", nargs="+", default=["Victory"], help="gesture(s) that unlock")
    p.add_argument("--teardown", action="store_true")
    args = p.parse_args(argv)
    return teardown(args) if args.teardown else deploy(args)


if __name__ == "__main__":
    raise SystemExit(main())
