"""Shared fixtures for the Lambda unit tests.

Every test runs with fake AWS credentials. Tests that touch AWS use the ``aws`` fixture, which
starts moto and creates the buckets, queues and idempotency table the handlers read from their
environment. Services moto cannot emulate (Bedrock, the Support API) are stubbed.
"""

import io
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import boto3
import pytest
from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from moto import mock_aws

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "src" / "templates"
REGION = "us-east-1"
MANAGEMENT_ACCOUNT_ID = "123456789012"
MEMBER_ACCOUNT_ID = "222222222222"
STATE_MACHINE_NAME = "CaseAnalysis-test"

# Powertools reads these when the handler modules are imported, so they must be set up front.
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "case-insights-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "CaseInsightsTest")
os.environ["POWERTOOLS_TRACE_DISABLED"] = "true"
os.environ.setdefault("AWS_DEFAULT_REGION", REGION)

BUCKETS = {
    "ACCOUNT_LIST_BUCKET": "test-account-list",
    "RAW_BUCKET": "test-case-raw",
    "PROCESSED_BUCKET": "test-case-processed",
}
QUEUES = {
    "ACTIVE_ACCOUNTS_QUEUE_URL": "test-active-accounts",
    "ANNOTATION_QUEUE_URL": "test-annotation",
    "SUMMARY_QUEUE_URL": "test-summary",
    "FAILED_CASES_QUEUE_URL": "test-failed-cases",
}
IDEMPOTENCY_TABLE = "test-idempotency"


def _reset_shared_state() -> None:
    from common import aws, bedrock, idempotency, templates

    aws.reset_clients()
    idempotency.reset()
    templates.clear_cache()
    bedrock.set_client(None)
    Metrics().clear_metrics()


