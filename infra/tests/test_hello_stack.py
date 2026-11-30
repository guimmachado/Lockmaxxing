import aws_cdk as cdk
import pytest
from aws_cdk import aws_iam as iam
from aws_cdk.assertions import Annotations, Match, Template

from lockmaxxing.hello_stack import HelloStack
from lockmaxxing.lab import NoIamResourcesAspect, lab_synthesizer

ACCOUNT = "123456789012"
REGION = "us-east-1"


def _make_stack(app: cdk.App | None = None) -> HelloStack:
    app = app or cdk.App(context={"@aws-cdk/core:bootstrapQualifier": "lockmaxx"})
    stack = HelloStack(
        app,
        "TestHello",
        env=cdk.Environment(account=ACCOUNT, region=REGION),
        synthesizer=lab_synthesizer(),
    )
    cdk.Aspects.of(app).add(NoIamResourcesAspect())
    return stack


@pytest.fixture(scope="module")
def template() -> Template:
    return Template.from_stack(_make_stack())


def test_no_iam_roles(template: Template) -> None:
    template.resource_count_is("AWS::IAM::Role", 0)


def test_no_iam_policies(template: Template) -> None:
    template.resource_count_is("AWS::IAM::Policy", 0)
    template.resource_count_is("AWS::IAM::ManagedPolicy", 0)


def test_lambda_uses_lab_role(template: Template) -> None:
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"Role": f"arn:aws:iam::{ACCOUNT}:role/LabRole"},
    )


def test_lambda_runtime_is_python312(template: Template) -> None:
    template.resource_count_is("AWS::Lambda::Function", 1)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"Runtime": "python3.12", "Handler": "index.handler"},
    )


def test_lambda_code_uses_lab_bootstrap_bucket(template: Template) -> None:
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"Code": {"S3Bucket": f"cdk-lockmaxx-assets-{ACCOUNT}-{REGION}", "S3Key": Match.any_value()}},
    )


def test_function_name_is_exported(template: Template) -> None:
    template.has_output("HelloFunctionName", {"Value": Match.any_value()})


def test_aspect_rejects_iam_roles() -> None:
    app = cdk.App(context={"@aws-cdk/core:bootstrapQualifier": "lockmaxx"})
    stack = _make_stack(app)
    iam.Role(stack, "SneakyRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))

    Annotations.from_stack(stack).has_error(
        "/TestHello/SneakyRole/Resource",
        Match.string_like_regexp("not allowed in AWS Academy Learner Lab"),
    )
