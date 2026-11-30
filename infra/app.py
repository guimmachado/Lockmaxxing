#!/usr/bin/env python3
"""CDK entry point for Lockmaxxing.

Context switches (pass with -c key=value):
  lab:roleName         Name of the pre-existing lab role (default: LabRole)
  lab:assetsBucket     Use this bucket for file assets instead of the bootstrap
                       bucket. Only needed for the no-bootstrap fallback
                       (tools/deploy_fallback.ps1).
  recognizer:imageTag  ECR tag of the recognizer image (set by tools/deploy.ps1
                       after each docker push; default "latest").
  cluster:webCodeDir   Built web app Lambda package (tools/clusterctl.py builds it). The
                       LockmaxxingCluster stack is only defined when this is set,
                       so synthesizing the other stacks needs no build step.
  cluster:secretKey    Session-cookie signing key (tools/clusterctl.py generates one).
  cluster:corsOrigins  Comma-separated frontend origins allowed to call the web API.
"""

import os

import aws_cdk as cdk

from lockmaxxing.cluster_stack import ClusterStack
from lockmaxxing.hello_stack import HelloStack
from lockmaxxing.lab import NoIamResourcesAspect, lab_synthesizer
from lockmaxxing.recognizer_stack import DEFAULT_IMAGE_TAG, RecognizerStack

app = cdk.App()

role_name = app.node.try_get_context("lab:roleName") or "LabRole"
assets_bucket = app.node.try_get_context("lab:assetsBucket")
image_tag = app.node.try_get_context("recognizer:imageTag") or DEFAULT_IMAGE_TAG

env = cdk.Environment(
    # Set by the CDK CLI from the active credentials; None keeps synth working offline.
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION") or "us-east-1",
)

HelloStack(
    app,
    "LockmaxxingHello",
    env=env,
    lab_role_name=role_name,
    synthesizer=lab_synthesizer(file_assets_bucket_name=assets_bucket),
)

RecognizerStack(
    app,
    "LockmaxxingRecognizer",
    env=env,
    lab_role_name=role_name,
    image_tag=image_tag,
    synthesizer=lab_synthesizer(file_assets_bucket_name=assets_bucket),
)

web_code_dir = app.node.try_get_context("cluster:webCodeDir")
if web_code_dir:
    ClusterStack(
        app,
        "LockmaxxingCluster",
        env=env,
        lab_role_name=role_name,
        web_code_dir=web_code_dir,
        secret_key=app.node.try_get_context("cluster:secretKey") or "",
        cors_origins=app.node.try_get_context("cluster:corsOrigins") or "http://localhost:5000,http://127.0.0.1:5000",
        synthesizer=lab_synthesizer(file_assets_bucket_name=assets_bucket),
    )

# Fail synthesis if any stack would create IAM roles/policies (blocked in Learner Lab).
cdk.Aspects.of(app).add(NoIamResourcesAspect())

app.synth()
