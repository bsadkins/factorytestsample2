#!/usr/bin/env python3
"""Export processed Case Insights records to CSV for Excel or Power BI users without Athena.

Reads every ``account_number=<id>/case_number=<displayId>/data.json`` object in the processed
bucket, applies optional date and account filters, and writes one row per case. Columns follow
``src/lambda/common/processed_record_fields.json`` (the same order as the Glue table), followed by
the ``account_number`` and ``case_number`` partition values.

Examples::

    python3 scripts/generate_csv_insights.py --unique-id prod01 --region us-east-1
    python3 scripts/generate_csv_insights.py --bucket <processed-bucket> --from 2025-01-01 --to 2025-03-31 \\
        --account 111122223333 --output output/q1.csv --summary-csvs

Required permissions: ``cloudformation:DescribeStacks`` (only when resolving the bucket from the
stack), ``s3:ListBucket`` and ``s3:GetObject`` on the processed bucket, and ``kms:Decrypt`` on the
solution key.
"""

import argparse
import json
import logging
import re
import sys
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import boto3
import pandas as pd

LOGGER = logging.getLogger("generate_csv_insights")

CASE_KEY_PATTERN = re.compile(r"^account_number=(?P<account>\d{12})/case_number=(?P<case>[^/]+)/data\.json$")
ACCOUNT_ID = re.compile(r"^\d{12}$")
UNIQUE_ID = re.compile(r"^[a-z0-9]{3,12}$")
FIELDS_FILE = Path(__file__).resolve().parent.parent / "src" / "lambda" / "common" / "processed_record_fields.json"
# Used only when the script is copied out of the repository; test_script_csv_insights checks it matches.
FALLBACK_FIELDS: tuple[str, ...] = (
    "caseId",
    "displayId",
    "subject",
    "serviceCode",
    "categoryCode",
    "severityCode",
    "submittedBy",
    "timeCreated",
    "Case_Retrieval_Date",
    "Case_Summary",
    "RCA_Category",
    "RCA_Reason",
    "RCA_Retrieval_Date",
    "Lifecycle_Category",
    "Lifecycle_Reason",
    "Lifecycle_Retrieval_Date",
    "Model_Id",
    "Prompt_Version",
)
PARTITION_COLUMNS = ("account_number", "case_number")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
DEFAULT_WORKERS = 16


@dataclass
class ExportResult:
    """Records read and objects skipped during an export."""

    records: list[dict[str, Any]] = field(default_factory=list)
    skipped: int = 0
    filtered: int = 0


def processed_fields(path: Path = FIELDS_FILE) -> tuple[str, ...]:
    """Return the processed record field order from the shared JSON file (or the built-in copy)."""
    try:
        fields = json.loads(path.read_text(encoding="utf-8"))["fields"]
    except (OSError, KeyError, json.JSONDecodeError):
        return FALLBACK_FIELDS
    return tuple(str(name) for name in fields)


def parse_date(value: str) -> date:
    """Parse a ``YYYY-MM-DD`` command-line date."""
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a date as YYYY-MM-DD, got {value!r}") from exc


def parse_account(value: str) -> str:
    """Validate a 12-digit AWS account ID."""
    if not ACCOUNT_ID.match(value):
        raise argparse.ArgumentTypeError(f"expected a 12-digit account ID, got {value!r}")
    return value


def parse_unique_id(value: str) -> str:
    """Validate a ``uniqueId`` (3-12 lower-case letters or digits, as in config/schema.json)."""
    if not UNIQUE_ID.match(value):
        raise argparse.ArgumentTypeError(f"expected 3-12 lower-case letters or digits, got {value!r}")
    return value


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO 8601 timestamp such as ``2025-01-31T09:15:00.123Z``; returns ``None`` if invalid."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def in_date_range(value: Any, start: date | None, end: date | None) -> bool:
    """Return ``True`` if timestamp ``value`` falls on or between the ``start`` and ``end`` dates (UTC)."""
    if start is None and end is None:
        return True
    moment = parse_timestamp(value)
    if moment is None:
        return False
    if start is not None and moment < datetime.combine(start, time.min, tzinfo=UTC):
        return False
    return not (end is not None and moment > datetime.combine(end, time.max, tzinfo=UTC))


