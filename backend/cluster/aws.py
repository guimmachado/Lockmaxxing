"""Thin wrappers over SQS (job/result queues) and S3 (photos)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import boto3


@dataclass(frozen=True)
class Message:
    body: dict[str, Any]
    receipt: str
    receive_count: int  # how many times SQS has delivered it (> 1 = redelivery)


class Queue:
    """An SQS queue carrying JSON bodies."""

    def __init__(self, url: str, client: Any = None, region: str | None = None) -> None:
        self.url = url
        self._sqs = client or boto3.client("sqs", region_name=region)

    def send(self, body: dict[str, Any]) -> None:
        self._sqs.send_message(QueueUrl=self.url, MessageBody=json.dumps(body))

    def receive(self, max_messages: int = 1, wait_s: int = 20) -> list[Message]:
        resp = self._sqs.receive_message(
            QueueUrl=self.url, MaxNumberOfMessages=max_messages, WaitTimeSeconds=wait_s,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        out = []
        for m in resp.get("Messages", []):
            try:
                body = json.loads(m["Body"])
            except ValueError:
                body = {"type": "invalid", "raw": m["Body"]}
            out.append(Message(body, m["ReceiptHandle"], int(m.get("Attributes", {}).get("ApproximateReceiveCount", 1))))
        return out

    def delete(self, receipt: str) -> None:
        self._sqs.delete_message(QueueUrl=self.url, ReceiptHandle=receipt)

    def depth(self) -> tuple[int, int]:
        """(waiting, in_flight) approximate message counts."""
        attrs = self._sqs.get_queue_attributes(
            QueueUrl=self.url,
            AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
        )["Attributes"]
        return int(attrs["ApproximateNumberOfMessages"]), int(attrs["ApproximateNumberOfMessagesNotVisible"])


class Blobs:
    """Photos in S3."""

    def __init__(self, bucket: str, client: Any = None, region: str | None = None) -> None:
        self.bucket = bucket
        self._s3 = client or boto3.client("s3", region_name=region)

    def put(self, key: str, data: bytes) -> None:
        self._s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType="image/jpeg")

    def get(self, key: str) -> bytes:
        return self._s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def delete_prefix(self, prefix: str) -> int:
        """Delete every object under ``prefix`` (e.g. a deleted user's gesture photos)."""
        deleted = 0
        for page in self._s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if keys:
                self._s3.delete_objects(Bucket=self.bucket, Delete={"Objects": keys, "Quiet": True})
                deleted += len(keys)
        return deleted

    def url(self, key: str, expires_s: int = 600) -> str:
        return self._s3.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_s
        )
