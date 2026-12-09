"""Tests for scripts/reprocess-cases.py, against moto S3 and SQS."""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber
from moto import mock_aws
from script_loader import load_script

from common.records import PROCESSED_FIELDS, RAW_CASE_FIELDS

reprocess = load_script("reprocess-cases.py")

UNIQUE_ID = "test01"
RAW = "ci-test01-raw-123456789012-us-east-1"
PROCESSED = "ci-test01-processed-123456789012-us-east-1"
ACCOUNT_A = "111111111111"
ACCOUNT_B = "222222222222"


def processed(display_id: str, created: str, prompt_version: str = "0.9.0") -> dict[str, Any]:
    data = dict.fromkeys(PROCESSED_FIELDS)
    data.update(
        caseId=f"case-id-{display_id}",
        displayId=display_id,
        subject=f"Subject {display_id}",
        serviceCode="amazon-ec2",
        severityCode="low",
        timeCreated=created,
        Case_Retrieval_Date="2025-03-01T00:00:00Z",
        Prompt_Version=prompt_version,
    )
    return data


@dataclass
class Env:
    s3: Any
    sqs: Any
    resources: Any
    annotation_url: str

    def messages(self, queue_url: str) -> list[dict[str, Any]]:
        bodies: list[dict[str, Any]] = []
        while True:
            response = self.sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=0)
            if not response.get("Messages"):
                return bodies
            for message in response["Messages"]:
                bodies.append(json.loads(message["Body"]))
                self.sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])

    def raw_keys(self) -> set[str]:
        return {item["Key"] for item in self.s3.list_objects_v2(Bucket=RAW).get("Contents", [])}


