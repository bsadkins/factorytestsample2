#!/usr/bin/env bash
# Redrive messages from a Case Insights dead-letter queue back to its source queue.
#
# Uses the SQS message move task API (start-message-move-task), so messages are moved
# server-side, in order, without being downloaded. Each DLQ is mapped to the queue that feeds the
# stage that failed:
#
#   summary (default)  CaseInsights-Summary-DLQ-<id>        -> CaseInsights-Summary-<id>
#                      Failed-cases DLQ: cases HandleFailure gave up on, plus summary messages
#                      Start Step Function could not process. Redriven messages carry the next
#                      attempt number, so they get a new Step Functions execution name.
#   annotation         CaseInsights-Annotation-DLQ-<id>     -> CaseInsights-Annotation-<id>
#   active-accounts    CaseInsights-ActiveAccounts-DLQ-<id> -> CaseInsights-ActiveAccounts-<id>
#   invocation         CaseInsights-Invocation-DLQ-<id>     (EventBridge Scheduler and S3/EventBridge
#                      target failures; there is no source queue, so this script only reports the
#                      depth. Re-run the stage by hand instead, for example by invoking
#                      Lambda-AccountLookup-<id>.)
#
# Fix the underlying cause before redriving, otherwise the messages return to the DLQ after
# dlqMaxReceiveCount attempts.
#
# Required permissions: sqs:GetQueueUrl, sqs:GetQueueAttributes, sqs:StartMessageMoveTask,
# sqs:ListMessageMoveTasks, sqs:ReceiveMessage/DeleteMessage on the DLQ, sqs:SendMessage on the
# destination, and kms:Decrypt/kms:GenerateDataKey on the solution key.

set -euo pipefail

readonly SCRIPT_NAME="${0##*/}"

usage() {
  cat <<EOF
Usage: ${SCRIPT_NAME} [options] <unique-id> [queue]
       ${SCRIPT_NAME} --unique-id <id> [--queue <queue>] [options]

Redrive a Case Insights dead-letter queue to its source queue with an SQS message move task.

Arguments:
  unique-id                 uniqueId of the deployment (3-12 lower-case letters or digits)
  queue                     summary (default; alias failed-cases), annotation,
                            active-accounts (alias accounts) or invocation (report only)

Options:
  -u, --unique-id ID        uniqueId of the deployment
  -q, --queue NAME          DLQ to redrive (default: summary)
  -r, --region REGION       AWS Region (default: AWS CLI configuration)
  -p, --profile PROFILE     AWS CLI named profile
  -m, --max-per-second N    limit the move rate (1-500 messages per second; default: SQS maximum)
  -n, --dry-run             show message counts and move task status, change nothing
  -y, --yes                 do not ask for confirmation
  -w, --wait                wait for the move task to finish and report the result
  -s, --status              only show recent move tasks for the DLQ
  -h, --help                show this help

Examples:
  ${SCRIPT_NAME} prod01 --dry-run
  ${SCRIPT_NAME} prod01 summary --region us-east-1 --max-per-second 5
  ${SCRIPT_NAME} --unique-id prod01 --queue annotation --yes --wait
EOF
}

die() {
  printf '%s: %s\n' "${SCRIPT_NAME}" "$*" >&2
  exit 1
}

usage_error() {
  printf '%s: %s\n' "${SCRIPT_NAME}" "$*" >&2
  printf "Run '%s --help' for usage.\n" "${SCRIPT_NAME}" >&2
  exit 2
}

need_value() {
  [[ $# -ge 2 && -n "$2" ]] || usage_error "option $1 needs a value"
}

unique_id=""
queue="summary"
queue_set=false
region=""
profile=""
max_per_second=""
dry_run=false
assume_yes=false
wait_for_task=false
status_only=false
positionals=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    -u | --unique-id) need_value "$@"; unique_id="$2"; shift 2 ;;
    -q | --queue) need_value "$@"; queue="$2"; queue_set=true; shift 2 ;;
    -r | --region) need_value "$@"; region="$2"; shift 2 ;;
    -p | --profile) need_value "$@"; profile="$2"; shift 2 ;;
    -m | --max-per-second) need_value "$@"; max_per_second="$2"; shift 2 ;;
    -n | --dry-run) dry_run=true; shift ;;
    -y | --yes) assume_yes=true; shift ;;
    -w | --wait) wait_for_task=true; shift ;;
    -s | --status) status_only=true; shift ;;
    -h | --help) usage; exit 0 ;;
    --) shift; positionals+=("$@"); break ;;
    -*) usage_error "unknown option: $1" ;;
    *) positionals+=("$1"); shift ;;
  esac
done