@pytest.fixture(autouse=True)
def lambda_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fake credentials, Region and every environment variable the handlers read."""
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SECURITY_TOKEN": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_REGION": REGION,
        "AWS_DEFAULT_REGION": REGION,
        "MANAGEMENT_ACCOUNT_ID": MANAGEMENT_ACCOUNT_ID,
        "MEMBER_ROLE_NAME": "Support-Case-Analysis-Role",
        "SUPPORT_API_REGION": REGION,
        "LOOKBACK_MONTHS": "12",
        "IDEMPOTENCY_TABLE": IDEMPOTENCY_TABLE,
        "TEMPLATES_DIR": str(TEMPLATES_DIR),
        "BEDROCK_MODEL_ID": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
        "BEDROCK_MAX_TOKENS": "1000",
        "STATE_MACHINE_ARN": f"arn:aws:states:{REGION}:{MANAGEMENT_ACCOUNT_ID}:stateMachine:{STATE_MACHINE_NAME}",
        "GLUE_DATABASE": "case_insights_test",
        "GLUE_TABLE": "case_summary",
        "ATHENA_WORKGROUP": "CaseInsights-test",
        **BUCKETS,
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("AWS_PROFILE", "STALE_AFTER_HOURS", "FAILED_RETENTION_DAYS"):
        monkeypatch.delenv(name, raising=False)
    _reset_shared_state()
    yield
    _reset_shared_state()


@dataclass
class AwsResources:
    """Names and URLs of the moto resources created for a test."""

    queues: dict[str, str] = field(default_factory=dict)

    def s3(self) -> Any:
        return boto3.client("s3", region_name=REGION)

    def sqs(self) -> Any:
        return boto3.client("sqs", region_name=REGION)

    def put_json(self, bucket: str, key: str, data: Any) -> None:
        self.s3().put_object(Bucket=bucket, Key=key, Body=json.dumps(data).encode("utf-8"))

    def get_json(self, bucket: str, key: str) -> Any:
        return json.loads(self.s3().get_object(Bucket=bucket, Key=key)["Body"].read())

    def keys(self, bucket: str, prefix: str = "") -> list[str]:
        paginator = self.s3().get_paginator("list_objects_v2")
        return sorted(
            item["Key"]
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix)
            for item in page.get("Contents", [])
        )

    def messages(self, env_name: str) -> list[dict[str, Any]]:
        """Drain and decode every message on the queue configured in ``env_name``."""
        received: list[dict[str, Any]] = []
        while True:
            response = self.sqs().receive_message(
                QueueUrl=self.queues[env_name], MaxNumberOfMessages=10, WaitTimeSeconds=0
            )
            batch = response.get("Messages", [])
            if not batch:
                return received
            received.extend(json.loads(message["Body"]) for message in batch)


@pytest.fixture
def resources(monkeypatch: pytest.MonkeyPatch) -> Iterator[AwsResources]:
    """Start moto and create the buckets, queues and idempotency table."""
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        for bucket in BUCKETS.values():
            s3.create_bucket(Bucket=bucket)
        sqs = boto3.client("sqs", region_name=REGION)
        resources = AwsResources()
        for env_name, queue_name in QUEUES.items():
            url = sqs.create_queue(QueueName=queue_name)["QueueUrl"]
            resources.queues[env_name] = url
            monkeypatch.setenv(env_name, url)
        boto3.client("dynamodb", region_name=REGION).create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield resources


@dataclass
class FakeLambdaContext:
    """The subset of ``LambdaContext`` that Powertools reads."""

    function_name: str = "case-insights-test"
    function_version: str = "$LATEST"
    memory_limit_in_mb: int = 512
    invoked_function_arn: str = f"arn:aws:lambda:{REGION}:{MANAGEMENT_ACCOUNT_ID}:function:case-insights-test"
    aws_request_id: str = "11111111-2222-3333-4444-555555555555"
    log_group_name: str = "/aws/lambda/case-insights-test"
    log_stream_name: str = "stream"
    remaining_ms: int = 60_000

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining_ms


@pytest.fixture
def lambda_context() -> FakeLambdaContext:
    return FakeLambdaContext()


@pytest.fixture
def sqs_event() -> Callable[..., dict[str, Any]]:
    """Build an SQS event. Each body is JSON-encoded unless it is already a string."""

    def build(*bodies: Any) -> dict[str, Any]:
        records = []
        for index, body in enumerate(bodies):
            records.append(
                {
                    "messageId": f"message-{index}",
                    "receiptHandle": f"handle-{index}",
                    "body": body if isinstance(body, str) else json.dumps(body),
                    "attributes": {"ApproximateReceiveCount": "1"},
                    "messageAttributes": {},
                    "md5OfBody": "",
                    "eventSource": "aws:sqs",
                    "eventSourceARN": f"arn:aws:sqs:{REGION}:{MANAGEMENT_ACCOUNT_ID}:queue",
                    "awsRegion": REGION,
                }
            )
        return {"Records": records}

    return build


@pytest.fixture
def emitted_metrics(capsys: pytest.CaptureFixture[str]) -> Callable[[], dict[str, float]]:
    """Return a function that sums every EMF metric printed so far, by name."""

    def collect() -> dict[str, float]:
        totals: dict[str, float] = {}
        for line in capsys.readouterr().out.splitlines():
            try:
                document = json.loads(line)
            except ValueError:
                continue
            if not isinstance(document, dict) or "_aws" not in document:
                continue
            for directive in document["_aws"]["CloudWatchMetrics"]:
                for metric in directive["Metrics"]:
                    value = document[metric["Name"]]
                    values = value if isinstance(value, list) else [value]
                    totals[metric["Name"]] = totals.get(metric["Name"], 0.0) + sum(values)
        return totals

    return collect


def client_error(code: str, operation: str = "Operation", message: str = "error") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


@pytest.fixture
def make_client_error() -> Callable[..., ClientError]:
    return client_error


@pytest.fixture
def stub_client() -> Iterator[Callable[[str], Stubber]]:
    """Replace the cached ``common.aws.get_client(service)`` client with a stubbed one."""
    from common import aws

    stubbers: list[Stubber] = []

    def install(service: str) -> Stubber:
        client = boto3.client(service, region_name=REGION)
        stubber = Stubber(client)
        stubber.activate()
        aws._clients[(service, None)] = client
        stubbers.append(stubber)
        return stubber

    yield install
    for stubber in stubbers:
        stubber.deactivate()


class FakeSession:
    """Stands in for the assumed-role session; returns the stubbed Support client."""

    def __init__(self, support_client: Any) -> None:
        self.support_client = support_client
        self.regions: list[str | None] = []

    def client(self, service: str, region_name: str | None = None) -> Any:
        assert service == "support"
        self.regions.append(region_name)
        return self.support_client


@dataclass
class SupportStub:
    """A stubbed Support client and a record of the role assumptions made to reach it."""

    stubber: Stubber
    session: FakeSession
    assumed: list[tuple[str, str, str]] = field(default_factory=list)


@pytest.fixture
def support(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], SupportStub]:
    """Patch ``assume_role`` in a handler module so it calls the real one, then returns stubbed Support.

    The real ``common.aws.assume_role`` runs against moto STS (or a stubbed STS client), so role
    assumption failures still flow through the production code path.
    """
    from common import aws

    def install(module: Any) -> SupportStub:
        client = boto3.client("support", region_name=REGION)
        stubber = Stubber(client)
        stubber.activate()
        stub = SupportStub(stubber=stubber, session=FakeSession(client))

        def fake_assume_role(account_id: str, role_name: str, session_name: str, **kwargs: Any) -> FakeSession:
            aws.assume_role(account_id, role_name, session_name, **kwargs)
            stub.assumed.append((account_id, role_name, session_name))
            return stub.session

        monkeypatch.setattr(module, "assume_role", fake_assume_role)
        return stub

    return install


class FakeBedrockBody:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data


class FakeBedrock:
    """A Bedrock runtime client that returns queued responses and records requests."""

    def __init__(self) -> None:
        self.responses: list[str | Exception] = []
        self.requests: list[dict[str, Any]] = []

    def queue(self, *responses: str | Exception) -> "FakeBedrock":
        self.responses.extend(responses)
        return self

    def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
        self.requests.append({**kwargs, "body": json.loads(kwargs["body"])})
        if not self.responses:
            raise AssertionError("FakeBedrock received an unexpected call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        payload = {
            "content": [{"type": "text", "text": response}],
            "usage": {"input_tokens": 120, "output_tokens": 80},
            "stop_reason": "end_turn",
        }
        return {"body": io.BytesIO(json.dumps(payload).encode("utf-8"))}

    @property
    def prompts(self) -> list[list[dict[str, Any]]]:
        """The ``messages`` list of every request."""
        return [request["body"]["messages"] for request in self.requests]


@pytest.fixture
def fake_bedrock() -> FakeBedrock:
    """Install a fake Bedrock runtime client."""
    from common import bedrock as bedrock_module

    fake = FakeBedrock()
    bedrock_module.set_client(fake)
    return fake


def sentence_summary(length: int = 625) -> str:
    """Return plain prose of exactly ``length`` characters ending in a full stop."""
    base = (
        "The customer reported intermittent 504 errors from an Application Load Balancer in front of an "
        "Amazon ECS service after a scaling event. Investigation showed the target group health checks "
        "were timing out because new tasks took longer than the grace period to start. The impacted "
        "service was Elastic Load Balancing with Amazon ECS on AWS Fargate. Support advised raising the "
        "health check grace period and tuning the idle timeout to match the application. "
    )
    text = base
    while len(text) < length:
        text += base
    text = text[: length - 1].rstrip()
    while len(text) < length - 1:
        text += "x"
    return text + "."


@pytest.fixture
def make_summary() -> Callable[[int], str]:
    return sentence_summary
