import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Annotations, Match, Template

from lockmaxxing.cluster_stack import JOB_VISIBILITY, MAX_JOB_DELIVERIES, ClusterStack
from lockmaxxing.lab import NoIamResourcesAspect, lab_synthesizer

ACCOUNT = "123456789012"
REGION = "us-east-1"


@pytest.fixture(scope="module")
def stack(tmp_path_factory) -> ClusterStack:
    code = tmp_path_factory.mktemp("webcode")
    (code / "webapi").mkdir()
    (code / "webapi" / "lambda_handler.py").write_text("handler = None\n")
    app = cdk.App(context={"@aws-cdk/core:bootstrapQualifier": "lockmaxx"})
    stack = ClusterStack(app, "TestCluster", env=cdk.Environment(account=ACCOUNT, region=REGION),
                         web_code_dir=str(code), secret_key="secret-key", synthesizer=lab_synthesizer())
    cdk.Aspects.of(app).add(NoIamResourcesAspect())
    return stack


@pytest.fixture(scope="module")
def template(stack) -> Template:
    return Template.from_stack(stack)


def test_no_iam_resources_and_no_errors(stack, template) -> None:
    for t in ("AWS::IAM::Role", "AWS::IAM::Policy", "AWS::IAM::ManagedPolicy", "AWS::IAM::InstanceProfile"):
        template.resource_count_is(t, 0)
    assert not Annotations.from_stack(stack).find_error("*", Match.any_value())


def test_no_custom_resources(template) -> None:
    assert not [r for r in template.to_json()["Resources"].values() if r["Type"].startswith("Custom::")]


def test_table_keys_and_ttl(template) -> None:
    template.has_resource_properties("AWS::DynamoDB::Table", {
        "BillingMode": "PAY_PER_REQUEST",
        "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True},
    })


def test_jobs_queue_redelivers_then_dead_letters(template) -> None:
    template.resource_count_is("AWS::SQS::Queue", 3)  # jobs, dead-letter, results
    template.has_resource_properties("AWS::SQS::Queue", {
        "VisibilityTimeout": JOB_VISIBILITY.to_seconds(),
        "RedrivePolicy": {"deadLetterTargetArn": Match.any_value(), "maxReceiveCount": MAX_JOB_DELIVERIES},
    })


def test_bucket_private_and_only_captures_expire(template) -> None:
    template.has_resource_properties("AWS::S3::Bucket", {
        "PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "BlockPublicPolicy": True,
                                           "IgnorePublicAcls": True, "RestrictPublicBuckets": True},
        "LifecycleConfiguration": {"Rules": [Match.object_like({"ExpirationInDays": 14, "Prefix": "captures/"})]},
    })


def test_web_lambda_on_lab_role_with_config(template) -> None:
    template.has_resource_properties("AWS::Lambda::Function", {
        "Role": f"arn:aws:iam::{ACCOUNT}:role/LabRole",
        "Runtime": "python3.12",
        "Handler": "webapi.lambda_handler.handler",
        "Timeout": 25,
        "Environment": {"Variables": Match.object_like({
            "LOCKMAXX_WEB_MODE": "aws", "LOCKMAXX_SECRET_KEY": "secret-key",
            "LOCKMAXX_CORS_ORIGINS": "http://localhost:5000,http://127.0.0.1:5000",
            "LOCKMAXX_TABLE": Match.any_value(), "LOCKMAXX_JOBS_QUEUE_URL": Match.any_value(),
        })},
    })


def test_http_api(template) -> None:
    template.has_resource_properties("AWS::ApiGatewayV2::Api", {"ProtocolType": "HTTP"})


def test_outputs(template) -> None:
    for name in ("ApiUrl", "TableName", "BucketName", "JobsQueueUrl", "ResultsQueueUrl", "JobsDlqUrl"):
        template.has_output(name, {"Value": Match.any_value()})


def test_secret_required(tmp_path) -> None:
    with pytest.raises(ValueError):
        ClusterStack(cdk.App(), "X", web_code_dir=str(tmp_path), secret_key="")
