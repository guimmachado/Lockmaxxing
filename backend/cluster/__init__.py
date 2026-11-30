"""Distributed backend: gateway (MQTT <-> queue), stateless workers (MediaPipe), shared DynamoDB/S3/SQS.

Imports nothing heavy at package level; ``worker`` and ``jobs`` load MediaPipe lazily.
"""
