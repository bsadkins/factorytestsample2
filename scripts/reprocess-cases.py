#!/usr/bin/env python3
"""Opt-in reprocessing of historical cases, for example after a prompt template change.

The pipeline never re-invokes Bedrock for a case that is already in the processed bucket: that
check lives only in Case Retrieval. This script bypasses it by queueing selected cases straight
to the summary queue, in the same message format Case Annotation sends, so they run through
CaseSummary, RCAAnalysis, LifecycleAnalysis and UpdateCaseMetadata again with the deployed
templates and model.

How duplicates are avoided:

* Start Step Function names each execution ``<accountId>-<displayId>-<runId>-a<attempt>`` and
  Powertools idempotency keys on the whole message body. Every invocation of this script uses a
  fresh ``runId`` (``reprocess-<UTC timestamp>``), so both checks treat the messages as new work,
  while a message delivered twice within the same reprocess run is still de-duplicated.
* The processed record is not deleted. UpdateCaseMetadata overwrites it with a single PutObject
  when the new analysis completes, so Athena keeps returning the previous record until then and
  the processed bucket's versioning keeps the old version. If the new analysis fails, the old
  record stays and the case goes to the failed-cases DLQ as usual.

Selection uses the case creation date (``timeCreated``, UTC), which is present on every
processed record, and can be narrowed by account, by ``--skip-prompt-version`` (skip records
already produced by the given prompt version, which makes reruns resumable) and ``--max-cases``.

The analysis reads ``data.json`` and ``annotation.json`` from the raw bucket, which expire after
``rawRetentionDays``. Cases whose raw objects have expired are skipped unless
``--refetch-missing`` is given: the script then rebuilds the raw ``data.json`` from the processed
record and queues the case to the annotation queue, so the conversation is fetched again from the
member account (the Support API keeps case history for 12 months).

The script reports what it would do and then asks for confirmation on the terminal. ``--yes``
skips the question; ``--dry-run``, or running without a terminal, only reports. Without
``--unique-id`` or ``--stack-name`` it uses the only ``CaseInsightsCoreStack-*`` stack in the Region.

Required permissions: ``cloudformation:DescribeStacks`` (and ``cloudformation:ListStacks`` without
``--unique-id``/``--stack-name``), ``s3:ListBucket``/``s3:GetObject`` on the processed bucket,
``s3:ListBucket``/``s3:GetObject`` (and ``s3:PutObject`` with ``--refetch-missing``) on the raw
bucket (without ``s3:ListBucket`` S3 reports an expired object as 403 instead of 404),
``sqs:SendMessage`` on the summary queue (and ``sqs:GetQueueUrl``/``sqs:SendMessage`` on the
annotation queue with ``--refetch-missing``), and ``kms:Decrypt``/``kms:GenerateDataKey`` on the
solution key.
"""

import argparse
import json
import logging
import re
import sys
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any

import boto3
from botocore.exceptions import ClientError

LOGGER = logging.getLogger("reprocess_cases")

CASE_KEY_PATTERN = re.compile(r"^account_number=(?P<account>\d{12})/case_number=(?P<case>[^/]+)/data\.json$")
ACCOUNT_ID = re.compile(r"^\d{12}$")
UNIQUE_ID = re.compile(r"^[a-z0-9]{3,12}$")
RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
CORE_STACK_PREFIX = "CaseInsightsCoreStack-"
ACTIVE_STACK_STATUSES = (
    "CREATE_COMPLETE",
    "UPDATE_COMPLETE",
    "UPDATE_ROLLBACK_COMPLETE",
    "IMPORT_COMPLETE",
    "IMPORT_ROLLBACK_COMPLETE",
)
INVALID_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
MAX_EXECUTION_NAME = 80
SQS_BATCH = 10
DEFAULT_WORKERS = 16
RAW_CASE_FIELDS = (
    "caseId",
    "displayId",
    "subject",
    "serviceCode",
    "categoryCode",
    "severityCode",
    "submittedBy",
    "timeCreated",
)

ACTION_SUMMARY = "summary-queue"
ACTION_ANNOTATION = "annotation-queue"
ACTION_SKIP = "skip-raw-missing"


@dataclass(frozen=True)
class Resources:
    """Deployed resources the script needs."""

    raw_bucket: str
    processed_bucket: str
    summary_queue_url: str
    unique_id: str | None


