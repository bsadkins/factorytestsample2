"""Tests for scripts/generate_csv_insights.py, against moto S3."""

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import boto3
import generate_csv_insights as export
import pandas as pd
import pytest
from botocore.stub import Stubber
from moto import mock_aws

from common.records import PROCESSED_FIELDS

BUCKET = "ci-test01-processed-123456789012-us-east-1"
ACCOUNT_A = "111111111111"
ACCOUNT_B = "222222222222"


def record(display_id: str, created: str, *, service: str, rca: str, lifecycle: str, **extra: Any) -> dict[str, Any]:
    data = dict.fromkeys(PROCESSED_FIELDS)
    data.update(
        caseId=f"case-{display_id}",
        displayId=display_id,
        subject=f"Subject {display_id}",
        serviceCode=service,
        timeCreated=created,
        RCA_Category=rca,
        Lifecycle_Category=lifecycle,
        Prompt_Version="1.0.0",
    )
    data.update(extra)
    return data


@pytest.fixture
def s3(fake_aws: None) -> Iterator[Any]:
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        rows = {
            f"account_number={ACCOUNT_A}/case_number=1001/data.json": record(
                "1001", "2025-01-15T10:00:00.000Z", service="amazon-ec2", rca="Throttling", lifecycle="Monitoring"
            ),
            f"account_number={ACCOUNT_A}/case_number=1002/data.json": record(
                "1002", "2025-03-31T23:59:00Z", service="amazon-ec2", rca="ICE Error", lifecycle="Architecture"
            ),
            f"account_number={ACCOUNT_B}/case_number=2001/data.json": record(
                "2001",
                "2024-12-31T08:00:00Z",
                service="amazon-s3",
                rca="Throttling",
                lifecycle="Monitoring",
                subject="=HYPERLINK('http://example.com')",
            ),
        }
        for key, body in rows.items():
            client.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(body).encode())
        client.put_object(Bucket=BUCKET, Key=f"account_number={ACCOUNT_B}/case_number=2002/data.json", Body=b"{bad")
        client.put_object(Bucket=BUCKET, Key=f"account_number={ACCOUNT_B}/case_number=2003/data.json", Body=b"[1, 2]")
        client.put_object(Bucket=BUCKET, Key="account_number=bad/case_number=1/data.json", Body=b"{}")
        client.put_object(Bucket=BUCKET, Key="athena/notes.txt", Body=b"ignored")
        yield client


def read_csv(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, encoding="utf-8-sig", keep_default_na=False)