@pytest.fixture
def env(fake_aws: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        sqs = boto3.client("sqs", region_name="us-east-1")
        for bucket in (RAW, PROCESSED):
            s3.create_bucket(Bucket=bucket)
        summary_url = sqs.create_queue(QueueName=f"CaseInsights-Summary-{UNIQUE_ID}")["QueueUrl"]
        annotation_url = sqs.create_queue(QueueName=f"CaseInsights-Annotation-{UNIQUE_ID}")["QueueUrl"]
        cases = {
            # Both raw objects present.
            (ACCOUNT_A, "1001"): (processed("1001", "2025-01-10T09:00:00Z", "1.0.0"), True, True),
            # Raw data.json expired, conversation still present.
            (ACCOUNT_A, "1002"): (processed("1002", "2025-02-10T09:00:00Z"), False, True),
            # Whole raw folder expired.
            (ACCOUNT_B, "2001"): (processed("2001", "2025-01-20T09:00:00Z"), False, False),
            # Outside the date range.
            (ACCOUNT_B, "2002"): (processed("2002", "2024-12-01T09:00:00Z"), True, True),
        }
        for (account, display_id), (record, has_data, has_annotation) in cases.items():
            prefix = f"account_number={account}/case_number={display_id}/"
            s3.put_object(Bucket=PROCESSED, Key=prefix + "data.json", Body=json.dumps(record).encode())
            if has_data:
                s3.put_object(Bucket=RAW, Key=prefix + "data.json", Body=b"{}")
            if has_annotation:
                s3.put_object(Bucket=RAW, Key=prefix + "annotation.json", Body=b"{}")
        s3.put_object(Bucket=PROCESSED, Key=f"account_number={ACCOUNT_B}/case_number=2003/data.json", Body=b"oops")
        resources = reprocess.Resources(RAW, PROCESSED, summary_url, UNIQUE_ID)
        monkeypatch.setattr(reprocess, "resolve_resources", lambda session, unique_id, stack_name: resources)
        yield Env(s3, sqs, resources, annotation_url)


ARGS = ["--unique-id", UNIQUE_ID, "--from", "2025-01-01", "--to", "2025-03-31"]


def test_dry_run_is_the_default_and_queues_nothing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    assert reprocess.main([*ARGS, "--run-id", "reprocess-x"]) == 0

    out = capsys.readouterr().out
    assert "Dry run: nothing was queued" in out
    assert "3 selected, 1 outside the date range" in out
    assert "1 malformed" in out
    assert "1 to the summary queue, 0 to the annotation queue (refetch), 2 skipped" in out
    assert f"{ACCOUNT_A}-1001-reprocess-x-a1" in out
    assert env.messages(env.resources.summary_queue_url) == []
    assert env.messages(env.annotation_url) == []


def test_yes_queues_summary_messages_that_start_step_function_accepts(env: Env) -> None:
    from start_step_function.app import execution_name, parse_summary_message

    assert reprocess.main([*ARGS, "--yes", "--run-id", "reprocess-20250401T000000Z"]) == 0

    (body,) = env.messages(env.resources.summary_queue_url)
    # Exactly the message Case Annotation sends, so the pipeline needs no special handling.
    assert body == {
        "accountId": ACCOUNT_A,
        "caseId": "case-id-1001",
        "displayId": "1001",
        "runId": "reprocess-20250401T000000Z",
        "attempt": 1,
    }
    parsed = parse_summary_message(body)
    assert parsed == body
    original = parse_summary_message({**body, "runId": "2025-03-01T00-00-00Z"})
    assert execution_name(parsed) != execution_name(original)
    assert execution_name(parsed) == reprocess.execution_name(ACCOUNT_A, "1001", "reprocess-20250401T000000Z")
    assert env.messages(env.annotation_url) == []


def test_refetch_missing_rebuilds_raw_data_and_uses_the_annotation_queue(env: Env) -> None:
    from case_annotation.app import parse_case_message
    from start_step_function.app import parse_summary_message

    assert reprocess.main([*ARGS, "--yes", "--refetch-missing", "--run-id", "rp1"]) == 0

    summary = sorted(env.messages(env.resources.summary_queue_url), key=lambda body: body["displayId"])
    assert [parse_summary_message(body)["displayId"] for body in summary] == ["1001", "1002"]
    (annotation,) = env.messages(env.annotation_url)
    assert parse_case_message(annotation) == {
        "accountId": ACCOUNT_B,
        "accountName": "",
        "caseId": "case-id-2001",
        "displayId": "2001",
        "runId": "rp1",
    }

    for account, display_id in ((ACCOUNT_A, "1002"), (ACCOUNT_B, "2001")):
        key = f"account_number={account}/case_number={display_id}/data.json"
        raw = json.loads(env.s3.get_object(Bucket=RAW, Key=key)["Body"].read())
        assert set(RAW_CASE_FIELDS) <= set(raw)
        assert raw["status"] == "resolved"
        assert raw["accountId"] == account
        assert raw["caseId"] == f"case-id-{display_id}"
        assert raw["Case_Retrieval_Date"] == "2025-03-01T00:00:00Z"
    # The existing raw data.json is left alone.
    existing = env.s3.get_object(Bucket=RAW, Key=f"account_number={ACCOUNT_A}/case_number=1001/data.json")
    assert existing["Body"].read() == b"{}"


def test_processed_records_are_not_deleted(env: Env) -> None:
    reprocess.main([*ARGS, "--yes", "--refetch-missing"])
    keys = {item["Key"] for item in env.s3.list_objects_v2(Bucket=PROCESSED)["Contents"]}
    assert len(keys) == 5


def test_max_cases_takes_the_oldest(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    reprocess.main([*ARGS, "--yes", "--refetch-missing", "--max-cases", "2", "--run-id", "rp2"])

    assert "1 over --max-cases" in capsys.readouterr().out
    assert [body["displayId"] for body in env.messages(env.resources.summary_queue_url)] == ["1001"]
    assert [body["displayId"] for body in env.messages(env.annotation_url)] == ["2001"]


def test_skip_prompt_version_and_account_filter(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    reprocess.main([*ARGS, "--yes", "--refetch-missing", "--skip-prompt-version", "1.0.0", "--account", ACCOUNT_A])

    assert "1 already on the requested prompt version" in capsys.readouterr().out
    assert [body["displayId"] for body in env.messages(env.resources.summary_queue_url)] == ["1002"]
    assert env.messages(env.annotation_url) == []


def test_each_run_gets_a_new_idempotency_key(env: Env) -> None:
    reprocess.main([*ARGS, "--yes"])
    reprocess.main([*ARGS, "--yes", "--run-id", "reprocess-second"])

    first, second = env.messages(env.resources.summary_queue_url)
    # Powertools idempotency keys on the whole body, and the execution name includes the run ID.
    assert json.dumps(first) != json.dumps(second)
    assert first["runId"].startswith("reprocess-") and second["runId"] == "reprocess-second"


def test_nothing_to_do_with_yes(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    assert reprocess.main(["--unique-id", UNIQUE_ID, "--from", "2030-01-01", "--to", "2030-01-02", "--yes"]) == 0
    assert "Nothing to reprocess." in capsys.readouterr().out


def test_refetch_needs_a_unique_id(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    resources = reprocess.Resources(RAW, PROCESSED, env.resources.summary_queue_url, None)
    monkeypatch.setattr(reprocess, "resolve_resources", lambda session, unique_id, stack_name: resources)
    with pytest.raises(SystemExit, match="unique-id"):
        reprocess.main(
            ["--stack-name", "custom", "--from", "2025-01-01", "--to", "2025-03-31", "--yes", "--refetch-missing"]
        )


def test_execution_name_matches_the_lambda() -> None:
    from start_step_function.app import execution_name

    for display_id in ("1234567890", "a" * 64, "id.with:odd/chars"):
        message = {"accountId": ACCOUNT_A, "displayId": display_id, "runId": "reprocess-20250101T000000Z", "attempt": 1}
        assert reprocess.execution_name(ACCOUNT_A, display_id, "reprocess-20250101T000000Z") == execution_name(message)


def test_new_run_id_format() -> None:
    assert reprocess.new_run_id(datetime(2025, 1, 31, 9, 15, tzinfo=UTC)) == "reprocess-20250131T091500Z"


def test_resolve_resources_from_stack_outputs(fake_aws: None) -> None:
    session = boto3.session.Session(region_name="us-east-1")
    cloudformation = session.client("cloudformation")
    stubber = Stubber(cloudformation)
    outputs = {"RawBucketName": RAW, "ProcessedBucketName": PROCESSED, "SummaryQueueUrl": "https://sqs/q"}
    stack = {"CreationTime": "2025-01-01T00:00:00Z", "StackStatus": "CREATE_COMPLETE"}
    stubber.add_response(
        "describe_stacks",
        {
            "Stacks": [
                {
                    "StackName": "CaseInsightsCoreStack-test01",
                    **stack,
                    "Outputs": [{"OutputKey": key, "OutputValue": value} for key, value in outputs.items()],
                }
            ]
        },
        {"StackName": "CaseInsightsCoreStack-test01"},
    )
    stubber.add_response("describe_stacks", {"Stacks": [{"StackName": "other", **stack}]}, {"StackName": "other"})

    class Session:
        def client(self, name: str) -> Any:
            return cloudformation

    with stubber:
        resolved = reprocess.resolve_resources(Session(), None, "CaseInsightsCoreStack-test01")
        assert resolved == reprocess.Resources(RAW, PROCESSED, "https://sqs/q", "test01")
        with pytest.raises(SystemExit, match="missing outputs"):
            reprocess.resolve_resources(Session(), None, "other")


@pytest.mark.parametrize(
    "argv",
    [
        ["--unique-id", UNIQUE_ID, "--from", "2025-02-01", "--to", "2025-01-31"],
        ["--unique-id", UNIQUE_ID, "--to", "2025-01-31"],
        [*ARGS, "--dry-run", "--yes"],
        [*ARGS, "--max-cases", "0"],
        [*ARGS, "--run-id", "has space"],
        [*ARGS, "--account", "abc"],
    ],
)
def test_invalid_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        reprocess.parse_args(argv)
    assert excinfo.value.code == 2


class FakeTerminal:
    def isatty(self) -> bool:
        return True


def test_brief_command_finds_the_stack_and_asks_before_queueing(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []
    monkeypatch.setattr(reprocess, "discover_core_stack", lambda cloudformation: "CaseInsightsCoreStack-test01")
    monkeypatch.setattr(
        reprocess, "resolve_resources", lambda session, unique_id, stack_name: seen.append(stack_name) or env.resources
    )
    monkeypatch.setattr(reprocess.sys, "stdin", FakeTerminal())
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "y")

    # The command exactly as the deployment guide gives it.
    assert reprocess.main(["--from", "2025-01-01", "--to", "2025-03-31"]) == 0

    assert seen == ["CaseInsightsCoreStack-test01"]
    assert prompts == ["Queue 1 cases for reprocessing (each makes 3+ Bedrock calls)? [y/N] "]
    assert len(env.messages(env.resources.summary_queue_url)) == 1


@pytest.mark.parametrize("answer", ["", "n", "no", "maybe"])
def test_declining_the_prompt_queues_nothing(env: Env, monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    monkeypatch.setattr(reprocess.sys, "stdin", FakeTerminal())
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    assert reprocess.main(ARGS) == 0
    assert env.messages(env.resources.summary_queue_url) == []


def test_dry_run_never_prompts(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reprocess.sys, "stdin", FakeTerminal())

    def no_prompt(prompt: str) -> str:
        raise AssertionError("prompted during --dry-run")

    monkeypatch.setattr("builtins.input", no_prompt)
    assert reprocess.main([*ARGS, "--dry-run"]) == 0
    assert env.messages(env.resources.summary_queue_url) == []


def _list_stacks_client(names: list[str]) -> tuple[Any, Stubber]:
    cloudformation = boto3.session.Session(region_name="us-east-1").client("cloudformation")
    stubber = Stubber(cloudformation)
    summaries = [
        {"StackName": name, "CreationTime": "2025-01-01T00:00:00Z", "StackStatus": "CREATE_COMPLETE"} for name in names
    ]
    stubber.add_response(
        "list_stacks",
        {"StackSummaries": summaries},
        {"StackStatusFilter": list(reprocess.ACTIVE_STACK_STATUSES)},
    )
    return cloudformation, stubber


def test_discover_core_stack_picks_the_only_core_stack(fake_aws: None) -> None:
    cloudformation, stubber = _list_stacks_client(
        ["CaseInsightsAnalyticsStack-test01", "CaseInsightsCoreStack-test01", "Other"]
    )
    with stubber:
        assert reprocess.discover_core_stack(cloudformation) == "CaseInsightsCoreStack-test01"


@pytest.mark.parametrize(
    ("names", "message"),
    [([], "Found 0"), (["CaseInsightsCoreStack-a01", "CaseInsightsCoreStack-b02"], "Found 2")],
)
def test_discover_core_stack_needs_exactly_one(fake_aws: None, names: list[str], message: str) -> None:
    cloudformation, stubber = _list_stacks_client(names)
    with stubber, pytest.raises(SystemExit, match=message):
        reprocess.discover_core_stack(cloudformation)
