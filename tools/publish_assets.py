"""Upload a synthesized CDK stack's file assets without the CDK CLI.

Used only by the no-bootstrap fallback (tools/deploy_fallback.ps1): it reads
``<stack>.assets.json`` from the cloud assembly, zips directory assets, and
uploads every file asset to its S3 destination using the current credentials.
Docker image assets are not supported (Lockmaxxing pushes its image with docker).

Usage:
    python tools/publish_assets.py --assembly infra/cdk.out --stack LockmaxxingHello
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

import boto3
from botocore.exceptions import ClientError


def _substitute(value: str, account: str, region: str, partition: str) -> str:
    return (
        value.replace("${AWS::AccountId}", account)
        .replace("${AWS::Region}", region)
        .replace("${AWS::Partition}", partition)
    )


def _zip_directory(directory: Path) -> Path:
    """Zip a directory with stable ordering; returns the temp zip path."""
    fd, tmp = tempfile.mkstemp(suffix=".zip", prefix="lockmaxxing-asset-")
    os.close(fd)
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            zf.write(path, path.relative_to(directory).as_posix())
    return Path(tmp)


def _object_exists(s3, bucket: str, key: str) -> bool:
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def publish(assembly: Path, stack: str, region: str, profile: str | None) -> int:
    manifest_path = assembly / f"{stack}.assets.json"
    if not manifest_path.exists():
        print(f"Asset manifest not found: {manifest_path}. Run 'npx cdk synth' first.", file=sys.stderr)
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    session = boto3.Session(profile_name=profile, region_name=region)
    identity = session.client("sts").get_caller_identity()
    account = identity["Account"]
    partition = identity["Arn"].split(":")[1]
    s3 = session.client("s3")

    if manifest.get("dockerImages"):
        print("Docker image assets are not supported by this fallback; push images with docker.", file=sys.stderr)
        return 2

    for asset_id, asset in manifest.get("files", {}).items():
        source = asset["source"]
        src_path = assembly / source["path"]
        name = asset.get("displayName", asset_id[:12])
        tmp_zip: Path | None = None
        try:
            if source.get("packaging") == "zip" and src_path.is_dir():
                tmp_zip = _zip_directory(src_path)
                upload_path = tmp_zip
            else:
                upload_path = src_path

            for dest in asset["destinations"].values():
                bucket = _substitute(dest["bucketName"], account, region, partition)
                key = _substitute(dest["objectKey"], account, region, partition)
                if _object_exists(s3, bucket, key):
                    print(f"  [skip]   {name} -> s3://{bucket}/{key} (already uploaded)")
                    continue
                s3.upload_file(str(upload_path), bucket, key)
                print(f"  [upload] {name} -> s3://{bucket}/{key}")
        finally:
            if tmp_zip is not None:
                tmp_zip.unlink(missing_ok=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--assembly", type=Path, default=Path("infra/cdk.out"))
    parser.add_argument("--stack", required=True)
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    args = parser.parse_args()
    return publish(args.assembly, args.stack, args.region, args.profile)


if __name__ == "__main__":
    sys.exit(main())
