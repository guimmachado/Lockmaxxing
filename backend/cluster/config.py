"""Cluster configuration shared by the gateway, workers, and the API (environment variables).

The deploy tooling writes these into each node's systemd unit and into the
API Lambda's environment.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class ClusterConfig:
    region: str
    table: str  # DynamoDB table (users, signs, attempt log, settings, worker heartbeats)
    bucket: str  # S3 bucket (captures + enrollment photos)
    jobs_queue_url: str  # SQS: gateway/API -> workers
    results_queue_url: str  # SQS: workers -> gateway (unlock decisions for the device)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ClusterConfig:
        env = os.environ if env is None else env
        missing = [k for k in ("LOCKMAXX_TABLE", "LOCKMAXX_BUCKET", "LOCKMAXX_JOBS_QUEUE_URL",
                               "LOCKMAXX_RESULTS_QUEUE_URL") if not env.get(k)]
        if missing:
            raise RuntimeError(f"missing environment variables: {', '.join(missing)}")
        return cls(
            region=env.get("LOCKMAXX_REGION") or env.get("AWS_REGION") or "us-east-1",
            table=env["LOCKMAXX_TABLE"],
            bucket=env["LOCKMAXX_BUCKET"],
            jobs_queue_url=env["LOCKMAXX_JOBS_QUEUE_URL"],
            results_queue_url=env["LOCKMAXX_RESULTS_QUEUE_URL"],
        )