@dataclass
class Candidate:
    """A processed case selected for reprocessing."""

    account_id: str
    display_id: str
    record: dict[str, Any]
    has_raw_data: bool = True
    has_annotation: bool = True

    def action(self, refetch: bool) -> str:
        """Return where the case will be queued, given which raw objects still exist.

        Without ``--refetch-missing`` a case is skipped unless both raw objects exist. With it, a
        missing ``data.json`` is rebuilt, and a missing conversation is fetched again through the
        annotation queue.
        """
        if self.has_raw_data and self.has_annotation:
            return ACTION_SUMMARY
        if not refetch:
            return ACTION_SKIP
        return ACTION_SUMMARY if self.has_annotation else ACTION_ANNOTATION


@dataclass
class Selection:
    """Result of scanning the processed bucket."""

    candidates: list[Candidate] = field(default_factory=list)
    scanned: int = 0
    malformed: int = 0
    out_of_range: int = 0
    same_prompt_version: int = 0
    over_limit: int = 0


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


def parse_run_id(value: str) -> str:
    """Validate a run ID override."""
    if not RUN_ID.match(value):
        raise argparse.ArgumentTypeError("run ID must be 1-40 characters of A-Z, a-z, 0-9, _ or -")
    return value


def parse_positive(value: str) -> int:
    """Parse a positive integer."""
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}") from exc
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return number


