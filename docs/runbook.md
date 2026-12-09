# Operational runbook

This runbook tells the on-call engineer what to do when an alarm fires, and how to carry out routine operations: redriving dead-letter queues, adding accounts, handling Bedrock throttling, changing the model and recovering from a failed deployment.

Every alarm description links to a section here. Alarm names follow `CaseInsights-<uniqueId>-<Purpose>`; see [monitoring.md](monitoring.md#alarms) for thresholds and periods, and [logging.md](logging.md) for the log groups and queries referred to below.

## Contents

- [Before you start](#before-you-start)
- Alarms
  - [Lambda errors](#lambda-errors)
  - [Step Functions failures](#step-functions-failures)
  - [DLQ messages](#dlq-messages)
  - [Cleanup errors](#cleanup-errors)
  - [Daily run missing](#daily-run-missing)
  - [MCP auth failures](#mcp-auth-failures)
  - [MCP 5xx errors](#mcp-5xx-errors)
- Procedures
  - [DLQ redrive](#dlq-redrive)
  - [Adding OUs or accounts](#adding-ous-or-accounts)
  - [Bedrock throttling and quota increases](#bedrock-throttling-and-quota-increases)
  - [Changing the model](#changing-the-model)
  - [Recovering from a failed deployment](#recovering-from-a-failed-deployment)

## Before you start

You need AWS CLI v2 credentials in the management account with read access to CloudWatch, Logs, Step Functions, SQS and S3, plus `kms:Decrypt` on the solution key to read messages and objects. See [permissions.md](permissions.md).

Most commands need a few values from the core stack outputs:

```bash
aws cloudformation describe-stacks --stack-name CaseInsightsCoreStack-<uniqueId> \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output table
```

| Output | Used for |
|--------|----------|
| `StateMachineArn` | Listing and inspecting executions |
| `FailedCasesDlqUrl`, `SummaryQueueUrl` | Inspecting and redriving failed cases |
| `RawBucketName`, `ProcessedBucketName`, `AccountListBucketName` | Checking what a run wrote |
| `AccountLookupFunctionName` | Starting a run by hand |
| `AlarmTopicArn` | Notifications |

Two facts help with almost every incident:

- **Nothing is lost by waiting.** A case that fails anywhere is either in a DLQ (kept 14 days) or left as an unfinished folder in the raw bucket, which Case Cleanup removes after `cleanupStaleAfterHours` (12 by default) so that the next daily run retrieves it again. Cases marked as failed are kept for `failedRetentionDays` (14 by default) so they can be redriven first.
- **Re-runs are safe.** Case Retrieval skips cases that are already processed or in flight, execution names reject duplicate starts, and the SQS consumers are idempotent. Starting a run by hand never reprocesses finished cases.

To start a run by hand at any time:

```bash
aws lambda invoke --function-name Lambda-AccountLookup-<uniqueId> /dev/stdout
```

## Lambda errors

**Alarms:** `CaseInsights-<uniqueId>-<Function>Errors` for each pipeline function (`AccountLookup`, `AccountReader`, `CaseRetrieval`, `CaseAnnotation`, `StartStepFunction`, `CaseSummary`, `RCAAnalysis`, `LifecycleAnalysis`, `UpdateCaseMetadata`, `HandleFailure`, `CaseCleanup`), and `CaseInsights-<uniqueId>-McpServerErrors`.

**What it means:** the function `Lambda-<Function>-<uniqueId>` returned an error, timed out or crashed at least once in a 5-minute period. For the SQS consumers this means a whole invocation failed, not a single record.

**Diagnose:**

1. Find the errors. In Logs Insights, select `/aws/lambda/Lambda-<Function>-<uniqueId>` and run:

   ```text
   fields @timestamp, level, message, exception_name, @message
   | filter level = "ERROR" or @message like /\[ERROR\]/ or @message like /Task timed out/
   | sort @timestamp desc
   | limit 20
   ```

2. Copy the `xray_trace_id` (or `function_request_id`) of a failed invocation and open the trace in X-Ray to see which AWS call failed.
3. Use the table below to decide what happens next.

| Function | Common causes | What happens automatically | Fix |
|----------|---------------|----------------------------|-----|
| AccountLookup | `organizations:ListAccounts` denied (not deployed in the management account, or an SCP); KMS or S3 errors writing the account list | Lambda retries the asynchronous invocation twice, then gives up. No run happens today. | Fix the permission, then start a run by hand (see above). |
| AccountReader | Malformed account list; SQS send failures | Lambda retries twice. | Fix the cause, then start a run by hand. A new account list is written and fanned out. |
| CaseRetrieval | Timeout (5 minutes) for an account with a very large number of cases; Support API errors other than AccessDenied and SubscriptionRequired; S3 or DynamoDB errors | The account message is retried, then moves to the ActiveAccounts DLQ. | See [DLQ messages](#dlq-messages). |
| CaseAnnotation | Member role removed since retrieval; very long conversations hitting the 2-minute timeout | The case message is retried, then moves to the Annotation DLQ. | See [DLQ messages](#dlq-messages). |
| StartStepFunction | `states:StartExecution` throttling or permission errors; state machine deleted | The message is retried, then moves to the failed-cases DLQ. | See [DLQ messages](#dlq-messages). |
| CaseSummary, RCAAnalysis, LifecycleAnalysis | `ThrottlingException` or `ServiceUnavailableException` from Bedrock; `AccessDeniedException` (model access or Marketplace subscription); `Lambda.TooManyRequestsException` at reserved concurrency | Step Functions retries transient errors up to six times with backoff. After that, HandleFailure sends the case to the failed-cases DLQ. | Often clears by itself. If it persists, see [Bedrock throttling and quota increases](#bedrock-throttling-and-quota-increases) or [troubleshooting.md](troubleshooting.md#bedrock), then redrive. |
| UpdateCaseMetadata | Raw `data.json` missing (for example removed by lifecycle expiry); KMS errors | Retried, then HandleFailure. | Fix, then redrive. If the raw data has expired, use `scripts/reprocess-cases.py --refetch-missing` (see [prompts.md](prompts.md#reprocessing-historical-cases)). |
| HandleFailure | Cannot write `failed.json` or send to the DLQ | Retried three times. If it still fails, the execution fails without queuing the case. The unfinished raw folder is removed by the next cleanup and the case is retried on the next daily run. | Fix the permission or KMS problem. No redrive is needed. |
| CaseCleanup | S3 listing or delete errors; timeout (10 minutes) on a very large raw bucket | Runs again the next day. | Fix, then run `aws lambda invoke --function-name Lambda-CaseCleanup-<uniqueId> /dev/stdout`. |
| McpServer | Unexpected exceptions outside tool handling; timeouts on long Bedrock analyses | The caller gets a 5xx. | See [MCP 5xx errors](#mcp-5xx-errors). |

**Close:** the alarm returns to OK on its own after a 5-minute period with no errors.

## Step Functions failures

**Alarm:** `CaseInsights-<uniqueId>-StateMachineFailures`

**What it means:** at least one `CaseAnalysis-<uniqueId>` execution failed, timed out (45-minute limit) or was aborted. When a task fails after its retries, the Catch sends the case to HandleFailure, which records the error and queues the case to the failed-cases DLQ, and the execution ends in the `CaseAnalysisFailed` state. So this alarm normally fires together with `FailedCasesDlqNotEmpty`. No partial record is written to the processed bucket: UpdateCaseMetadata writes the record in one `PutObject` as the last step.

**Diagnose:**

1. List recent failed executions:

   ```bash
   aws stepfunctions list-executions --state-machine-arn <StateMachineArn> \
     --status-filter FAILED --max-items 20 \
     --query 'executions[].[name,stopDate]' --output table
   ```

   Execution names are `<accountId>-<displayId>-<runId>-a<attempt>`.

2. Find the error that sent the case to HandleFailure:

   ```bash
   aws stepfunctions get-execution-history --execution-arn <executionArn> --reverse-order --max-items 25 \
     --query 'events[?type==`TaskFailed`].taskFailedEventDetails.[error,cause]' --output text
   ```

   Or query the HandleFailure log group for `message = "Case analysis failed"` (see [logging.md](logging.md#failed-cases-in-the-last-week)), which gives the `error` and `cause` for every failed case.

3. Match the error:

| Error | Cause | Fix |
|-------|-------|-----|
| `ThrottlingException` | Bedrock throttled the task through all seven attempts. | [Bedrock throttling and quota increases](#bedrock-throttling-and-quota-increases), then redrive. |
| `ServiceUnavailableException` | Bedrock or the model was unavailable for the whole retry window. | Check the AWS Health Dashboard, then redrive. |
| `Lambda.TooManyRequestsException` | The task function stayed at its reserved concurrency (`bedrockMaxConcurrency`) for the whole retry window (about 10 minutes). This happens during large backlogs, such as the first run over 12 months of history: Start Step Function starts executions as fast as messages arrive, but only `bedrockMaxConcurrency` cases can be in each Bedrock task at once. | Redrive in rounds (see below), or raise `bedrockMaxConcurrency` first if your Bedrock quota allows. |
| `States.Timeout` | A task ran past its timeout (CaseSummary 5 minutes, classifiers 2 minutes, UpdateCaseMetadata 1 minute). | Check `BedrockLatency`; redrive. |
| `ClientError` mentioning `AccessDeniedException` and `bedrock` | Model access or the Marketplace subscription is blocked. | See [troubleshooting.md](troubleshooting.md#bedrock), then redrive. |
| `ClientError` mentioning `NoSuchKey` | The raw `annotation.json` or `data.json` is missing. | Redrive with the reprocess script's `--refetch-missing` option instead (see [prompts.md](prompts.md#reprocessing-historical-cases)), or wait for cleanup and the next run. |
| `ValidationError` | The execution input was invalid, for example from a hand-made message. | Delete the message from the DLQ instead of redriving it. |
| Execution status `TIMED_OUT` or `ABORTED` | The 45-minute execution limit was reached (long retries), or someone stopped the execution. HandleFailure does not run in this case. | No action: the raw folder is removed by cleanup and the case is retried on the next daily run. |

4. Fix the cause, then redrive the failed-cases DLQ (see [DLQ redrive](#dlq-redrive)).

**Large backlogs:** after a first deployment with many historical cases, expect some `Lambda.TooManyRequestsException` failures. Redrive in rounds: redrive the DLQ, wait for the executions to finish (watch `ExecutionsStarted` and `CasesProcessed` on the dashboard), then redrive what has returned to the DLQ. Each round processes more cases. The redriven message carries the next attempt number, so each round gets new execution names.

## DLQ messages

**Alarms:** `CaseInsights-<uniqueId>-ActiveAccountsDlqNotEmpty`, `-AnnotationDlqNotEmpty`, `-FailedCasesDlqNotEmpty`, `-InvocationDlqNotEmpty`

**What it means:** at least one message is waiting in a dead-letter queue. DLQs keep messages for 14 days.

| Alarm | DLQ | Contains | Typical cause |
|-------|-----|----------|---------------|
| `ActiveAccountsDlqNotEmpty` | `CaseInsights-ActiveAccounts-DLQ-<uniqueId>` | `{accountId, accountName, runId}` messages that Case Retrieval failed `dlqMaxReceiveCount` times | Timeout on an account with many cases; Support API errors |
| `AnnotationDlqNotEmpty` | `CaseInsights-Annotation-DLQ-<uniqueId>` | `{accountId, accountName, caseId, displayId, runId}` messages that Case Annotation failed | Role removed; very long conversations; Support API errors |
| `FailedCasesDlqNotEmpty` | `CaseInsights-Summary-DLQ-<uniqueId>` | Cases HandleFailure gave up on (with `lastError`, `failedAt` and the next `attempt` number), plus summary messages that Start Step Function failed | See [Step Functions failures](#step-functions-failures) |
| `InvocationDlqNotEmpty` | `CaseInsights-Invocation-DLQ-<uniqueId>` | Events that EventBridge Scheduler or the `CaseInsights-AccountListCreated-<uniqueId>` rule could not deliver to their Lambda target | Function deleted or its resource policy changed; KMS key disabled; Lambda service issues |

**Diagnose:** look at the messages without removing them. Receiving a message hides it for the visibility timeout you give, after which it reappears:

```bash
DLQ_URL=$(aws sqs get-queue-url --queue-name CaseInsights-Summary-DLQ-<uniqueId> --query QueueUrl --output text)
aws sqs receive-message --queue-url "$DLQ_URL" --max-number-of-messages 10 \
  --visibility-timeout 30 --attribute-names All --message-attribute-names All \
  --query 'Messages[].[Body,Attributes.ApproximateReceiveCount]' --output text
```

Replace the queue name with the DLQ from the alarm. For failed cases, the `lastError` field in the body gives the error and cause. For the invocation DLQ, the `ERROR_CODE` and `ERROR_MESSAGE` message attributes explain the failure.

Then find the matching log entries (see [logging.md](logging.md#one-cases-journey)).

**Fix:**

1. Fix the cause. If you redrive first, the messages return to the DLQ after `dlqMaxReceiveCount` more failures.
2. Redrive:
   - ActiveAccounts, Annotation and failed-cases DLQs: [DLQ redrive](#dlq-redrive).
   - Invocation DLQ: these events cannot be redriven to a queue. Re-run the stage by hand (`aws lambda invoke --function-name Lambda-AccountLookup-<uniqueId> /dev/stdout` for a missed run, or `aws lambda invoke --function-name Lambda-CaseCleanup-<uniqueId> /dev/stdout` for a missed cleanup), then purge the queue with `aws sqs purge-queue --queue-url <invocation-dlq-url>`.
3. Messages you do not want to retry, such as hand-made test messages, can be deleted with `aws sqs delete-message --queue-url "$DLQ_URL" --receipt-handle <ReceiptHandle>`.

If you do nothing, failed cases are still retried eventually: Case Cleanup removes their raw folders after `failedRetentionDays` (14 by default) and the next daily run collects them again.

**Close:** the alarm returns to OK once the DLQ is empty.

## Cleanup errors

**Alarm:** `CaseInsights-<uniqueId>-CleanupErrors`

**What it means:** Case Cleanup found stale raw case folders but could not delete at least one of them. Until they are deleted, those cases count as in flight and are not retried. (A failure of the cleanup function itself raises `CaseInsights-<uniqueId>-CaseCleanupErrors` instead; see [Lambda errors](#lambda-errors).)

**Diagnose:** in Logs Insights on `/aws/lambda/Lambda-CaseCleanup-<uniqueId>`:

```text
fields @timestamp, level, message, accountId, displayId, keys, exception
| filter message in ["Cleanup failed", "Some objects were not deleted", "Cleanup complete"]
| sort @timestamp desc
| limit 50
```

Common causes are an S3 bucket policy or SCP that denies `s3:DeleteObject` on the raw bucket, and S3 `SlowDown` throttling on very large deletions.

**Fix:** correct the permission, then run the cleanup again:

```bash
aws lambda invoke --function-name Lambda-CaseCleanup-<uniqueId> /dev/stdout
```

The response shows `scanned`, `stale`, `deleted` and `errors`. The alarm uses a 1-hour period, so it returns to OK in the hour after a clean run.

## Daily run missing

**Alarm:** `CaseInsights-<uniqueId>-DailyRunMissing`

**What it means:** Account Reader has not published its `DailyRunHeartbeat` metric for 24 hours, so no run has reached the fan-out stage. The pipeline is not collecting new cases.

**Diagnose,** working forward through the run:

1. Is the schedule enabled, and is it what you expect?

   ```bash
   aws scheduler get-schedule --name CaseInsights-AccountLookup-<uniqueId> \
     --query '[State,ScheduleExpression,ScheduleExpressionTimezone]'
   ```

2. Did Account Lookup run? Check the `AccountLookupErrors` alarm and the log group `/aws/lambda/Lambda-AccountLookup-<uniqueId>` for `Account list written`. Check the invocation DLQ for scheduler delivery failures.
3. Was an account list written?

   ```bash
   aws s3 ls s3://ci-<uniqueId>-acctlist-<managementAccountId>-<region>/runs/ | tail -5
   ```

4. Did the account-list event reach Account Reader? Check that the rule is enabled and that the bucket still sends events to EventBridge:

   ```bash
   aws events describe-rule --name CaseInsights-AccountListCreated-<uniqueId> --query State
   aws s3api get-bucket-notification-configuration --bucket ci-<uniqueId>-acctlist-<managementAccountId>-<region>
   ```

   The second command should show `"EventBridgeConfiguration": {}`.

5. Did Account Reader fail? Check `AccountReaderErrors` and its log group for `Accounts queued`.

**Fix:** correct what you found (re-enable the schedule or rule, restore the bucket notification by redeploying, fix permissions), then start a run by hand:

```bash
aws lambda invoke --function-name Lambda-AccountLookup-<uniqueId> /dev/stdout
```

The heartbeat is published when Account Reader finishes, normally within a minute, and the alarm returns to OK at its next evaluation.

If you changed `schedules.accountLookup` to run less often than daily, this alarm will fire between runs; change its evaluation window in `lib/constructs/observability.ts` to match.

## MCP auth failures

**Alarm:** `CaseInsights-<uniqueId>-McpAuthFailures`

**What it means:** at least `mcpAuthFailureAlarmThreshold` (default 10) requests to the MCP API in 5 minutes were rejected as unauthenticated or unauthorised. This is either a misconfigured client retrying, or someone probing the endpoint.

**Diagnose:** in Logs Insights on `/aws/apigateway/CaseInsights-Mcp-<uniqueId>/access`:

```text
fields @timestamp, status, errorType, errorMessage, userArn, accountId, sourceIp
| filter errorType in ["ACCESS_DENIED", "MISSING_AUTHENTICATION_TOKEN", "INVALID_SIGNATURE", "EXPIRED_TOKEN", "UNAUTHORIZED"]
| stats count(*) as failures by errorType, userArn, accountId, sourceIp
| sort failures desc
```

| `errorType` | Likely cause | Fix |
|-------------|--------------|-----|
| `MISSING_AUTHENTICATION_TOKEN` | Unsigned requests, or a wrong path (anything other than `POST /v1/mcp`). | Point the client at the `McpServerUrl` output through `scripts/mcp_aws_client.py`. Unsigned traffic from unknown IP addresses is probing; the API rejects it. |
| `EXPIRED_TOKEN` | The caller's temporary credentials expired (for example an SSO session). | The user runs `aws sso login` (or refreshes credentials) and restarts the MCP client. |
| `INVALID_SIGNATURE` | Clock skew, wrong signing Region, or a proxy that changes the request. | Check the machine clock and `AWS_REGION`. |
| `ACCESS_DENIED` | The resource policy denied the principal: it is not in `mcpAllowedPrincipals`, or it is outside the Organization. | If the user should have access, add their role ARN to `mcpAllowedPrincipals` and deploy (see [mcp-server-deployment.md](mcp-server-deployment.md)). |

**Fix:** contact the owner of the `userArn` for legitimate clients. If a principal inside the Organization is calling unexpectedly, treat it as a possible credential compromise and follow your incident process (rotate or revoke the credentials). For sustained hostile traffic from fixed IP addresses, the WAF rate-based rule already blocks more than `mcpWafRateLimit` requests per 5 minutes per IP; you can also add an IP set block rule to the web ACL `CaseInsights-Mcp-<uniqueId>-waf`, noting that changes made outside CDK are reverted on the next deployment.

## MCP 5xx errors

**Alarm:** `CaseInsights-<uniqueId>-Mcp5xxErrors`

**What it means:** the MCP API returned at least one 5xx response. Tool failures such as a failed Athena query are not 5xx: they return HTTP 200 with `isError: true`. A 5xx means the Lambda integration failed.

**Diagnose:**

1. Find the failing requests in `/aws/apigateway/CaseInsights-Mcp-<uniqueId>/access`:

   ```text
   fields @timestamp, requestId, status, integrationLatency, errorType, errorMessage, userArn
   | filter status like /^5/
   | sort @timestamp desc
   | limit 20
   ```

2. Match on cause:

| Signal | Cause | Fix |
|--------|-------|-----|
| `status` 504, `integrationLatency` about 29000 | The integration timed out at 29 seconds. Athena queries stop themselves before this, but `analyze_case_summaries` and `analyze_with_bedrock` wait for Bedrock, which can take longer with many cases or the Sonnet model. | Ask users to lower `max_cases` or narrow the date range. |
| `status` 500 or 502 and `McpServerErrors` in ALARM | The function failed or timed out (30-second timeout). | Search `/aws/lambda/Lambda-McpServer-<uniqueId>` for `correlation_id = "<requestId>"`. |
| `status` 5xx and `AWS/Lambda` `Throttles` on `Lambda-McpServer-<uniqueId>` | More than 20 concurrent requests (the reserved concurrency). | Usually a client loop; check `userArn`. The stage throttle (`mcpThrottleRateLimit`, `mcpThrottleBurstLimit`) normally prevents this. |

**Close:** the alarm returns to OK after a 5-minute period with no 5xx responses.

## DLQ redrive

`scripts/redrive-dlq.sh` moves messages from a dead-letter queue back to the queue that feeds the failed stage, using an SQS message move task (server-side, in order, without downloading messages).

```bash
scripts/redrive-dlq.sh <uniqueId> [queue] [options]
```

| Queue argument | Moves | Notes |
|----------------|-------|-------|
| `summary` (default; alias `failed-cases`) | `CaseInsights-Summary-DLQ-<uniqueId>` to `CaseInsights-Summary-<uniqueId>` | Failed cases. Redriven messages carry the next attempt number, so they get new execution names. |
| `annotation` | `CaseInsights-Annotation-DLQ-<uniqueId>` to `CaseInsights-Annotation-<uniqueId>` | |
| `active-accounts` (alias `accounts`) | `CaseInsights-ActiveAccounts-DLQ-<uniqueId>` to `CaseInsights-ActiveAccounts-<uniqueId>` | |
| `invocation` | Reports the depth only | There is no source queue; re-run the stage by hand. |

| Option | Effect |
|--------|--------|
| `-u`, `--unique-id ID` | The deployment's `uniqueId` (instead of the first argument) |
| `-q`, `--queue NAME` | The DLQ to redrive (instead of the second argument) |
| `-r`, `--region REGION` | AWS Region (default: AWS CLI configuration) |
| `-p`, `--profile PROFILE` | AWS CLI named profile |
| `-m`, `--max-per-second N` | Limit the move rate, 1 to 500 messages per second |
| `-n`, `--dry-run` | Show counts and move task status; change nothing |
| `-y`, `--yes` | Do not ask for confirmation (needed when not running in a terminal) |
| `-w`, `--wait` | Wait for the move task to finish and report the result |
| `-s`, `--status` | Only show recent move tasks for the DLQ |

Typical use:

```bash
# See what is waiting
scripts/redrive-dlq.sh <uniqueId> --dry-run

# Redrive failed cases at a gentle rate and wait for the move to finish
scripts/redrive-dlq.sh <uniqueId> summary --region <region> --max-per-second 1 --wait

# Redrive the annotation DLQ without a prompt
scripts/redrive-dlq.sh <uniqueId> annotation --yes --wait
```

The script refuses to start while another move task is running for the same DLQ; cancel one with `aws sqs cancel-message-move-task --task-handle <handle>`.

Permissions needed: `sqs:GetQueueUrl`, `sqs:GetQueueAttributes`, `sqs:StartMessageMoveTask`, `sqs:ListMessageMoveTasks`, `sqs:ReceiveMessage` and `sqs:DeleteMessage` on the DLQ, `sqs:SendMessage` on the destination, and `kms:Decrypt` and `kms:GenerateDataKey` on the solution key.

After a redrive, watch `ExecutionsStarted`, `CasesProcessed` and `CasesFailed` on the dashboard. Messages that fail again return to the DLQ.

## Adding OUs or accounts

The member-account role (`memberRoleName`, default `Support-Case-Analysis-Role`) is deployed by the service-managed StackSet `CaseInsights-MemberRole-<uniqueId>` to every account in the OUs (or root) listed in `memberRoleTargets`. Automatic deployment is on, so:

- **A new account in a targeted OU** (created or moved in) gets the role automatically within minutes. Nothing else is needed; the next daily run picks it up.
- **An account moved out of the targeted OUs** has its stack instance, and so the role, removed (`retainStacksOnAccountRemoval` is false). It is then counted in `AccountsSkippedNoRole`.

**To target another OU:**

1. Find the OU ID:

   ```bash
   aws organizations list-roots --query 'Roots[].Id'
   aws organizations list-organizational-units-for-parent --parent-id <rootOrOuId> \
     --query 'OrganizationalUnits[].[Id,Name]' --output table
   ```

2. Add it to `memberRoleTargets` in `config/<env>.json`. To cover every account, use the root ID (`r-...`) on its own.
3. Validate and deploy:

   ```bash
   npm run verify
   npx cdk diff --all -c env=<env>
   npx cdk deploy --all -c env=<env> --require-approval broadening
   ```

4. Check the new stack instances reach `CURRENT`:

   ```bash
   aws cloudformation list-stack-instances --stack-set-name CaseInsights-MemberRole-<uniqueId> \
     --call-as SELF --query 'Summaries[].[Account,OrganizationalUnitId,Status,StackInstanceStatus.DetailedStatus]' \
     --output table
   ```

5. Start a run by hand if you do not want to wait for the schedule.

Remember that accounts also need Business or Enterprise Support; accounts without it are skipped and counted in `AccountsSkippedNoSupportPlan`. The management account never receives the role (service-managed StackSets do not deploy to it) and is always excluded from collection.

If two deployments of the solution (for example `dev` and `prod`) target the same accounts, give them different `memberRoleName` values. Both StackSets otherwise try to create a role with the same name in each account, and the second one fails.

## Bedrock throttling and quota increases

**Signs:** `BedrockThrottles` above zero for several periods, `Case analysis failed` log entries with `ThrottlingException`, rising `BedrockLatency`, and failed cases in the DLQ.

**How the pipeline limits its own load:**

- Each of the three Bedrock functions has reserved concurrency equal to `bedrockMaxConcurrency` (default 2), so at most that many calls of each kind run at once.
- Start Step Function consumes the summary queue with a maximum concurrency of `max(2, bedrockMaxConcurrency)`.
- The SDK retries throttled calls up to three times (adaptive mode), then the task raises `ThrottlingException`, which Step Functions retries six more times with exponential backoff starting at 10 seconds, capped at 5 minutes, with full jitter.

**Diagnose:** compare the `case-analysis` `BedrockThrottles` metric with the `AWS/Bedrock` `InvocationThrottles` metric. If Bedrock throttles while the pipeline is idle, other workloads in the account share the same quota.

**Check your quotas:**

```bash
aws service-quotas list-service-quotas --service-code bedrock \
  --query "Quotas[?contains(QuotaName, 'Claude Haiku 4.5') || contains(QuotaName, 'Claude Sonnet 4.5')].[QuotaName,QuotaCode,Value]" \
  --output table
```

The relevant quotas are the requests-per-minute and tokens-per-minute quotas for global cross-Region inference on your configured model. One case uses at least three calls (more when a summary needs a corrective retry or a classification is invalid), with roughly the case conversation length in input tokens for the summary call.

**Fix:**

1. For a short burst (for example the first run), do nothing: the retries absorb it, and any failed cases can be redriven.
2. For sustained throttling, request a quota increase:

   ```bash
   aws service-quotas request-service-quota-increase --service-code bedrock \
     --quota-code <QuotaCode> --desired-value <value>
   ```

3. Only after the quota is raised, increase `bedrockMaxConcurrency` in `config/<env>.json` (1 to 50) and deploy. Raising concurrency without quota headroom only produces more throttles.
4. Redrive the failed cases (see [DLQ redrive](#dlq-redrive)).

Reserved concurrency comes out of the account's Lambda concurrency quota: the solution reserves `3 x bedrockMaxConcurrency` for the pipeline plus 20 for the MCP server, and Lambda always keeps 100 unreserved. Check the account limit with `aws lambda get-account-settings --query 'AccountLimit.ConcurrentExecutions'` before raising `bedrockMaxConcurrency`.

## Changing the model

Only two model IDs are approved, and `cdk synth` rejects anything else:

| Model | `bedrockModelId` |
|-------|------------------|
| Claude Haiku 4.5 (default) | `global.anthropic.claude-haiku-4-5-20251001-v1:0` |
| Claude Sonnet 4.5 | `global.anthropic.claude-sonnet-4-5-20250929-v1:0` |

The IAM policies allow invoking only the configured model through its global inference profile, allow the automatic Marketplace subscription only for these two products, and deny every other model.

To switch:

1. Check the model and its global cross-Region inference profile are available in your Region (`aws bedrock list-inference-profiles --query "inferenceProfileSummaries[?inferenceProfileId=='<modelId>'].status"`), and that your Bedrock quotas for it are adequate. Sonnet is slower and more expensive than Haiku; see [cost.md](cost.md).
2. Set `bedrockModelId` in `config/<env>.json`, then run `npm run verify` and `npx cdk deploy --all -c env=<env>`. The pipeline functions and the MCP server pick up the new model.
3. Start a run by hand, or wait for the schedule, and check the first new records:

   ```sql
   SELECT model_id, prompt_version, count(*) FROM case_summary GROUP BY 1, 2;
   ```

   The first invocation of a model triggers its Marketplace subscription, which can take a few minutes; failures during that window land in the failed-cases DLQ and can be redriven.

Existing records keep the model that produced them (`Model_Id`). To reanalyse them with the new model, use the reprocess script (see [prompts.md](prompts.md#reprocessing-historical-cases)). Run the live prompt regression tests against the new model before switching production: `BEDROCK_MODEL_ID=<modelId> npm run test:prompts:live`.

## Recovering from a failed deployment

### Stack in `UPDATE_ROLLBACK_FAILED`

CloudFormation could not roll back an update, usually because a resource was changed or deleted outside CloudFormation.

```bash
aws cloudformation describe-stack-events --stack-name <stackName> \
  --query "StackEvents[?ResourceStatus=='UPDATE_FAILED'].[LogicalResourceId,ResourceStatusReason]" --output table
aws cloudformation continue-update-rollback --stack-name <stackName>
```

If the rollback fails again on the same resource, fix the resource by hand if you can, or skip it (CloudFormation then marks it as rolled back without changing it):

```bash
aws cloudformation continue-update-rollback --stack-name <stackName> --resources-to-skip <LogicalResourceId>
```

Then run `npx cdk deploy --all -c env=<env>` again. Stack names are `CaseInsightsCoreStack-<uniqueId>`, `CaseInsightsAnalyticsStack-<uniqueId>`, `CaseInsightsMcpStack-<uniqueId>` and `CaseInsightsMemberRoleStackSet-<uniqueId>`.

### Stack in `ROLLBACK_COMPLETE` after a first deployment

A stack that failed on creation cannot be updated. Delete it, fix the cause from the stack events, and deploy again:

```bash
aws cloudformation delete-stack --stack-name <stackName>
aws cloudformation wait stack-delete-complete --stack-name <stackName>
```

### StackSet operation failures

The `CaseInsightsMemberRoleStackSet-<uniqueId>` stack can succeed while individual accounts fail (up to 10% failure tolerance per operation). Find the failures:

```bash
aws cloudformation list-stack-set-operations --stack-set-name CaseInsights-MemberRole-<uniqueId> \
  --call-as SELF --query 'Summaries[0:5].[OperationId,Action,Status,StatusReason]' --output table
aws cloudformation list-stack-set-operation-results --stack-set-name CaseInsights-MemberRole-<uniqueId> \
  --operation-id <OperationId> --call-as SELF \
  --query "Summaries[?Status=='FAILED'].[Account,StatusReason]" --output table
```

| Reason | Fix |
|--------|-----|
| `Support-Case-Analysis-Role already exists` | A role with that name already exists in the account (from an older version of this solution, or a second deployment). Delete the old role, or set a different `memberRoleName`, then retry. |
| Access denied creating the role | An SCP blocks `iam:CreateRole` or the StackSets execution role in that account. Exempt `stacksets-exec-*` roles in the SCP. |
| Account suspended or closing | Expected; the instance is removed when the account leaves the Organization. |

To retry failed instances without other changes:

```bash
aws cloudformation update-stack-instances --stack-set-name CaseInsights-MemberRole-<uniqueId> \
  --deployment-targets OrganizationalUnitIds=<ouId> --regions <region> --call-as SELF
```

Use the same Region as `region` in your config; the role is global, so the StackSet deploys to one Region only. The StackSet uses `callAs: SELF`, so run these commands in the management account.

### Name conflicts with retained resources

In `prod`, the KMS key, the S3 buckets and the idempotency table (`CaseInsights-Idempotency-<uniqueId>`) are retained when a stack is deleted. Their names are derived from `uniqueId`, so deploying again with the same `uniqueId` after a teardown fails with errors such as `ci-<uniqueId>-processed-<managementAccountId>-<region> already exists` or `Table already exists: CaseInsights-Idempotency-<uniqueId>`.

Choose one:

- **Keep the old data and start fresh:** deploy with a new `uniqueId`. The old resources remain until you delete them.
- **Remove the retained resources:** empty and delete the buckets (they are versioned, so delete all object versions), disable deletion protection on and delete the table, and schedule the key for deletion. [installation.md](installation.md) describes the teardown steps.

### Cross-stack reference errors

The member-role, analytics and MCP stacks import values (role ARNs, bucket names, the KMS key) from the core stack through CloudFormation exports. A code change that replaces one of those resources can fail with `Export ... cannot be updated as it is in use by ...`, because CloudFormation will not change an export while another stack imports it. Normal configuration changes do not do this.

Use the standard CDK two-step fix: in `lib/stacks/core-stack.ts`, keep the old export alive for one deployment with `this.exportValue(<old value>)`, deploy all stacks (the dependants switch to the new export), then remove the `exportValue` call and deploy again. See [development.md](development.md) before changing resources that other stacks reference.