def resolve_processed_bucket(session: boto3.session.Session, stack_name: str) -> str:
    """Return the ``ProcessedBucketName`` output of the core stack."""
    stacks = session.client("cloudformation").describe_stacks(StackName=stack_name)["Stacks"]
    for output in stacks[0].get("Outputs", []) if stacks else []:
        if output.get("OutputKey") == "ProcessedBucketName":
            return str(output["OutputValue"])
    raise SystemExit(f"Stack {stack_name} has no ProcessedBucketName output")


def iter_data_keys(s3: Any, bucket: str, accounts: Sequence[str]) -> Iterator[str]:
    """Yield every processed ``data.json`` key, listing one account prefix at a time when filtered."""
    paginator = s3.get_paginator("list_objects_v2")
    for prefix in [f"account_number={account}/" for account in accounts] or [""]:
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                key = str(item["Key"])
                if key.endswith("/data.json") or key == "data.json":
                    yield key


def load_record(s3: Any, bucket: str, key: str) -> dict[str, Any] | None:
    """Read one processed record. Returns ``None`` (after a warning) for malformed objects."""
    match = CASE_KEY_PATTERN.match(key)
    if not match:
        LOGGER.warning("Skipping %s: key does not match account_number=<id>/case_number=<id>/data.json", key)
        return None
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        record = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        LOGGER.warning("Skipping %s: not valid JSON (%s)", key, exc)
        return None
    if not isinstance(record, dict):
        LOGGER.warning("Skipping %s: expected a JSON object", key)
        return None
    record["account_number"] = match["account"]
    record["case_number"] = match["case"]
    return record


def collect_records(
    s3: Any,
    bucket: str,
    *,
    accounts: Sequence[str] = (),
    start: date | None = None,
    end: date | None = None,
    workers: int = DEFAULT_WORKERS,
) -> ExportResult:
    """Read and filter every processed record in ``bucket``."""
    result = ExportResult()
    keys = list(iter_data_keys(s3, bucket, accounts))
    LOGGER.info("Found %d processed objects in %s", len(keys), bucket)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for record in pool.map(lambda key: load_record(s3, bucket, key), keys):
            if record is None:
                result.skipped += 1
            elif in_date_range(record.get("timeCreated"), start, end):
                result.records.append(record)
            else:
                result.filtered += 1
    return result


def sanitise_cell(value: Any) -> Any:
    """Neutralise spreadsheet formulas (CSV injection) by prefixing risky text with an apostrophe."""
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def build_frame(records: Iterable[dict[str, Any]], fields: Sequence[str], *, sanitise: bool = True) -> pd.DataFrame:
    """Return a data frame with the processed columns in schema order, sorted by creation time."""
    columns = [*fields, *PARTITION_COLUMNS]
    frame = pd.DataFrame([{column: record.get(column) for column in columns} for record in records], columns=columns)
    if not frame.empty:
        frame = frame.sort_values(["timeCreated", "account_number", "case_number"], na_position="last", kind="stable")
        frame = frame.reset_index(drop=True)
        if sanitise:
            frame = frame.map(sanitise_cell)
    return frame


def distribution(frame: pd.DataFrame, column: str) -> pd.DataFrame:
    """Return case counts and percentages for each value of ``column``."""
    values = frame[column].fillna("Unknown") if column in frame else pd.Series(dtype="object")
    counts = values.value_counts().rename_axis(column).reset_index(name="cases")
    total = int(counts["cases"].sum()) if not counts.empty else 0
    counts["percentage"] = (counts["cases"] * 100 / total).round(1) if total else 0.0
    return counts


