"""Invoke the deployed recognizer Lambda with a fixture image (manual AWS test).

Usage:
    python tools/invoke_recognizer.py --function NAME --thing t1 IMAGE [IMAGE ...]

Each image is sent as one capture, in order, so you can walk a gesture sequence
against the live Lambda and watch the decisions. Uses the project credentials
(Lockmaxxing/.aws) like the other tools.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
PROJECT_AWS_DIR = ROOT / ".aws"


def _use_project_credentials() -> None:
    cred_file = PROJECT_AWS_DIR / "credentials"
    if "AWS_SHARED_CREDENTIALS_FILE" not in os.environ and cred_file.is_file() and cred_file.stat().st_size > 0:
        os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(cred_file)
        config_file = PROJECT_AWS_DIR / "config"
        if config_file.is_file():
            os.environ.setdefault("AWS_CONFIG_FILE", str(config_file))


def main() -> int:
    parser = argparse.ArgumentParser(description="Invoke the recognizer Lambda with fixture images")
    parser.add_argument("--function", required=True, help="Lambda function name")
    parser.add_argument("--thing", default="aws-test", help="thing_name to send")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("images", nargs="+", type=Path)
    args = parser.parse_args()

    _use_project_credentials()
    client = boto3.Session(profile_name=args.profile, region_name=args.region).client("lambda")

    exit_code = 0
    for image in args.images:
        payload = json.dumps(
            {"thing_name": args.thing, "image_b64": base64.b64encode(image.read_bytes()).decode()}
        ).encode()
        resp = client.invoke(FunctionName=args.function, Payload=payload)
        body = resp["Payload"].read().decode()
        if resp.get("FunctionError"):
            print(f"{image.name}: ERROR {body}", file=sys.stderr)
            exit_code = 1
            continue
        result = json.loads(body)
        print(f"{image.name:16} -> gesture={result['gesture']:12} "
              f"score={result['score']:.2f}  decision={result['decision']}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
