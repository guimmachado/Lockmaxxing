"""Probe which AWS services the Learner Lab account allows for Lockmaxxing.

Runs read-only calls plus a few create-then-delete probes. Every temporary
resource is named ``lockmaxxing-check-<random>`` and removed in a ``finally``
block, even if the probe fails halfway.

Temporary resources created (and deleted again):
  - IoT policy
  - Cognito user pool + Hosted UI domain
  - ECR repository
  - SSM SecureString parameter

Usage:
    python tools/check_lab.py [--region us-east-1] [--profile NAME]
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"


class ProbeSkipped(Exception):
    """Raised when a probe cannot run because an earlier probe failed."""


@dataclass
class Result:
    name: str
    status: str
    detail: str


@dataclass
class Report:
    results: list[Result] = field(default_factory=list)
    iot_endpoint: str | None = None

    def run(self, name: str, probe: Callable[[], str]) -> bool:
        try:
            detail = probe()
            self.results.append(Result(name, PASS, detail))
            return True
        except ClientError as err:
            error = err.response.get("Error", {})
            self.results.append(Result(name, FAIL, f"{error.get('Code')}: {error.get('Message')}"))
        except BotoCoreError as err:
            self.results.append(Result(name, FAIL, str(err)))
        except ProbeSkipped as err:
            self.results.append(Result(name, FAIL, f"skipped: {err}"))
        return False

    def status(self, name: str) -> str | None:
        return next((r.status for r in self.results if r.name == name), None)


def _error_code(err: ClientError) -> str:
    return err.response.get("Error", {}).get("Code", "")


PROJECT_AWS_DIR = Path(__file__).resolve().parent.parent / ".aws"


def _use_project_credentials() -> None:
    """Prefer Lockmaxxing/.aws/credentials (see tools/lab_env.ps1) when it exists.

    Must run before any boto3 session is created. An explicit
    AWS_SHARED_CREDENTIALS_FILE set by the user always wins.
    """
    cred_file = PROJECT_AWS_DIR / "credentials"
    if "AWS_SHARED_CREDENTIALS_FILE" not in os.environ and cred_file.is_file() and cred_file.stat().st_size > 0:
        os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(cred_file)
        config_file = PROJECT_AWS_DIR / "config"
        if config_file.is_file():
            os.environ.setdefault("AWS_CONFIG_FILE", str(config_file))
    source = os.environ.get("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials (default)")
    print(f"Credentials file: {source}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Lockmaxxing Learner Lab capability check")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    args = parser.parse_args()

    _use_project_credentials()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    suffix = secrets.token_hex(4)
    temp_name = f"lockmaxxing-check-{suffix}"

    # --- Identity (no secrets printed) ----------------------------------------
    try:
        identity = session.client("sts").get_caller_identity()
    except NoCredentialsError:
        print("No AWS credentials found. Start the lab, then run: . .\\tools\\lab_env.ps1 -Edit")
        return 1
    except ClientError as err:
        print(f"Credentials rejected ({_error_code(err)}). They probably expired: refresh them from 'AWS Details'.")
        return 1
    account = identity["Account"]
    print(f"Account: {account}")
    print(f"Caller:  {identity['Arn']}")
    print(f"Region:  {args.region}")
    print(f"Temp resource name: {temp_name}\n")

    report = Report()
    iot = session.client("iot")
    cognito = session.client("cognito-idp")
    ecr = session.client("ecr")
    ssm = session.client("ssm")

    # --- IoT Core ---------------------------------------------------------------
    def iot_endpoint() -> str:
        report.iot_endpoint = iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]
        return report.iot_endpoint

    def iot_policy() -> str:
        doc = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Action": "iot:Connect",
                "Resource": f"arn:aws:iot:{args.region}:{account}:client/{temp_name}",
            }],
        }
        iot.create_policy(policyName=temp_name, policyDocument=json.dumps(doc))
        try:
            return "created + deleted temp policy"
        finally:
            iot.delete_policy(policyName=temp_name)

    report.run("IoT: describe_endpoint (Data-ATS)", iot_endpoint)
    report.run("IoT: create/delete policy", iot_policy)

    # --- Cognito ----------------------------------------------------------------
    def cognito_list() -> str:
        pools = cognito.list_user_pools(MaxResults=10)["UserPools"]
        return f"{len(pools)} user pool(s) visible"

    pool_holder: dict[str, str] = {}

    def cognito_pool() -> str:
        pool_id = cognito.create_user_pool(PoolName=temp_name)["UserPool"]["Id"]
        pool_holder["id"] = pool_id
        return f"created temp pool {pool_id}"

    def cognito_domain() -> str:
        if "id" not in pool_holder:
            raise ProbeSkipped("user pool could not be created")
        cognito.create_user_pool_domain(Domain=temp_name, UserPoolId=pool_holder["id"])
        try:
            return f"created + deleted Hosted UI domain {temp_name}"
        finally:
            cognito.delete_user_pool_domain(Domain=temp_name, UserPoolId=pool_holder["id"])

    report.run("Cognito: list_user_pools", cognito_list)
    try:
        report.run("Cognito: create user pool", cognito_pool)
        report.run("Cognito: create Hosted UI domain", cognito_domain)
    finally:
        if "id" in pool_holder:
            try:
                cognito.delete_user_pool(UserPoolId=pool_holder["id"])
            except ClientError as err:
                print(f"WARNING: could not delete temp user pool {pool_holder['id']} ({_error_code(err)}). Delete it manually.")

    # --- CloudFront, API Gateway ------------------------------------------------
    def cloudfront_list() -> str:
        dist = session.client("cloudfront").list_distributions(MaxItems="5")["DistributionList"]
        return f"{dist.get('Quantity', 0)} distribution(s) visible (list only; creation is tested in Task 7)"

    def http_api_list() -> str:
        apis = session.client("apigatewayv2").get_apis(MaxResults="5")["Items"]
        return f"{len(apis)} HTTP/WebSocket API(s) visible"

    report.run("CloudFront: list_distributions", cloudfront_list)
    report.run("API Gateway (HTTP API): get_apis", http_api_list)

    # --- ECR --------------------------------------------------------------------
    def ecr_list() -> str:
        repos = ecr.describe_repositories(maxResults=5)["repositories"]
        return f"{len(repos)} repositor(ies) visible"

    def ecr_repo() -> str:
        ecr.create_repository(repositoryName=temp_name)
        try:
            return "created + deleted temp repository"
        finally:
            ecr.delete_repository(repositoryName=temp_name, force=True)

    report.run("ECR: describe_repositories", ecr_list)
    report.run("ECR: create/delete repository", ecr_repo)

    # --- Data + compute -----------------------------------------------------------
    report.run(
        "DynamoDB: list_tables",
        lambda: f"{len(session.client('dynamodb').list_tables(Limit=10)['TableNames'])} table(s) visible",
    )
    report.run("S3: list_buckets", lambda: f"{len(session.client('s3').list_buckets()['Buckets'])} bucket(s) visible")
    report.run(
        "Lambda: list_functions",
        lambda: f"{len(session.client('lambda').list_functions(MaxItems=10)['Functions'])} function(s) visible",
    )

    # --- IAM (read-only) ----------------------------------------------------------
    def lab_role() -> str:
        role = session.client("iam").get_role(RoleName="LabRole")["Role"]
        services: list[str] = []
        for stmt in role.get("AssumeRolePolicyDocument", {}).get("Statement", []):
            svc = stmt.get("Principal", {}).get("Service", [])
            services.extend([svc] if isinstance(svc, str) else svc)
        trusts_lambda = "lambda.amazonaws.com" in services
        return f"{role['Arn']} (trusted by lambda.amazonaws.com: {'yes' if trusts_lambda else 'NO'})"

    report.run("IAM: get_role LabRole", lab_role)

    # --- SSM (needed for the token-auth fallback) ---------------------------------
    param_name = f"/lockmaxxing-check/{suffix}"

    def ssm_secure_string() -> str:
        ssm.put_parameter(Name=param_name, Value=secrets.token_urlsafe(16), Type="SecureString")
        try:
            return "put + deleted temp SecureString"
        finally:
            ssm.delete_parameter(Name=param_name)

    report.run("SSM: put/delete SecureString", ssm_secure_string)

    # --- CDK bootstrap status (informational) -------------------------------------
    try:
        version = ssm.get_parameter(Name="/cdk-bootstrap/lockmaxx/version")["Parameter"]["Value"]
        report.results.append(Result("CDK: lab bootstrap present", PASS, f"version {version}"))
    except ClientError as err:
        hint = "run tools/bootstrap.ps1" if _error_code(err) == "ParameterNotFound" else _error_code(err)
        report.results.append(Result("CDK: lab bootstrap present", WARN, f"not found ({hint})"))

    # --- Report -----------------------------------------------------------------
    print("Capability report")
    print("-" * 78)
    width = max(len(r.name) for r in report.results)
    for r in report.results:
        print(f"[{r.status}] {r.name.ljust(width)}  {r.detail}")
    print("-" * 78)

    if report.iot_endpoint:
        print(f"\nIoT data endpoint: {report.iot_endpoint}")
        print(f"  Pass it to CDK later with: -c iot:endpoint={report.iot_endpoint}")

    cognito_ok = all(
        report.status(n) == PASS
        for n in ("Cognito: create user pool", "Cognito: create Hosted UI domain")
    )
    ssm_ok = report.status("SSM: put/delete SecureString") == PASS
    print("\nDashboard auth recommendation:")
    if cognito_ok:
        print("  Use Cognito (User Pool + Hosted UI + JWT authorizer).")
    elif ssm_ok:
        print("  Cognito is blocked: use the bearer-token fallback (Lambda authorizer + SSM SecureString).")
    else:
        print("  Neither Cognito nor SSM SecureString works: auth design needs a rethink before Task 6.")

    core = (
        "IoT: describe_endpoint (Data-ATS)",
        "IoT: create/delete policy",
        "ECR: create/delete repository",
        "DynamoDB: list_tables",
        "S3: list_buckets",
        "Lambda: list_functions",
        "IAM: get_role LabRole",
    )
    blocked = [n for n in core if report.status(n) != PASS]
    if blocked:
        print("\nBlocked services the plan depends on:")
        for n in blocked:
            print(f"  - {n}")
        return 1
    print("\nAll core services the plan depends on are available.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