def new_run_id(now: datetime | None = None) -> str:
    """Return a run ID unique to this invocation, for example ``reprocess-20250131T091500Z``."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return f"reprocess-{moment.strftime('%Y%m%dT%H%M%SZ')}"


def execution_name(account_id: str, display_id: str, run_id: str, attempt: int = 1) -> str:
    """Mirror ``start_step_function.app.execution_name`` (checked by the unit tests)."""
    raw = f"{account_id}-{display_id}-{run_id}-a{attempt}"
    return INVALID_NAME_CHARS.sub("-", raw)[:MAX_EXECUTION_NAME]


def summary_message(account_id: str, case_id: str, display_id: str, run_id: str) -> dict[str, Any]:
    """Return a summary queue message, identical in shape to the one Case Annotation sends."""
    return {"accountId": account_id, "caseId": case_id, "displayId": display_id, "runId": run_id, "attempt": 1}


def annotation_message(account_id: str, case_id: str, display_id: str, run_id: str) -> dict[str, Any]:
    """Return an annotation queue message, identical in shape to the one Case Retrieval sends."""
    return {"accountId": account_id, "accountName": "", "caseId": case_id, "displayId": display_id, "runId": run_id}


def rebuilt_raw_case(record: dict[str, Any], account_id: str, run_id: str) -> dict[str, Any]:
    """Rebuild a raw ``data.json`` from a processed record (used with ``--refetch-missing``)."""
    raw: dict[str, Any] = {name: record.get(name) for name in RAW_CASE_FIELDS}
    raw.update(
        {
            "status": "resolved",
            "accountId": account_id,
            "accountName": "",
            "runId": run_id,
            "Case_Retrieval_Date": record.get("Case_Retrieval_Date"),
        }
    )
    return raw


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO 8601 timestamp such as ``2025-01-31T09:15:00.123Z``; returns ``None`` if invalid."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def in_date_range(value: Any, start: date, end: date) -> bool:
    """Return ``True`` if ``value`` falls on or between ``start`` and ``end`` (inclusive, UTC)."""
    moment = parse_timestamp(value)
    if moment is None:
        return False
    return datetime.combine(start, time.min, tzinfo=UTC) <= moment <= datetime.combine(end, time.max, tzinfo=UTC)


def stack_outputs(session: boto3.session.Session, stack_name: str) -> dict[str, str]:
    """Return the outputs of ``stack_name`` as a dictionary."""
    stacks = session.client("cloudformation").describe_stacks(StackName=stack_name)["Stacks"]
    outputs = stacks[0].get("Outputs", []) if stacks else []
    return {str(item["OutputKey"]): str(item["OutputValue"]) for item in outputs}


def resolve_resources(session: boto3.session.Session, unique_id: str | None, stack_name: str | None) -> Resources:
    """Resolve buckets and queues from the core stack outputs."""
    name = stack_name or f"{CORE_STACK_PREFIX}{unique_id}"
    outputs = stack_outputs(session, name)
    missing = [key for key in ("RawBucketName", "ProcessedBucketName", "SummaryQueueUrl") if key not in outputs]
    if missing:
        raise SystemExit(f"Stack {name} is missing outputs: {', '.join(missing)}")
    if unique_id is None and name.startswith(CORE_STACK_PREFIX):
        unique_id = name[len(CORE_STACK_PREFIX) :]
    return Resources(outputs["RawBucketName"], outputs["ProcessedBucketName"], outputs["SummaryQueueUrl"], unique_id)


def iter_processed_keys(s3: Any, bucket: str, accounts: Sequence[str]) -> Iterator[str]:
    """Yield every processed ``data.json`` key, one account prefix at a time when filtered."""
    paginator = s3.get_paginator("list_objects_v2")
    for prefix in [f"account_number={account}/" for account in accounts] or [""]:
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                if str(item["Key"]).endswith("/data.json"):
                    yield str(item["Key"])


def load_candidate(s3: Any, bucket: str, key: str) -> Candidate | None:
    """Read one processed record; returns ``None`` (after a warning) if it is malformed."""
    match = CASE_KEY_PATTERN.match(key)
    if not match:
        LOGGER.warning("Skipping %s: unexpected key layout", key)
        return None
    try:
        record = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        LOGGER.warning("Skipping %s: not valid JSON (%s)", key, exc)
        return None
    if not isinstance(record, dict) or not record.get("caseId"):
        LOGGER.warning("Skipping %s: not a processed record with a caseId", key)
        return None
    return Candidate(match["account"], match["case"], record)


def object_exists(s3: Any, bucket: str, key: str) -> bool:
    """Return ``True`` if ``key`` exists in ``bucket``."""
    try:
        s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise
    return True


def select_cases(
    s3: Any,
    resources: Resources,
    *,
    start: date,
    end: date,
    accounts: Sequence[str] = (),
    skip_prompt_version: str | None = None,
    max_cases: int | None = None,
    workers: int = DEFAULT_WORKERS,
) -> Selection:
    """Find processed cases created between ``start`` and ``end`` and check their raw objects."""
    selection = Selection()
    keys = list(iter_processed_keys(s3, resources.processed_bucket, accounts))
    selection.scanned = len(keys)
    matched: list[Candidate] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for candidate in pool.map(lambda key: load_candidate(s3, resources.processed_bucket, key), keys):
            if candidate is None:
                selection.malformed += 1
            elif not in_date_range(candidate.record.get("timeCreated"), start, end):
                selection.out_of_range += 1
            elif skip_prompt_version is not None and candidate.record.get("Prompt_Version") == skip_prompt_version:
                selection.same_prompt_version += 1
            else:
                matched.append(candidate)
    matched.sort(key=lambda item: (str(item.record.get("timeCreated")), item.account_id, item.display_id))
    if max_cases is not None and len(matched) > max_cases:
        selection.over_limit = len(matched) - max_cases
        matched = matched[:max_cases]

    def check_raw(candidate: Candidate) -> Candidate:
        prefix = f"account_number={candidate.account_id}/case_number={candidate.display_id}/"
        candidate.has_raw_data = object_exists(s3, resources.raw_bucket, prefix + "data.json")
        candidate.has_annotation = object_exists(s3, resources.raw_bucket, prefix + "annotation.json")
        return candidate

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        selection.candidates = list(pool.map(check_raw, matched))
    return selection


def send_batch(sqs: Any, queue_url: str, bodies: Sequence[dict[str, Any]], *, max_retries: int = 3) -> int:
    """Send messages ten at a time, retrying failed entries. Returns the number sent."""
    sent = 0
    for start in range(0, len(bodies), SQS_BATCH):
        entries = [
            {"Id": str(index), "MessageBody": json.dumps(body)}
            for index, body in enumerate(bodies[start : start + SQS_BATCH])
        ]
        for _ in range(max_retries):
            response = sqs.send_message_batch(QueueUrl=queue_url, Entries=entries)
            sent += len(response.get("Successful", []))
            failed = {item["Id"] for item in response.get("Failed", [])}
            entries = [entry for entry in entries if entry["Id"] in failed]
            if not entries:
                break
        if entries:
            raise RuntimeError(f"{len(entries)} messages could not be sent to {queue_url}")
    return sent


def annotation_queue_url(sqs: Any, unique_id: str | None) -> str:
    """Return the URL of ``CaseInsights-Annotation-<uniqueId>``."""
    if not unique_id:
        raise SystemExit("--refetch-missing needs --unique-id (or a CaseInsightsCoreStack-<uniqueId> stack name)")
    return str(sqs.get_queue_url(QueueName=f"CaseInsights-Annotation-{unique_id}")["QueueUrl"])


def reprocess(
    session: boto3.session.Session,
    resources: Resources,
    candidates: Sequence[Candidate],
    *,
    run_id: str,
    refetch: bool,
) -> dict[str, int]:
    """Queue ``candidates`` for analysis. Returns counts per action."""
    s3 = session.client("s3")
    sqs = session.client("sqs")
    summary_bodies: list[dict[str, Any]] = []
    annotation_bodies: list[dict[str, Any]] = []
    for candidate in candidates:
        action = candidate.action(refetch)
        if action == ACTION_SKIP:
            continue
        case_id = str(candidate.record["caseId"])
        if not candidate.has_raw_data:
            key = f"account_number={candidate.account_id}/case_number={candidate.display_id}/data.json"
            raw = rebuilt_raw_case(candidate.record, candidate.account_id, run_id)
            s3.put_object(
                Bucket=resources.raw_bucket,
                Key=key,
                Body=json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                ContentType="application/json",
            )
        if action == ACTION_SUMMARY:
            summary_bodies.append(summary_message(candidate.account_id, case_id, candidate.display_id, run_id))
        else:
            annotation_bodies.append(annotation_message(candidate.account_id, case_id, candidate.display_id, run_id))
    counts = {ACTION_SUMMARY: 0, ACTION_ANNOTATION: 0}
    if summary_bodies:
        counts[ACTION_SUMMARY] = send_batch(sqs, resources.summary_queue_url, summary_bodies)
    if annotation_bodies:
        counts[ACTION_ANNOTATION] = send_batch(sqs, annotation_queue_url(sqs, resources.unique_id), annotation_bodies)
    return counts


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line options."""
    parser = argparse.ArgumentParser(
        description=(
            "Reprocess processed cases created in a date range through Bedrock again with the deployed "
            "prompt templates. Reports what it would do, then asks for confirmation (or use --yes / --dry-run)."
        ),
    )
    parser.add_argument(
        "--from",
        dest="start",
        required=True,
        type=parse_date,
        metavar="YYYY-MM-DD",
        help="earliest case creation date (timeCreated, UTC)",
    )
    parser.add_argument(
        "--to",
        dest="end",
        required=True,
        type=parse_date,
        metavar="YYYY-MM-DD",
        help="latest case creation date (timeCreated, UTC), inclusive",
    )
    parser.add_argument(
        "--unique-id",
        type=parse_unique_id,
        help="uniqueId of the deployment (default: the only CaseInsightsCoreStack-* stack in the Region)",
    )
    parser.add_argument("--stack-name", help="core stack name (default CaseInsightsCoreStack-<unique-id>)")
    parser.add_argument("--region", help="AWS Region (default: from the AWS configuration)")
    parser.add_argument("--profile", help="AWS named profile")
    parser.add_argument(
        "--account", action="append", type=parse_account, default=[], help="only this account ID (repeatable)"
    )
    parser.add_argument("--max-cases", type=parse_positive, help="reprocess at most this many cases (oldest first)")
    parser.add_argument(
        "--skip-prompt-version",
        metavar="VERSION",
        help="skip records whose Prompt_Version already equals VERSION (makes reruns resumable)",
    )
    parser.add_argument(
        "--refetch-missing",
        action="store_true",
        help="for cases whose raw objects have expired, rebuild data.json and fetch the conversation again",
    )
    parser.add_argument("--run-id", type=parse_run_id, help="override the generated reprocess-<timestamp> run ID")
    parser.add_argument("--workers", type=parse_positive, default=DEFAULT_WORKERS, help="parallel S3 reads")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only, without asking")
    mode.add_argument("--yes", action="store_true", help="queue the cases without asking for confirmation")
    parser.add_argument("--verbose", action="store_true", help="log progress to stderr")
    args = parser.parse_args(argv)
    if args.start > args.end:
        parser.error("--from must be on or before --to")
    return args


