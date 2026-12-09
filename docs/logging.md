# Logging

This guide describes where the solution writes logs, what a log entry looks like, what each stage logs, and the CloudWatch Logs Insights queries that answer the most common questions. For metrics and alarms, see [monitoring.md](monitoring.md).

## Contents

- [Log groups and retention](#log-groups-and-retention)
- [Structured log fields](#structured-log-fields)
- [What each stage logs](#what-each-stage-logs)
- [Common log patterns](#common-log-patterns)
- [CloudWatch Logs Insights queries](#cloudwatch-logs-insights-queries)

## Log groups and retention

Every log group is created by CDK, so retention and encryption are set from the start rather than by Lambda or Glue on first use. All of them:

- keep events for `logRetentionDays` days (default 90; CloudWatch only accepts the values listed in [configuration.md](configuration.md));
- are encrypted with the solution's customer-managed KMS key (`alias/case-insights-<uniqueId>`);
- are deleted when their stack is deleted (`RemovalPolicy.DESTROY`), in both dev and prod. Export anything you must keep for longer before you tear down.

| Log group | Stack | Written by | Format |
|-----------|-------|-----------|--------|
| `/aws/lambda/Lambda-AccountLookup-<uniqueId>` | Core | Account Lookup | Powertools JSON |
| `/aws/lambda/Lambda-AccountReader-<uniqueId>` | Core | Account Reader | Powertools JSON |
| `/aws/lambda/Lambda-CaseRetrieval-<uniqueId>` | Core | Case Retrieval | Powertools JSON |
| `/aws/lambda/Lambda-CaseAnnotation-<uniqueId>` | Core | Case Annotation | Powertools JSON |
| `/aws/lambda/Lambda-StartStepFunction-<uniqueId>` | Core | Start Step Function | Powertools JSON |
| `/aws/lambda/Lambda-CaseSummary-<uniqueId>` | Core | CaseSummary task | Powertools JSON |
| `/aws/lambda/Lambda-RCAAnalysis-<uniqueId>` | Core | RCAAnalysis task | Powertools JSON |
| `/aws/lambda/Lambda-LifecycleAnalysis-<uniqueId>` | Core | LifecycleAnalysis task | Powertools JSON |
| `/aws/lambda/Lambda-UpdateCaseMetadata-<uniqueId>` | Core | UpdateCaseMetadata task | Powertools JSON |
| `/aws/lambda/Lambda-HandleFailure-<uniqueId>` | Core | HandleFailure task | Powertools JSON |
| `/aws/lambda/Lambda-CaseCleanup-<uniqueId>` | Core | Case Cleanup | Powertools JSON |
| `/aws/vendedlogs/states/CaseAnalysis-<uniqueId>` | Core | Step Functions (`CaseAnalysis-<uniqueId>`) | Step Functions execution history events, level `ALL`, without execution data |
| `/aws-glue/crawlers-role/CaseInsights-PartitionCrawler-<uniqueId>-case-insights-<uniqueId>` | Analytics | Glue partition crawler | Glue crawler logs |
| `/aws/lambda/Lambda-McpServer-<uniqueId>` | MCP | MCP server | Powertools JSON |
| `/aws/apigateway/CaseInsights-Mcp-<uniqueId>/access` | MCP | API Gateway access logs, stage `v1` | Custom JSON (see below) |
| `API-Gateway-Execution-Logs_<restApiId>/v1` | MCP | API Gateway execution logs, level `ERROR`, data tracing off | API Gateway text |

Each Lambda function's role may write only to its own log group.

### What is deliberately not logged

Case content can contain customer PII, so the code avoids writing it to logs:

- Functions log case identifiers (`accountId`, `displayId`), counts, categories and error details, never the case subject, conversation, summary or reasons.
- Lambda events are not logged, except by Account Reader, whose event is an S3 object notification with a bucket name and key.
- The state machine logs at level `ALL` with `includeExecutionData: false`, so state inputs and outputs (which contain the summary) are not written.
- API Gateway execution logs have data tracing turned off, so request and response bodies (SQL and query results) are not logged.

Error messages and stack traces can still include fragments of data, for example a validation error that quotes an invalid message body. Treat all log groups as confidential.

## Structured log fields

All Lambda functions use Powertools for AWS Lambda (Python) `Logger` with `@logger.inject_lambda_context`, at log level `INFO` (`POWERTOOLS_LOG_LEVEL`). Each entry is one JSON object, so CloudWatch Logs Insights discovers its fields automatically.

| Field | Example | Notes |
|-------|---------|-------|
| `level` | `INFO`, `WARNING`, `ERROR` | |
| `location` | `process_account:140` | Function and line that logged the entry. |
| `message` | `Account processed` | Fixed text; see [What each stage logs](#what-each-stage-logs). |
| `timestamp` | `2025-06-02 00:00:41,120+0000` | UTC. |
| `service` | `case-retrieval` | `POWERTOOLS_SERVICE_NAME`; the three Bedrock functions share `case-analysis`. |
| `cold_start` | `true` | |
| `function_name` | `Lambda-CaseRetrieval-<uniqueId>` | |
| `function_memory_size` | `512` | |
| `function_arn` | `arn:aws:lambda:...` | |
| `function_request_id` | `c6af9ac6-...` | Matches the `RequestId` in Lambda `START`, `END` and `REPORT` lines. |
| `xray_trace_id` | `1-6650a1b2-...` | Present because tracing is active. Paste it into the X-Ray console to see the trace. |
| `correlation_id` | API Gateway request ID | MCP server only (`correlation_id_path="requestContext.requestId"`). Matches `requestId` in the access log. |
| `exception`, `exception_name`, `stack_trace` | | Added by `logger.exception(...)`. |

The functions do not use `append_keys`. Context such as `accountId`, `displayId`, `executionName`, `tool` or `reason` is passed per entry with `extra=...` and appears as top-level fields.

Unhandled exceptions are logged by the Lambda Python runtime, not by Powertools, as a plain text line that starts with `[ERROR]` followed by the exception type and message. Logs Insights shows these with `@message` only; they have no `level` or `function_name` field.

### API Gateway access log fields

The MCP API writes one JSON line per request to `/aws/apigateway/CaseInsights-Mcp-<uniqueId>/access`:

| Field | Source | Notes |
|-------|--------|-------|
| `requestId` | `$context.requestId` | Same as `correlation_id` in the MCP server log. |
| `requestTime` | `$context.requestTime` | |
| `httpMethod`, `resourcePath` | | Always `POST` and `/mcp` for valid calls. |
| `status` | `$context.status` | HTTP status, logged as a string. |
| `responseLength`, `integrationLatency` | | |
| `caller`, `userArn`, `accountId` | `$context.identity.*` | The signed-in principal, when the signature was valid. |
| `sourceIp` | `$context.identity.sourceIp` | |
| `errorType` | `$context.error.responseType` | For example `ACCESS_DENIED`, `MISSING_AUTHENTICATION_TOKEN`, `INVALID_SIGNATURE`, `EXPIRED_TOKEN`, `THROTTLED`, `BAD_REQUEST_BODY`, `WAF_FILTERED`. The `McpAuthFailures` metric counts the first four plus `UNAUTHORIZED`. |
| `errorMessage` | `$context.error.message` | |
| `wafStatus` | `$context.waf.status` | |

## What each stage logs

Messages below are quoted exactly as they appear in the `message` field.

| Stage (log group suffix) | Level | Message | Extra fields | When |
|--------------------------|-------|---------|--------------|------|
| Account Lookup (`AccountLookup`) | INFO | `Account list written` | `runId`, `key`, `accounts`, `management`, `notActive` | Each run, after `runs/<runId>/accounts.json` is written. |
| Account Reader (`AccountReader`) | INFO | the incoming event | | Every invocation (`log_event=True`). |
| | INFO | `Ignoring object` | `key` | An object that is not an `accounts.json` file was created under `runs/`. |
| | INFO | `Accounts queued` | `key`, `accounts` | After the account messages are sent. |
| Case Retrieval (`CaseRetrieval`) | WARNING | `Account skipped` | `accountId`, `reason` (`no-role` or `no-support-plan`), `detail` | The member role could not be assumed or used, or the account has no Business or Enterprise Support. |
| | INFO | `Account processed` | `accountId`, `resolvedCases`, `newCases`, `alreadyProcessed`, `inFlight` | After an account's new cases are stored and queued. |
| Case Annotation (`CaseAnnotation`) | INFO | `Case annotated` | `accountId`, `displayId`, `communications` | After the conversation is stored and the case is queued for analysis. |
| Start Step Function (`StartStepFunction`) | INFO | `Execution started` | `executionName`, `executionArn` | |
| | INFO | `Duplicate execution ignored` | `executionName` | An execution with this name already exists. |
| CaseSummary (`CaseSummary`) | INFO | `Summary generated` | `accountId`, `displayId`, `length`, `attempts`, `withinRange` | `withinRange: false` means the summary is outside 600-650 characters after three attempts. |
| RCAAnalysis (`RCAAnalysis`) | INFO | `RCA classified` | `displayId`, `category`, `attempts` | `attempts: 2` means the corrective retry was needed. |
| LifecycleAnalysis (`LifecycleAnalysis`) | INFO | `Lifecycle classified` | `displayId`, `category`, `attempts` | As above. |
| UpdateCaseMetadata (`UpdateCaseMetadata`) | INFO | `Case processed` | `accountId`, `displayId`, `rcaCategory`, `lifecycleCategory` | The enriched record is in the processed bucket. |
| HandleFailure (`HandleFailure`) | ERROR | `Case analysis failed` | `accountId`, `displayId`, `attempt`, `error`, `cause` | A task failed after its retries; the case was sent to the failed-cases DLQ. |
| Case Cleanup (`CaseCleanup`) | INFO | `Cleanup complete` | `scanned`, `stale`, `deleted`, `errors` | End of each daily run. |
| | ERROR | `Cleanup failed` | `accountId`, `displayId`, plus exception fields | Deleting one stale folder raised an exception. |
| | ERROR | `Some objects were not deleted` | `keys` | S3 `DeleteObjects` reported per-key errors. |
| MCP server (`McpServer`) | INFO | `Tool call` | `tool`, `durationMs` | A tool call succeeded. |
| | WARNING | `SQL rejected` | `tool`, `reason` | `query_athena` statement rejected by the allowlist. |
| | WARNING | `Tool failed` | `tool`, `reason` | Athena query failed or timed out, or the tool reported an error. |
| | ERROR | `Tool raised an unexpected error` | `tool`, plus exception fields | Bug or unexpected AWS error; the caller sees "Internal error; see the MCP server logs for this request ID." |

The SQS batch processor logs individual record failures at DEBUG level only, so a message that fails and is retried leaves no INFO-level trace other than the absence of its success message and, if the whole invocation fails, the runtime's `[ERROR]` line. To see record-level exceptions while investigating, temporarily set `POWERTOOLS_LOG_LEVEL` to `DEBUG` on the function (the next deployment resets it):

```bash
aws lambda get-function-configuration --function-name Lambda-CaseRetrieval-<uniqueId> \
  --query '{Variables: Environment.Variables}' > /tmp/env.json
# Edit /tmp/env.json so that "POWERTOOLS_LOG_LEVEL" is "DEBUG", then:
aws lambda update-function-configuration --function-name Lambda-CaseRetrieval-<uniqueId> \
  --environment file:///tmp/env.json
```

## Common log patterns

| You see | Meaning | Action |
|---------|---------|--------|
| `Account skipped` with `reason: no-support-plan` | `SubscriptionRequiredException`: the account is on Basic or Developer Support. | Expected. The account is counted in `AccountsSkippedNoSupportPlan` and the run continues. |
| `Account skipped` with `reason: no-role` and `detail` starting `Cannot assume arn:aws:iam::<account>:role/Support-Case-Analysis-Role` | The member role does not exist in that account, or its trust policy rejects the caller. | Check the StackSet instance for the account. See [troubleshooting.md](troubleshooting.md#permissions). |
| `Account skipped` with `reason: no-role` and an `AccessDeniedException` from `DescribeCases` | The role exists but cannot call the Support API, usually because of an SCP. | Allow `support:DescribeCases` and `support:DescribeCommunications` for the role in your SCPs. |
| `Account processed` with `newCases: 0` and `inFlight` above 0 | Some cases are already in the raw bucket from an earlier run and not yet processed. | Normal while a backlog drains. If it persists for more than a day, check the failed-cases DLQ. |
| `Duplicate execution ignored` | A message for the same case, run and attempt arrived twice. | Expected; de-duplication is working. |
| `Summary generated` with `withinRange: false` | The model could not produce a 600-650 character summary in three attempts. | The closest attempt is stored. Occasional cases are normal; many suggest a template problem (see [prompts.md](prompts.md)). |
| `RCA classified` or `Lifecycle classified` with `category: Unclassified` | The model returned an invalid category twice. | The reason field records why. Review the template if this happens often. |
| `Case analysis failed` with `error: ThrottlingException` | Bedrock throttled the task through all seven attempts. | See [runbook.md](runbook.md#bedrock-throttling-and-quota-increases), then redrive. |
| `Case analysis failed` with `error: Lambda.TooManyRequestsException` | The task function was at its reserved concurrency (`bedrockMaxConcurrency`) for the whole retry window, usually during a large backlog. | Redrive at a limited rate. See [runbook.md](runbook.md#step-functions-failures). |
| `Case analysis failed` with `error: States.Timeout` | A task exceeded its timeout (5 minutes for CaseSummary, 2 minutes for the classifiers). | Check Bedrock latency, then redrive. |
| `[ERROR] ConfigurationError: Environment variable ... is required` | A function is missing an environment variable. | Should not happen with a CDK deployment; redeploy, and check for manual changes. |
| `[ERROR] ValidationError: Invalid ... message` | A queue message or task input failed validation, for example a hand-crafted test message. | Fix or delete the message. It moves to the DLQ after `dlqMaxReceiveCount` receives. |
| `[ERROR] ... AccessDeniedException ... bedrock` | The function cannot invoke the model. | See [troubleshooting.md](troubleshooting.md#bedrock). |
| Access log `status: "403"` with `errorType: MISSING_AUTHENTICATION_TOKEN` | Unsigned request, or a request to a path other than `/v1/mcp`. | Use the SigV4 client; check `MCP_SERVER_URL`. |
| Access log `status: "403"` with `errorType: ACCESS_DENIED` | Signed, but the resource policy denied the principal. | Add the principal to `mcpAllowedPrincipals`. |
| Access log `status: "403"` with `errorType: WAF_FILTERED` | AWS WAF blocked the request. | See [troubleshooting.md](troubleshooting.md#mcp). |

## CloudWatch Logs Insights queries

Run these in the CloudWatch console (**Logs Insights**), selecting the log groups named above each query, or from the CLI:

```bash
aws logs start-query \
  --log-group-names "/aws/lambda/Lambda-CaseRetrieval-<uniqueId>" \
  --start-time $(date -u -d '-1 day' +%s) --end-time $(date -u +%s) \
  --query-string 'fields @timestamp, message | limit 20'
# Then: aws logs get-query-results --query-id <queryId>
```

On macOS, replace `date -u -d '-1 day' +%s` with `date -u -v-1d +%s`.

### Errors by function

Log groups: all `/aws/lambda/Lambda-*-<uniqueId>` groups (in the console, select them with the prefix `/aws/lambda/Lambda-`).

```text
fields @timestamp, @log, level, message, exception_name, @message
| filter level = "ERROR" or @message like /\[ERROR\]/ or @message like /Task timed out/
| stats count(*) as errors by @log
| sort errors desc
```

To see the latest errors themselves, replace the last two lines with `| sort @timestamp desc | limit 50`.

### Skipped accounts and why

Log group: `/aws/lambda/Lambda-CaseRetrieval-<uniqueId>`

```text
fields @timestamp, accountId, reason, detail
| filter message = "Account skipped"
| stats count(*) as skips, latest(detail) as lastDetail by accountId, reason
| sort reason, accountId
```

### One case's journey

Logs identify a case by its account ID and `displayId` (the case number shown in the Support console). If you only have the `caseId`, look up the `displayId` in Athena first (`SELECT displayid FROM case_summary WHERE caseid = '<caseId>'`).

Log groups: `Lambda-CaseAnnotation`, `Lambda-StartStepFunction`, `Lambda-CaseSummary`, `Lambda-RCAAnalysis`, `Lambda-LifecycleAnalysis`, `Lambda-UpdateCaseMetadata` and `Lambda-HandleFailure` for your `uniqueId`.

```text
fields @timestamp, @log, level, message, executionName, category, attempts, length, error, cause
| filter displayId = "<displayId>" or executionName like "<displayId>"
| sort @timestamp asc
```

Case Retrieval logs per account rather than per case. To confirm the case was seen, query `Lambda-CaseRetrieval-<uniqueId>` for `message = "Account processed" and accountId = "<accountId>"`. The execution name (`<accountId>-<displayId>-<runId>-a<attempt>`) leads to the execution in the Step Functions console.

### Failed cases in the last week

Log group: `/aws/lambda/Lambda-HandleFailure-<uniqueId>`

```text
fields @timestamp, accountId, displayId, attempt, error, cause
| filter message = "Case analysis failed"
| stats count(*) as failures, latest(cause) as lastCause by error
| sort failures desc
```

### Bedrock throttles

Log groups: `Lambda-CaseSummary`, `Lambda-RCAAnalysis` and `Lambda-LifecycleAnalysis` for your `uniqueId`.

```text
fields @timestamp, @log, @message
| filter @message like /ThrottlingException|TooManyRequestsException|ServiceUnavailableException/
| stats count(*) as throttles by bin(15m) as period, @log
| sort period asc
```

Compare with the `BedrockThrottles` metric and the Lambda `Throttles` metric of the same functions: the first is Bedrock refusing calls, the second is the reserved-concurrency cap.

### Slow Lambda invocations

Log groups: any `/aws/lambda/Lambda-*-<uniqueId>` groups.

```text
filter @type = "REPORT"
| stats count(*) as invocations, avg(@duration) as avgMs, pct(@duration, 95) as p95Ms,
        max(@duration) as maxMs, max(@maxMemoryUsed / 1024 / 1024) as maxMemoryMB by @log
| sort p95Ms desc
```

### Slow Step Functions executions

Log group: `/aws/vendedlogs/states/CaseAnalysis-<uniqueId>`

```text
fields @timestamp, execution_arn, type
| filter type in ["ExecutionStarted", "ExecutionSucceeded", "ExecutionFailed", "ExecutionTimedOut"]
| stats (max(@timestamp) - min(@timestamp)) / 1000 as seconds, latest(type) as outcome by execution_arn
| sort seconds desc
| limit 20
```

Long executions usually mean task retries caused by throttling. Open the execution in the console to see each retry.

### Summaries out of range and unclassified cases

Log groups: `Lambda-CaseSummary`, `Lambda-RCAAnalysis` and `Lambda-LifecycleAnalysis` for your `uniqueId`.

```text
fields @timestamp, message, displayId, length, attempts, category
| filter (message = "Summary generated" and @message like /"withinRange":false/) or category = "Unclassified"
| sort @timestamp desc
```

### MCP authentication failures

Log group: `/aws/apigateway/CaseInsights-Mcp-<uniqueId>/access`

```text
fields @timestamp, status, errorType, errorMessage, userArn, accountId, sourceIp, wafStatus
| filter status = "403" or status = "401"
| stats count(*) as failures by errorType, userArn, sourceIp
| sort failures desc
```

### MCP tool usage and rejected SQL

Log group: `/aws/lambda/Lambda-McpServer-<uniqueId>`

```text
fields @timestamp, correlation_id, level, message, tool, durationMs, reason
| filter message in ["Tool call", "SQL rejected", "Tool failed", "Tool raised an unexpected error"]
| stats count(*) as calls, avg(durationMs) as avgMs by tool, message
| sort calls desc
```

To connect a tool call to the caller, take its `correlation_id` and search the access log for `requestId = "<correlation_id>"`, which carries the `userArn`.