def test_exports_every_valid_record_in_schema_order(
    s3: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "out" / "cases.csv"

    assert export.main(["--bucket", BUCKET, "--output", str(output)]) == 0

    frame = read_csv(output)
    assert list(frame.columns) == [*PROCESSED_FIELDS, "account_number", "case_number"]
    assert list(frame["displayId"]) == ["2001", "1001", "1002"]
    assert list(frame["account_number"]) == [ACCOUNT_B, ACCOUNT_A, ACCOUNT_A]
    assert frame.loc[0, "subject"] == "'=HYPERLINK('http://example.com')"
    assert "Exported 3 cases (0 outside the date range, 3 skipped)" in capsys.readouterr().out


def test_date_and_account_filters(s3: Any, tmp_path: Path) -> None:
    output = tmp_path / "filtered.csv"

    export.main(
        [
            "--bucket",
            BUCKET,
            "--from",
            "2025-01-01",
            "--to",
            "2025-03-31",
            "--account",
            ACCOUNT_A,
            "--output",
            str(output),
        ]
    )

    assert list(read_csv(output)["displayId"]) == ["1001", "1002"]

    export.main(["--bucket", BUCKET, "--to", "2025-01-15", "--output", str(output), "--no-sanitise"])
    frame = read_csv(output)
    assert list(frame["displayId"]) == ["2001", "1001"]
    assert frame.loc[0, "subject"].startswith("=HYPERLINK")


def test_summary_csvs(s3: Any, tmp_path: Path) -> None:
    output = tmp_path / "cases.csv"
    export.main(["--bucket", BUCKET, "--output", str(output), "--summary-csvs"])

    rca = read_csv(tmp_path / "cases_rca_summary.csv")
    assert rca.to_dict("records")[0] == {"RCA_Category": "Throttling", "cases": "2", "percentage": "66.7"}
    lifecycle = read_csv(tmp_path / "cases_lifecycle_summary.csv")
    assert set(lifecycle["Lifecycle_Category"]) == {"Monitoring", "Architecture"}
    service = read_csv(tmp_path / "cases_service_summary.csv").to_dict("records")
    assert service[0] == {
        "serviceCode": "amazon-ec2",
        "cases": "2",
        "percentage": "66.7",
        "top_rca_category": "Throttling",
        "top_lifecycle_category": "Monitoring",
    }
    assert service[1]["serviceCode"] == "amazon-s3"


def test_no_matches_writes_header_only(s3: Any, tmp_path: Path) -> None:
    output = tmp_path / "empty.csv"
    export.main(["--bucket", BUCKET, "--from", "2030-01-01", "--output", str(output), "--summary-csvs"])

    assert output.read_text(encoding="utf-8-sig").strip() == ",".join(
        [*PROCESSED_FIELDS, "account_number", "case_number"]
    )
    assert read_csv(tmp_path / "empty_service_summary.csv").empty


def test_default_output_path(s3: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    export.main(["--bucket", BUCKET])
    (written,) = (tmp_path / "output").glob("case_insights_*.csv")
    assert written.name == f"case_insights_{datetime.now(UTC).date().isoformat()}.csv"


def test_listing_paginates() -> None:
    class Paginator:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.calls.append(kwargs)
            return [
                {"Contents": [{"Key": f"{kwargs['Prefix']}case_number=1/data.json"}]},
                {"Contents": [{"Key": f"{kwargs['Prefix']}case_number=2/data.json"}, {"Key": "x/annotation.json"}]},
                {},
            ]

    paginator = Paginator()

    class Client:
        def get_paginator(self, name: str) -> Paginator:
            assert name == "list_objects_v2"
            return paginator

    keys = list(export.iter_data_keys(Client(), BUCKET, [ACCOUNT_A, ACCOUNT_B]))
    assert len(keys) == 4
    assert [call["Prefix"] for call in paginator.calls] == [
        f"account_number={ACCOUNT_A}/",
        f"account_number={ACCOUNT_B}/",
    ]


def test_resolves_the_bucket_from_stack_outputs(fake_aws: None) -> None:
    session = boto3.session.Session(region_name="us-east-1")
    cloudformation = session.client("cloudformation")
    stubber = Stubber(cloudformation)
    stubber.add_response(
        "describe_stacks",
        {
            "Stacks": [
                {
                    "StackName": "CaseInsightsCoreStack-test01",
                    "CreationTime": "2025-01-01T00:00:00Z",
                    "StackStatus": "CREATE_COMPLETE",
                    "Outputs": [{"OutputKey": "ProcessedBucketName", "OutputValue": BUCKET}],
                }
            ]
        },
        {"StackName": "CaseInsightsCoreStack-test01"},
    )
    stubber.add_response(
        "describe_stacks",
        {"Stacks": [{"StackName": "x", "CreationTime": "2025-01-01T00:00:00Z", "StackStatus": "CREATE_COMPLETE"}]},
    )

    class Session:
        def client(self, name: str) -> Any:
            return cloudformation

    with stubber:
        assert export.resolve_processed_bucket(Session(), "CaseInsightsCoreStack-test01") == BUCKET  # type: ignore[arg-type]
        with pytest.raises(SystemExit, match="ProcessedBucketName"):
            export.resolve_processed_bucket(Session(), "x")  # type: ignore[arg-type]


def test_fallback_fields_match_the_shared_definition(tmp_path: Path) -> None:
    assert export.processed_fields() == PROCESSED_FIELDS
    assert export.FALLBACK_FIELDS == PROCESSED_FIELDS
    assert export.processed_fields(tmp_path / "missing.json") == PROCESSED_FIELDS


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--bucket", BUCKET, "--from", "2025-02-01", "--to", "2025-01-01"],
        ["--bucket", BUCKET, "--from", "31/01/2025"],
        ["--bucket", BUCKET, "--account", "12345"],
        ["--unique-id", "Bad_ID"],
    ],
)
def test_invalid_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        export.parse_args(argv)
    assert excinfo.value.code == 2


def test_date_range_helper() -> None:
    assert export.in_date_range("2025-01-01T00:00:00Z", date(2025, 1, 1), date(2025, 1, 1))
    assert export.in_date_range("2025-01-01T23:59:59.999Z", None, date(2025, 1, 1))
    assert not export.in_date_range("2025-01-02T00:00:00Z", None, date(2025, 1, 1))
    assert not export.in_date_range("not a date", date(2025, 1, 1), None)
    assert export.in_date_range(None, None, None)
    assert export.parse_timestamp("2025-01-01T00:00:00") is not None