def print_plan(selection: Selection, run_id: str, refetch: bool, *, limit: int = 50) -> dict[str, int]:
    """Print the selected cases and totals per action; returns the totals."""
    totals = {ACTION_SUMMARY: 0, ACTION_ANNOTATION: 0, ACTION_SKIP: 0}
    for index, candidate in enumerate(selection.candidates):
        action = candidate.action(refetch)
        totals[action] += 1
        if index < limit:
            created = str(candidate.record.get("timeCreated", ""))
            name = execution_name(candidate.account_id, candidate.display_id, run_id)
            print(f"  {candidate.account_id}  {candidate.display_id:<16} {created:<26} {action:<18} {name}")
    if len(selection.candidates) > limit:
        print(f"  ... and {len(selection.candidates) - limit} more")
    print(
        f"Scanned {selection.scanned} processed records: {len(selection.candidates)} selected, "
        f"{selection.out_of_range} outside the date range, {selection.same_prompt_version} already on the "
        f"requested prompt version, {selection.over_limit} over --max-cases, {selection.malformed} malformed."
    )
    print(
        f"Run ID {run_id}: {totals[ACTION_SUMMARY]} to the summary queue, "
        f"{totals[ACTION_ANNOTATION]} to the annotation queue (refetch), {totals[ACTION_SKIP]} skipped "
        "because their raw objects have expired."
    )
    if totals[ACTION_SKIP]:
        print("Use --refetch-missing to fetch the conversations of skipped cases again from the member accounts.")
    return totals