if [[ ${#positionals[@]} -gt 0 ]]; then
  [[ -z "${unique_id}" ]] || usage_error "give the unique ID either as an argument or with --unique-id, not both"
  unique_id="${positionals[0]}"
fi
if [[ ${#positionals[@]} -gt 1 ]]; then
  [[ "${queue_set}" == false ]] || usage_error "give the queue either as an argument or with --queue, not both"
  queue="${positionals[1]}"
fi
[[ ${#positionals[@]} -le 2 ]] || usage_error "too many arguments"
[[ -n "${unique_id}" ]] || usage_error "the unique ID is required"
[[ "${unique_id}" =~ ^[a-z0-9]{3,12}$ ]] || usage_error "invalid unique ID '${unique_id}' (3-12 lower-case letters or digits)"
if [[ -n "${max_per_second}" ]]; then
  if ! [[ "${max_per_second}" =~ ^[0-9]{1,3}$ ]] || ((10#${max_per_second} < 1 || 10#${max_per_second} > 500)); then
    usage_error "--max-per-second must be an integer from 1 to 500"
  fi
  max_per_second="$((10#${max_per_second}))"
fi

source_name=""
case "${queue}" in
  summary | failed-cases) dlq_name="CaseInsights-Summary-DLQ-${unique_id}"; source_name="CaseInsights-Summary-${unique_id}" ;;
  annotation) dlq_name="CaseInsights-Annotation-DLQ-${unique_id}"; source_name="CaseInsights-Annotation-${unique_id}" ;;
  active-accounts | accounts) dlq_name="CaseInsights-ActiveAccounts-DLQ-${unique_id}"; source_name="CaseInsights-ActiveAccounts-${unique_id}" ;;
  invocation) dlq_name="CaseInsights-Invocation-DLQ-${unique_id}" ;;
  *) usage_error "unknown queue '${queue}' (summary, annotation, active-accounts or invocation)" ;;
esac

command -v aws >/dev/null 2>&1 || die "the AWS CLI v2 is required (https://aws.amazon.com/cli/)"

aws_args=()
[[ -z "${region}" ]] || aws_args+=(--region "${region}")
[[ -z "${profile}" ]] || aws_args+=(--profile "${profile}")

awscli() {
  aws "${aws_args[@]+"${aws_args[@]}"}" "$@"
}

queue_url() {
  awscli sqs get-queue-url --queue-name "$1" --query QueueUrl --output text ||
    die "queue $1 not found; check the unique ID, Region and credentials"
}

# Prints "<arn> <visible> <in-flight>" for a queue URL.
queue_stats() {
  awscli sqs get-queue-attributes --queue-url "$1" \
    --attribute-names QueueArn ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
    --query 'Attributes.[QueueArn,ApproximateNumberOfMessages,ApproximateNumberOfMessagesNotVisible]' \
    --output text
}

show_tasks() {
  echo "Recent move tasks for ${dlq_name}:"
  awscli sqs list-message-move-tasks --source-arn "$1" --max-results 5 \
    --query 'Results[].[Status,ApproximateNumberOfMessagesMoved,ApproximateNumberOfMessagesToMove,FailureReason]' \
    --output table
}

running_task_status() {
  awscli sqs list-message-move-tasks --source-arn "$1" --max-results 1 \
    --query 'Results[0].Status' --output text
}

dlq_url="$(queue_url "${dlq_name}")"
dlq_stats="$(queue_stats "${dlq_url}")"
read -r dlq_arn dlq_visible dlq_in_flight <<<"${dlq_stats}"

echo "Dead-letter queue: ${dlq_name}"
echo "  messages available: ${dlq_visible}"
echo "  messages in flight: ${dlq_in_flight}"

if [[ -z "${source_name}" ]]; then
  echo "The invocation DLQ holds failed EventBridge Scheduler and event-target deliveries and has no source queue."
  echo "Inspect the messages (aws sqs receive-message --queue-url ${dlq_url}), fix the cause, then re-run the stage"
  echo "by hand, for example: aws lambda invoke --function-name Lambda-AccountLookup-${unique_id} /dev/stdout"
  exit 0
fi

source_url="$(queue_url "${source_name}")"
source_stats="$(queue_stats "${source_url}")"
read -r source_arn source_visible _ <<<"${source_stats}"
echo "Destination queue: ${source_name} (messages available: ${source_visible})"

if [[ "${status_only}" == true ]]; then
  show_tasks "${dlq_arn}"
  exit 0
fi

if [[ "$(running_task_status "${dlq_arn}")" == "RUNNING" ]]; then
  show_tasks "${dlq_arn}"
  die "a move task is already running for ${dlq_name}; wait for it to finish or cancel it with aws sqs cancel-message-move-task"
fi

if [[ "${dlq_visible}" == "0" ]]; then
  echo "Nothing to redrive."
  exit 0
fi

if [[ "${dry_run}" == true ]]; then
  echo "Dry run: would move ${dlq_visible} messages from ${dlq_name} to ${source_name}${max_per_second:+ at up to ${max_per_second} per second}."
  show_tasks "${dlq_arn}"
  exit 0
fi

if [[ "${assume_yes}" != true ]]; then
  [[ -t 0 ]] || die "refusing to redrive without confirmation; re-run with --yes"
  read -r -p "Move ${dlq_visible} messages from ${dlq_name} to ${source_name}? [y/N] " answer
  [[ "${answer}" =~ ^[Yy]([Ee][Ss])?$ ]] || { echo "Cancelled."; exit 1; }
fi

move_args=(--source-arn "${dlq_arn}" --destination-arn "${source_arn}")
[[ -z "${max_per_second}" ]] || move_args+=(--max-number-of-messages-per-second "${max_per_second}")
task_handle="$(awscli sqs start-message-move-task "${move_args[@]}" --query TaskHandle --output text)"
echo "Started move task ${task_handle}"

if [[ "${wait_for_task}" == true ]]; then
  while [[ "$(running_task_status "${dlq_arn}")" == "RUNNING" ]]; do
    sleep 5
  done
fi
show_tasks "${dlq_arn}"
echo "Cancel with: aws sqs cancel-message-move-task --task-handle ${task_handle}"
