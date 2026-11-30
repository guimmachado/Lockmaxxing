"""Build and push the recognizer Lambda image with a throwaway EC2 instance.

No local Docker and no CodeBuild (the Learner Lab denies CodeBuild). The flow:

  1. Zip backend/ (Dockerfile, recognizer/ with the model) and upload it to the
     CDK bootstrap assets bucket.
  2. Create the ECR repo lockmaxxing/recognizer if missing.
  3. Launch a short-lived EC2 instance (Amazon Linux 2023, LabInstanceProfile).
     Its user-data installs Docker, pulls the zip from S3, builds the image,
     pushes it to ECR, and terminates the instance.
  4. Poll ECR until the new tag appears, then make sure the instance is gone.

The instance opens no inbound ports (outbound only) and self-terminates, so it
is not reachable and costs a few cents. On failure the EC2 console output
(cloud-init / user-data log) is printed for debugging.

Usage:
    python tools/build_image.py [--region us-east-1] [--profile NAME]
                                [--tag TAG] [--tag-file PATH]
                                [--instance-type t3.large] [--keep-on-failure]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
MODEL = BACKEND / "recognizer" / "models" / "gesture_recognizer.task"
PROJECT_AWS_DIR = ROOT / ".aws"

REPO_NAME = "lockmaxxing/recognizer"
QUALIFIER = "lockmaxx"  # must match infra/cdk.json and the bootstrap stack
SOURCE_PREFIX = "ec2build/recognizer-src"
INSTANCE_PROFILE = "LabInstanceProfile"
AMI_NAME_PATTERN = "al2023-ami-2023.*-x86_64"
DEFAULT_INSTANCE_TYPE = "t3.large"
BUILD_TIMEOUT_SECONDS = 25 * 60
POLL_SECONDS = 15

# What goes into the source zip (paths relative to backend/).
INCLUDE_FILES = ("Dockerfile", "requirements.txt", ".dockerignore", "cpufix.c")
INCLUDE_DIRS = ("recognizer",)
EXCLUDE_DIR_NAMES = {"__pycache__"}

USER_DATA_TEMPLATE = """#!/bin/bash
set -xe
exec > /var/log/lockmaxxing-build.log 2>&1
echo "=== lockmaxxing recognizer image build ==="
dnf install -y docker unzip
systemctl start docker
cd /root
aws s3 cp "s3://{bucket}/{key}" src.zip --region {region}
mkdir -p src && cd src && unzip -o ../src.zip
aws ecr get-login-password --region {region} | docker login --username AWS --password-stdin {registry}
docker build -t "{registry}/{repo}:{tag}" .
docker push "{registry}/{repo}:{tag}"
echo "=== pushed {repo}:{tag} ==="
shutdown -h now
"""


def _use_project_credentials() -> None:
    """Prefer Lockmaxxing/.aws/credentials (see tools/lab_env.ps1) when it exists."""
    cred_file = PROJECT_AWS_DIR / "credentials"
    if "AWS_SHARED_CREDENTIALS_FILE" not in os.environ and cred_file.is_file() and cred_file.stat().st_size > 0:
        os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(cred_file)
        config_file = PROJECT_AWS_DIR / "config"
        if config_file.is_file():
            os.environ.setdefault("AWS_CONFIG_FILE", str(config_file))


def _zip_source() -> bytes:
    """Zip the backend build context with stable ordering (so the S3 key is a content hash)."""
    if not MODEL.is_file():
        sys.exit(f"Model missing at {MODEL}. Run: python tools\\download_model.py")
    files: list[Path] = [BACKEND / name for name in INCLUDE_FILES]
    for dir_name in INCLUDE_DIRS:
        files.extend(
            p
            for p in sorted((BACKEND / dir_name).rglob("*"))
            if p.is_file() and not EXCLUDE_DIR_NAMES.intersection(p.parts)
        )
    missing = [p for p in files if not p.is_file()]
    if missing:
        sys.exit(f"Source files missing: {missing}")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            info = zipfile.ZipInfo(path.relative_to(BACKEND).as_posix())  # fixed date: stable hash
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16  # world-readable once unzipped on the builder
            zf.writestr(info, path.read_bytes())
    return buffer.getvalue()


def _upload_source(session: boto3.Session, account: str, region: str, data: bytes) -> tuple[str, str]:
    bucket = f"cdk-{QUALIFIER}-assets-{account}-{region}"
    key = f"{SOURCE_PREFIX}-{hashlib.sha256(data).hexdigest()[:16]}.zip"
    s3 = session.client("s3")
    try:
        s3.head_object(Bucket=bucket, Key=key)
        print(f"Source unchanged: s3://{bucket}/{key}")
        return bucket, key
    except ClientError as err:
        code = err.response.get("Error", {}).get("Code")
        if code == "NoSuchBucket":
            sys.exit(f"Bootstrap bucket {bucket} not found. Run: .\\tools\\bootstrap.ps1")
        if code not in ("404", "NoSuchKey", "NotFound"):
            raise
    print(f"Uploading source ({len(data) / 1e6:.1f} MB) to s3://{bucket}/{key}")
    s3.put_object(Bucket=bucket, Key=key, Body=data)
    return bucket, key


def _ensure_repo(session: boto3.Session) -> None:
    ecr = session.client("ecr")
    try:
        ecr.describe_repositories(repositoryNames=[REPO_NAME])
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") != "RepositoryNotFoundException":
            raise
        print(f"Creating ECR repository {REPO_NAME}")
        ecr.create_repository(repositoryName=REPO_NAME, imageScanningConfiguration={"scanOnPush": True})


def _image_exists(session: boto3.Session, tag: str) -> bool:
    try:
        session.client("ecr").describe_images(repositoryName=REPO_NAME, imageIds=[{"imageTag": tag}])
        return True
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") in ("ImageNotFoundException", "RepositoryNotFoundException"):
            return False
        raise


def _latest_ami(session: boto3.Session) -> str:
    images = session.client("ec2").describe_images(
        Owners=["amazon"],
        Filters=[
            {"Name": "name", "Values": [AMI_NAME_PATTERN]},
            {"Name": "state", "Values": ["available"]},
            {"Name": "architecture", "Values": ["x86_64"]},
        ],
    )["Images"]
    if not images:
        sys.exit("No Amazon Linux 2023 AMI found.")
    return max(images, key=lambda i: i["CreationDate"])["ImageId"]


def _default_subnet(session: boto3.Session) -> str:
    subnets = session.client("ec2").describe_subnets(
        Filters=[{"Name": "default-for-az", "Values": ["true"]}]
    )["Subnets"]
    if not subnets:
        sys.exit("No default subnet found; cannot place the build instance.")
    return subnets[0]["SubnetId"]


def _launch_builder(
    session: boto3.Session, account: str, region: str, bucket: str, key: str, tag: str,
    instance_type: str,
) -> str:
    ec2 = session.client("ec2")
    user_data = USER_DATA_TEMPLATE.format(
        bucket=bucket, key=key, region=region, repo=REPO_NAME, tag=tag,
        registry=f"{account}.dkr.ecr.{region}.amazonaws.com",
    )
    reservation = ec2.run_instances(
        ImageId=_latest_ami(session),
        InstanceType=instance_type,
        MinCount=1,
        MaxCount=1,
        SubnetId=_default_subnet(session),
        IamInstanceProfile={"Name": INSTANCE_PROFILE},
        UserData=base64.b64encode(user_data.encode()).decode(),
        InstanceInitiatedShutdownBehavior="terminate",  # self-destruct after the build
        BlockDeviceMappings=[  # the build pulls ~1 GB of wheels + base image
            {"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 30, "VolumeType": "gp3", "DeleteOnTermination": True}}
        ],
        TagSpecifications=[
            {"ResourceType": "instance",
             "Tags": [{"Key": "Name", "Value": "lockmaxxing-image-builder"},
                      {"Key": "project", "Value": "lockmaxxing"}]}
        ],
    )
    instance_id = reservation["Instances"][0]["InstanceId"]
    print(f"Launched builder instance {instance_id} ({instance_type})")
    return instance_id


def _instance_state(session: boto3.Session, instance_id: str) -> str:
    try:
        reservations = session.client("ec2").describe_instances(InstanceIds=[instance_id])["Reservations"]
    except ClientError:
        return "unknown"
    for res in reservations:
        for inst in res["Instances"]:
            return inst["State"]["Name"]
    return "unknown"


def _print_console(session: boto3.Session, instance_id: str) -> None:
    try:
        output = session.client("ec2").get_console_output(InstanceId=instance_id, Latest=True).get("Output", "")
    except ClientError as err:
        print(f"Could not read console output: {err}", file=sys.stderr)
        return
    if not output:
        print("Console output not available yet (it can lag a few minutes).", file=sys.stderr)
        return
    tail = "\n".join(output.splitlines()[-60:])
    print(f"--- EC2 console output tail ({instance_id}) ---\n{tail}", file=sys.stderr)


def _terminate(session: boto3.Session, instance_id: str) -> None:
    try:
        session.client("ec2").terminate_instances(InstanceIds=[instance_id])
        print(f"Terminated {instance_id}")
    except ClientError as err:
        print(f"Could not terminate {instance_id}: {err}", file=sys.stderr)


def _wait_for_image(session: boto3.Session, instance_id: str, tag: str) -> bool:
    """Poll ECR for the tag. Returns True on success, False on timeout/instance death."""
    deadline = time.time() + BUILD_TIMEOUT_SECONDS
    terminated_at: float | None = None
    print("Building on EC2 (install Docker -> build -> push); typically 6-12 minutes...")
    while time.time() < deadline:
        time.sleep(POLL_SECONDS)
        if _image_exists(session, tag):
            return True
        state = _instance_state(session, instance_id)
        if state in ("shutting-down", "terminated"):
            # The image push happens just before shutdown; allow a short grace race.
            if terminated_at is None:
                terminated_at = time.time()
                print(f"  instance {state}; final ECR check...")
            elif time.time() - terminated_at > 45:
                return _image_exists(session, tag)
        else:
            print(f"  instance {state}, image not in ECR yet...")
    print("Timed out waiting for the image.", file=sys.stderr)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the recognizer image on a throwaway EC2 instance")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--tag", default=None, help="image tag (default: ec2-<utc timestamp>)")
    parser.add_argument("--tag-file", type=Path, default=None, help="write the pushed tag here")
    parser.add_argument("--instance-type", default=DEFAULT_INSTANCE_TYPE)
    parser.add_argument("--keep-on-failure", action="store_true", help="don't terminate the instance if the build fails")
    args = parser.parse_args()

    _use_project_credentials()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    try:
        account = session.client("sts").get_caller_identity()["Account"]
    except ClientError:
        sys.exit("No valid AWS credentials. Start the lab, then run: . .\\tools\\lab_env.ps1 -Edit")

    tag = args.tag or datetime.now(timezone.utc).strftime("ec2-%Y%m%d-%H%M%S")
    bucket, key = _upload_source(session, account, args.region, _zip_source())
    _ensure_repo(session)
    instance_id = _launch_builder(session, account, args.region, bucket, key, tag, args.instance_type)

    try:
        ok = _wait_for_image(session, instance_id, tag)
    except KeyboardInterrupt:
        _terminate(session, instance_id)
        raise

    if not ok:
        _print_console(session, instance_id)
        if not args.keep_on_failure:
            _terminate(session, instance_id)
        else:
            print(f"Left {instance_id} running for inspection (remember to terminate it).", file=sys.stderr)
        return 1

    # Success: the instance self-terminates, but make sure it is really gone.
    if _instance_state(session, instance_id) not in ("shutting-down", "terminated"):
        _terminate(session, instance_id)

    if args.tag_file:
        args.tag_file.write_text(tag, encoding="ascii")
    print(f"Image pushed: {REPO_NAME}:{tag}")
    print(tag)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