def service_summary(frame: pd.DataFrame) -> pd.DataFrame:
    """Return cases per service with the most common RCA and lifecycle category for each."""
    columns = ["serviceCode", "cases", "percentage", "top_rca_category", "top_lifecycle_category"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    data = frame.assign(
        serviceCode=frame["serviceCode"].fillna("Unknown"),
        RCA_Category=frame["RCA_Category"].fillna("Unknown"),
        Lifecycle_Category=frame["Lifecycle_Category"].fillna("Unknown"),
    )
    rows = []
    for service, group in data.groupby("serviceCode", sort=False):
        rows.append(
            {
                "serviceCode": service,
                "cases": len(group),
                "percentage": round(len(group) * 100 / len(data), 1),
                "top_rca_category": group["RCA_Category"].value_counts().index[0],
                "top_lifecycle_category": group["Lifecycle_Category"].value_counts().index[0],
            }
        )
    summary = pd.DataFrame(rows, columns=columns)
    return summary.sort_values(["cases", "serviceCode"], ascending=[False, True]).reset_index(drop=True)


def summary_paths(output: Path) -> dict[str, Path]:
    """Return the paths of the aggregate CSVs written next to ``output``."""
    stem = output.with_suffix("")
    return {
        "rca": Path(f"{stem}_rca_summary.csv"),
        "lifecycle": Path(f"{stem}_lifecycle_summary.csv"),
        "service": Path(f"{stem}_service_summary.csv"),
    }


def write_csvs(frame: pd.DataFrame, output: Path, *, summaries: bool, encoding: str) -> list[Path]:
    """Write the main CSV (and optionally the aggregates); returns the paths written."""
    output.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(output, index=False, encoding=encoding)
    written = [output]
    if summaries:
        paths = summary_paths(output)
        distribution(frame, "RCA_Category").to_csv(paths["rca"], index=False, encoding=encoding)
        distribution(frame, "Lifecycle_Category").to_csv(paths["lifecycle"], index=False, encoding=encoding)
        service_summary(frame).to_csv(paths["service"], index=False, encoding=encoding)
        written.extend(paths.values())
    return written


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line options."""
    parser = argparse.ArgumentParser(
        description="Export processed Case Insights records to CSV (no Athena needed).",
        epilog="Give --bucket, or --unique-id/--stack-name to read ProcessedBucketName from the core stack outputs.",
    )
    source = parser.add_argument_group("source")
    source.add_argument("--bucket", help="processed bucket name")
    source.add_argument("--unique-id", type=parse_unique_id, help="uniqueId of the deployment")
    source.add_argument("--stack-name", help="core stack name (default CaseInsightsCoreStack-<unique-id>)")
    parser.add_argument("--region", help="AWS Region (default: from the AWS configuration)")
    parser.add_argument("--profile", help="AWS named profile")
    parser.add_argument(
        "--from", dest="start", type=parse_date, metavar="YYYY-MM-DD", help="earliest case creation date (UTC)"
    )
    parser.add_argument(
        "--to", dest="end", type=parse_date, metavar="YYYY-MM-DD", help="latest case creation date, inclusive (UTC)"
    )
    parser.add_argument(
        "--account", action="append", type=parse_account, default=[], help="only this account ID (repeatable)"
    )
    parser.add_argument("--output", type=Path, help="CSV path (default output/case_insights_<today>.csv)")
    parser.add_argument(
        "--summary-csvs", action="store_true", help="also write RCA, lifecycle and service aggregate CSVs"
    )
    parser.add_argument(
        "--no-sanitise",
        dest="sanitise",
        action="store_false",
        help="do not prefix cells starting with = + - @ (spreadsheet formula protection)",
    )
    parser.add_argument("--encoding", default="utf-8-sig", help="CSV encoding (default %(default)s, Excel friendly)")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel S3 reads (default %(default)s)")
    parser.add_argument("--verbose", action="store_true", help="log progress to stderr")
    args = parser.parse_args(argv)
    if not args.bucket and not args.unique_id and not args.stack_name:
        parser.error("give --bucket, --unique-id or --stack-name")
    if args.start and args.end and args.start > args.end:
        parser.error("--from must be on or before --to")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Returns the process exit code."""
    args = parse_args(argv)
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(message)s"
    )
    session = boto3.session.Session(profile_name=args.profile, region_name=args.region)
    bucket = args.bucket or resolve_processed_bucket(
        session, args.stack_name or f"CaseInsightsCoreStack-{args.unique_id}"
    )
    s3 = session.client("s3")
    result = collect_records(
        s3, bucket, accounts=sorted(set(args.account)), start=args.start, end=args.end, workers=args.workers
    )
    output = args.output or Path("output") / f"case_insights_{datetime.now(UTC).date().isoformat()}.csv"
    frame = build_frame(result.records, processed_fields(), sanitise=args.sanitise)
    written = write_csvs(frame, output, summaries=args.summary_csvs, encoding=args.encoding)
    if result.skipped:
        LOGGER.warning("Skipped %d malformed objects", result.skipped)
    if frame.empty:
        LOGGER.warning("No records matched; wrote a header-only CSV")
    print(f"Exported {len(frame)} cases ({result.filtered} outside the date range, {result.skipped} skipped)")
    for path in written:
        print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
