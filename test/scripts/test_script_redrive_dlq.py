"""Tests for scripts/redrive-dlq.sh, using a fake ``aws`` command on PATH."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from script_loader import SCRIPTS_DIR

SCRIPT = SCRIPTS_DIR / "redrive-dlq.sh"

FAKE_AWS = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"${AWS_LOG}"
prev=""
name=""
url=""
for arg in "$@"; do
  [[ "${prev}" == --queue-name ]] && name="${arg}"
  [[ "${prev}" == --queue-url ]] && url="${arg}"
  prev="${arg}"
done
case "$*" in
  *get-queue-url*) echo "https://sqs.us-east-1.amazonaws.com/123456789012/${name}" ;;
  *get-queue-attributes*)
    queue="${url##*/}"
    depth=0
    [[ "${queue}" == *-DLQ-* ]] && depth="${FAKE_DLQ_DEPTH:-3}"
    printf 'arn:aws:sqs:us-east-1:123456789012:%s\t%s\t0\n' "${queue}" "${depth}" ;;
  *list-message-move-tasks*"--max-results 1"*) echo "${FAKE_TASK_STATUS:-COMPLETED}" ;;
  *list-message-move-tasks*) echo "| COMPLETED | 3 | 3 | None |" ;;
  *start-message-move-task*) echo "handle-123" ;;
  *) echo "unexpected call: $*" >&2; exit 1 ;;
esac
"""


@pytest.fixture
def fake_cli(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text(FAKE_AWS, encoding="utf-8")
    aws.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "AWS_LOG": str(tmp_path / "aws.log")}


def run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False
    )


def calls(env: dict[str, str]) -> list[str]:
    path = Path(env["AWS_LOG"])
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_syntax() -> None:
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_shellcheck() -> None:
    subprocess.run(["shellcheck", str(SCRIPT)], check=True)


def test_help(fake_cli: dict[str, str]) -> None:
    result = run(fake_cli, "--help")
    assert result.returncode == 0
    assert "Usage:" in result.stdout
    assert calls(fake_cli) == []


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["AB"],
        ["test01", "unknown"],
        ["test01", "--max-per-second", "0"],
        ["test01", "--max-per-second", "501"],
        ["test01", "--bogus"],
        ["test01", "--region"],
        ["test01", "summary", "extra"],
        ["test01", "--unique-id", "test02"],
    ],
)
def test_invalid_arguments(fake_cli: dict[str, str], args: list[str]) -> None:
    result = run(fake_cli, *args)
    assert result.returncode == 2
    assert calls(fake_cli) == []


def test_dry_run_reports_counts_and_moves_nothing(fake_cli: dict[str, str]) -> None:
    result = run(fake_cli, "test01", "--dry-run", "--region", "eu-west-1")

    assert result.returncode == 0, result.stderr
    assert "messages available: 3" in result.stdout
    assert "would move 3 messages from CaseInsights-Summary-DLQ-test01 to CaseInsights-Summary-test01" in result.stdout
    assert all("start-message-move-task" not in call for call in calls(fake_cli))
    assert all(call.startswith("--region eu-west-1 ") for call in calls(fake_cli))


def test_yes_starts_a_move_task_to_the_source_queue(fake_cli: dict[str, str]) -> None:
    result = run(fake_cli, "--unique-id", "test01", "--yes", "--max-per-second", "5", "--profile", "ops")

    assert result.returncode == 0, result.stderr
    assert "Started move task handle-123" in result.stdout
    (start,) = [call for call in calls(fake_cli) if "start-message-move-task" in call]
    assert "--source-arn arn:aws:sqs:us-east-1:123456789012:CaseInsights-Summary-DLQ-test01" in start
    assert "--destination-arn arn:aws:sqs:us-east-1:123456789012:CaseInsights-Summary-test01" in start
    assert "--max-number-of-messages-per-second 5" in start
    assert start.startswith("--profile ops ")


@pytest.mark.parametrize(
    ("queue", "dlq", "source"),
    [
        ("annotation", "CaseInsights-Annotation-DLQ-test01", "CaseInsights-Annotation-test01"),
        ("active-accounts", "CaseInsights-ActiveAccounts-DLQ-test01", "CaseInsights-ActiveAccounts-test01"),
        ("failed-cases", "CaseInsights-Summary-DLQ-test01", "CaseInsights-Summary-test01"),
    ],
)
def test_queue_mapping(fake_cli: dict[str, str], queue: str, dlq: str, source: str) -> None:
    result = run(fake_cli, "test01", queue, "--yes")

    assert result.returncode == 0, result.stderr
    (start,) = [call for call in calls(fake_cli) if "start-message-move-task" in call]
    assert f":{dlq} " in start
    assert start.endswith(f":{source} --query TaskHandle --output text")


def test_confirmation_is_required_without_a_terminal(fake_cli: dict[str, str]) -> None:
    result = run(fake_cli, "test01")
    assert result.returncode == 1
    assert "--yes" in result.stderr
    assert all("start-message-move-task" not in call for call in calls(fake_cli))


def test_empty_dlq_is_a_no_op(fake_cli: dict[str, str]) -> None:
    result = run({**fake_cli, "FAKE_DLQ_DEPTH": "0"}, "test01", "--yes")
    assert result.returncode == 0
    assert "Nothing to redrive." in result.stdout
    assert all("start-message-move-task" not in call for call in calls(fake_cli))


def test_refuses_while_a_move_task_is_running(fake_cli: dict[str, str]) -> None:
    result = run({**fake_cli, "FAKE_TASK_STATUS": "RUNNING"}, "test01", "--yes")
    assert result.returncode == 1
    assert "already running" in result.stderr


def test_invocation_dlq_is_report_only(fake_cli: dict[str, str]) -> None:
    result = run(fake_cli, "test01", "invocation", "--yes")
    assert result.returncode == 0
    assert "no source queue" in result.stdout
    assert all("start-message-move-task" not in call for call in calls(fake_cli))


def test_status_only(fake_cli: dict[str, str]) -> None:
    result = run(fake_cli, "test01", "--status")
    assert result.returncode == 0
    assert "Recent move tasks" in result.stdout
    assert all("start-message-move-task" not in call for call in calls(fake_cli))