def discover_core_stack(cloudformation: Any) -> str:
    """Return the name of the only active ``CaseInsightsCoreStack-*`` stack in the Region."""
    names: list[str] = []
    for page in cloudformation.get_paginator("list_stacks").paginate(StackStatusFilter=list(ACTIVE_STACK_STATUSES)):
        names.extend(s["StackName"] for s in page["StackSummaries"] if s["StackName"].startswith(CORE_STACK_PREFIX))
    if len(names) != 1:
        found = ", ".join(sorted(names)) or "none"
        raise SystemExit(f"Found {len(names)} {CORE_STACK_PREFIX}* stacks ({found}); give --unique-id or --stack-name")
    LOGGER.info("Using stack %s", names[0])
    return names[0]


def confirm(count: int) -> bool:
    """Ask on the terminal whether to queue ``count`` cases; never prompts without a terminal."""
    if not sys.stdin.isatty():
        return False
    answer = input(f"Queue {count} cases for reprocessing (each makes 3+ Bedrock calls)? [y/N] ")
    return answer.strip().lower() in {"y", "yes"}


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Returns the process exit code."""
    args = parse_args(argv)
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(message)s"
    )
    session = boto3.session.Session(profile_name=args.profile, region_name=args.region)
    stack_name = args.stack_name
    if not args.unique_id and not stack_name:
        stack_name = discover_core_stack(session.client("cloudformation"))
    resources = resolve_resources(session, args.unique_id, stack_name)
    run_id = args.run_id or new_run_id()
    selection = select_cases(
        session.client("s3"),
        resources,
        start=args.start,
        end=args.end,
        accounts=sorted(set(args.account)),
        skip_prompt_version=args.skip_prompt_version,
        max_cases=args.max_cases,
        workers=args.workers,
    )
    totals = print_plan(selection, run_id, args.refetch_missing)
    queueable = totals[ACTION_SUMMARY] + totals[ACTION_ANNOTATION]
    if not queueable:
        print("Nothing to reprocess.")
        return 0
    if not args.yes and not (not args.dry_run and confirm(queueable)):
        print("Dry run: nothing was queued. Re-run with --yes to reprocess these cases (each makes 3+ Bedrock calls).")
        return 0
    counts = reprocess(session, resources, selection.candidates, run_id=run_id, refetch=args.refetch_missing)
    print(
        f"Queued {counts[ACTION_SUMMARY]} cases to the summary queue and {counts[ACTION_ANNOTATION]} to the "
        f"annotation queue with run ID {run_id}. Track progress on the CloudWatch dashboard."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
