import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from lockmaxxing.lab import NoIamResourcesAspect, lab_synthesizer
from lockmaxxing.recognizer_stack import REPOSITORY_NAME, RecognizerStack

ACCOUNT = "123456789012"
REGION = "us-east-1"
TAG = "test-tag"


def _make_stack() -> RecognizerStack:
    app = cdk.App(context={"@aws-cdk/core:bootstrapQualifier": "lockmaxx"})
    stack = RecognizerStack(
        app,
        "TestRecognizer",
        env=cdk.Environment(account=ACCOUNT, region=REGION),
        image_tag=TAG,
        synthesizer=lab_synthesizer(),
    )
    cdk.Aspects.of(app).add(NoIamResourcesAspect())
    return stack


@pytest.fixture(scope="module")
def template() -> Template:
    return Template.from_stack(_make_stack())


def test_no_iam_resources(template: Template) -> None:
    template.resource_count_is("AWS::IAM::Role", 0)
    template.resource_count_is("AWS::IAM::Policy", 0)
    template.resource_count_is("AWS::IAM::ManagedPolicy", 0)


def test_no_custom_resources(template: Template) -> None:
    # auto_delete_objects / log_retention / BucketDeployment would add these.
    assert not [
        t for t in template.to_json()["Resources"].values() if t["Type"].startswith("Custom::")
    ]


def test_lambda_uses_lab_role_and_pushed_image(template: Template) -> None:
    template.resource_count_is("AWS::Lambda::Function", 1)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Role": f"arn:aws:iam::{ACCOUNT}:role/LabRole",
            "PackageType": "Image",
            "MemorySize": 2048,
            "Timeout": 30,
        },
    )
    # ImageUri is an Fn::Join over the ECR domain; check the repo:tag suffix.
    functions = template.find_resources("AWS::Lambda::Function")
    (function,) = functions.values()
    join_parts = function["Properties"]["Code"]["ImageUri"]["Fn::Join"][1]
    assert join_parts[-1].endswith(f"/{REPOSITORY_NAME}:{TAG}")


def test_lambda_environment_points_at_table_and_bucket(template: Template) -> None:
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Environment": {
                "Variables": {
                    "LOCK_TABLE": Match.any_value(),
                    "CAPTURES_BUCKET": Match.any_value(),
                }
            }
        },
    )


def test_table_is_on_demand_with_pk_sk(template: Template) -> None:
    template.resource_count_is("AWS::DynamoDB::Table", 1)
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {
            "BillingMode": "PAY_PER_REQUEST",
            "KeySchema": [
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
        },
    )


def test_bucket_is_private_encrypted_and_expires_captures(template: Template) -> None:
    template.resource_count_is("AWS::S3::Bucket", 1)
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
            "BucketEncryption": Match.any_value(),
            "LifecycleConfiguration": {
                "Rules": [Match.object_like({"ExpirationInDays": 30, "Status": "Enabled"})]
            },
        },
    )


def test_outputs_exported(template: Template) -> None:
    for name in ("RecognizerFunctionName", "LockTableName", "CapturesBucketName"):
        template.has_output(name, {"Value": Match.any_value()})
