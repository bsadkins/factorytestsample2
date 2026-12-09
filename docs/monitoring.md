# Monitoring

This guide describes the metrics, alarms, dashboard and tracing that the solution deploys, and how to route alarm notifications. For log groups and log queries, see [logging.md](logging.md). For what to do when an alarm fires, see [runbook.md](runbook.md).

All resources described here are created by the `Observability` construct (`lib/constructs/observability.ts`) in `CaseInsightsCoreStack-<uniqueId>`, except the MCP access-log metric filter, which lives in the MCP stack (`lib/constructs/mcp-server.ts`).

## Contents

- [Metrics](#metrics)
- [Alarms](#alarms)
- [Dashboard](#dashboard)
- [X-Ray tracing](#x-ray-tracing)
- [SNS notifications](#sns-notifications)
- [Recommended thresholds for production](#recommended-thresholds-for-production)

## Metrics

### Custom metrics (EMF)

Every function publishes custom metrics with Powertools for AWS Lambda (Python) in CloudWatch embedded metric format (EMF). They share these properties:

- Namespace: `CaseInsights/<uniqueId>` (set through `POWERTOOLS_METRICS_NAMESPACE`).
- Dimension: `service`, set from `POWERTOOLS_SERVICE_NAME`. The three Bedrock functions (CaseSummary, RCAAnalysis and LifecycleAnalysis) share the service name `case-analysis`.
- Unit: `Count`, except `BedrockLatency`, which is in `Milliseconds`.

| Metric | `service` dimension | Published by | Meaning |
|--------|---------------------|--------------|---------|
| `AccountsDiscovered` | `account-lookup` | Account Lookup | ACTIVE member accounts written to the account list (management account excluded). |
| `AccountsExcluded` | `account-lookup` | Account Lookup | Accounts left out of the list: the management account plus any account that is not ACTIVE. |
| `AccountsQueued` | `account-reader` | Account Reader | Account messages sent to the active-accounts queue. |
| `DailyRunHeartbeat` | `account-reader` | Account Reader | 1 each time an account list is fanned out. Drives the `DailyRunMissing` alarm. |
| `AccountsSkipped` | `case-retrieval` | Case Retrieval | Accounts skipped for any reason. |
| `AccountsSkippedNoRole` | `case-retrieval` | Case Retrieval | Skipped because the member role could not be assumed, or the Support API returned AccessDenied. |
| `AccountsSkippedNoSupportPlan` | `case-retrieval` | Case Retrieval | Skipped because the Support API returned `SubscriptionRequiredException` (no Business or Enterprise Support). |
| `CasesRetrieved` | `case-retrieval` | Case Retrieval | New resolved cases written to the raw bucket and queued for annotation. |
| `CasesAlreadyProcessed` | `case-retrieval` | Case Retrieval | Resolved cases skipped because they already exist in the processed bucket. |
| `CasesAnnotated` | `case-annotation` | Case Annotation | Case conversations stored and queued to the summary queue. |
| `ExecutionsStarted` | `start-step-function` | Start Step Function | `CaseAnalysis` executions started. |
| `DuplicateExecutions` | `start-step-function` | Start Step Function | Messages ignored because an execution with the same name already exists. |
| `BedrockLatency` | `case-analysis` | CaseSummary, RCAAnalysis, LifecycleAnalysis | Time taken by each successful `InvokeModel` call, in milliseconds. |
| `BedrockInputTokens` | `case-analysis` | as above | Input tokens reported by the model for each call. |
| `BedrockOutputTokens` | `case-analysis` | as above | Output tokens reported by the model for each call. |
| `BedrockThrottles` | `case-analysis` | as above | Calls that Bedrock still throttled after the SDK's own retries. Step Functions then retries the task. |
| `ClassificationRetries` | `case-analysis` | RCAAnalysis, LifecycleAnalysis | Classifications that needed the corrective retry prompt. |
| `CasesUnclassified` | `case-analysis` | RCAAnalysis, LifecycleAnalysis | Classifications stored as `Unclassified` after the corrective retry also failed. |
| `SummaryLengthOutOfRange` | `case-analysis` | CaseSummary | Summaries still outside 600-650 characters after three attempts. The closest attempt is stored. |
| `CasesProcessed` | `update-case-metadata` | UpdateCaseMetadata | Enriched records written to the processed bucket. |
| `CasesFailed` | `handle-failure` | HandleFailure | Cases that failed analysis and were sent to the failed-cases DLQ. |
| `StaleCasesFound` | `case-cleanup` | Case Cleanup | Raw case folders with no processed record that are older than their retention window. |
| `StaleCasesDeleted` | `case-cleanup` | Case Cleanup | Stale folders deleted, so the next run retries them. |
| `CleanupErrors` | `case-cleanup` | Case Cleanup | Stale folders that could not be deleted. |
| `McpToolCalls` | `mcp-server` | MCP server | `tools/call` requests received. |
| `McpToolErrors` | `mcp-server` | MCP server | Tool calls that failed (Athena query failure, tool error or unexpected exception). |
| `McpSqlRejected` | `mcp-server` | MCP server | `query_athena` statements rejected by the read-only SQL allowlist. |

One metric is not EMF:

| Metric | Dimensions | Source | Meaning |
|--------|-----------|--------|---------|
| `McpAuthFailures` | none | Metric filter `AuthFailureFilter` on the MCP access log group | API requests whose `errorType` is `ACCESS_DENIED`, `MISSING_AUTHENTICATION_TOKEN`, `INVALID_SIGNATURE`, `EXPIRED_TOKEN` or `UNAUTHORIZED`. |

The MCP server's `analyze_with_bedrock` and `analyze_case_summaries` tools call Bedrock without publishing `Bedrock*` metrics, so the `Bedrock*` metrics describe pipeline use only. Use the `AWS/Bedrock` namespace for total model use.

To list every custom metric that has been published:

```bash
aws cloudwatch list-metrics --namespace "CaseInsights/<uniqueId>" \
  --query 'Metrics[].[MetricName,Dimensions[0].Value]' --output table
```

### Built-in metrics worth watching

| Namespace | Metrics | Dimensions | Use |
|-----------|---------|------------|-----|
| `AWS/Lambda` | `Errors`, `Throttles`, `Duration`, `ConcurrentExecutions` | `FunctionName` = `Lambda-<Name>-<uniqueId>` | Function health. Throttles on the three Bedrock functions are expected under load, because their reserved concurrency equals `bedrockMaxConcurrency`. |
| `AWS/States` | `ExecutionsStarted`, `ExecutionsSucceeded`, `ExecutionsFailed`, `ExecutionsTimedOut`, `ExecutionsAborted`, `ExecutionTime` | `StateMachineArn` | `CaseAnalysis-<uniqueId>` workflow health and duration. |
| `AWS/SQS` | `ApproximateNumberOfMessagesVisible`, `ApproximateAgeOfOldestMessage` | `QueueName` = `CaseInsights-<Purpose>-<uniqueId>` or `CaseInsights-<Purpose>-DLQ-<uniqueId>` | Backlog and DLQ depth. |
| `AWS/Bedrock` | `Invocations`, `InvocationLatency`, `InvocationThrottles`, `InputTokenCount`, `OutputTokenCount` | `ModelId` | Account-wide model use, including MCP tool calls. |
| `AWS/ApiGateway` | `Count`, `4XXError`, `5XXError`, `Latency`, `IntegrationLatency` | `ApiName` = `CaseInsights-Mcp-<uniqueId>`, `Stage` = `v1` | MCP API traffic. |
| `AWS/WAFV2` | `AllowedRequests`, `BlockedRequests`, `CountedRequests` | `WebACL` = `CaseInsights-Mcp-<uniqueId>-webacl`, `Rule` = `CaseInsights-Mcp-<uniqueId>-rate-limit`, `-body-size` or `-common-rules`, `Region` | Requests blocked by the MCP web ACL. |
| `AWS/Athena` | `ProcessedBytes`, `TotalExecutionTime`, `QueryQueueTime` | `WorkGroup` = `CaseInsights-<uniqueId>` | Query cost and speed. The workgroup publishes these because `publishCloudWatchMetricsEnabled` is on. |
| `AWS/Scheduler` | `InvocationAttemptCount`, `TargetErrorCount`, `InvocationDroppedCount` | `ScheduleGroup` | EventBridge Scheduler deliveries for `CaseInsights-AccountLookup-<uniqueId>` and `CaseInsights-CaseCleanup-<uniqueId>`. |

## Alarms

Every alarm is named `CaseInsights-<uniqueId>-<Purpose>`, sends both its ALARM and OK transitions to the SNS topic `CaseInsights-Alarms-<uniqueId>`, and links to its entry in [runbook.md](runbook.md) in its description. Unless the table says otherwise, an alarm evaluates one 5-minute period (1 out of 1 datapoints) and treats missing data as not breaching.

| Alarm name | Metric | Statistic and period | Condition | Meaning | Runbook |
|------------|--------|----------------------|-----------|---------|---------|
| `CaseInsights-<uniqueId>-AccountLookupErrors` | `AWS/Lambda` `Errors`, `Lambda-AccountLookup-<uniqueId>` | Sum, 5 minutes | > 0 | Account Lookup failed, so the daily run did not start. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-AccountReaderErrors` | `Errors`, `Lambda-AccountReader-<uniqueId>` | Sum, 5 minutes | > 0 | The account list could not be read or fanned out. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-CaseRetrievalErrors` | `Errors`, `Lambda-CaseRetrieval-<uniqueId>` | Sum, 5 minutes | > 0 | An invocation of Case Retrieval failed outright (not a skipped account). | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-CaseAnnotationErrors` | `Errors`, `Lambda-CaseAnnotation-<uniqueId>` | Sum, 5 minutes | > 0 | An invocation of Case Annotation failed outright. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-StartStepFunctionErrors` | `Errors`, `Lambda-StartStepFunction-<uniqueId>` | Sum, 5 minutes | > 0 | An invocation of Start Step Function failed outright. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-CaseSummaryErrors` | `Errors`, `Lambda-CaseSummary-<uniqueId>` | Sum, 5 minutes | > 0 | Bedrock call 1 failed. Step Functions retries it. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-RCAAnalysisErrors` | `Errors`, `Lambda-RCAAnalysis-<uniqueId>` | Sum, 5 minutes | > 0 | Bedrock call 2 failed. Step Functions retries it. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-LifecycleAnalysisErrors` | `Errors`, `Lambda-LifecycleAnalysis-<uniqueId>` | Sum, 5 minutes | > 0 | Bedrock call 3 failed. Step Functions retries it. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-UpdateCaseMetadataErrors` | `Errors`, `Lambda-UpdateCaseMetadata-<uniqueId>` | Sum, 5 minutes | > 0 | The enriched record could not be written. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-HandleFailureErrors` | `Errors`, `Lambda-HandleFailure-<uniqueId>` | Sum, 5 minutes | > 0 | The failure handler itself failed, so a failed case may not have reached the DLQ. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-CaseCleanupErrors` | `Errors`, `Lambda-CaseCleanup-<uniqueId>` | Sum, 5 minutes | > 0 | The daily cleanup function failed. | [Lambda errors](runbook.md#lambda-errors) |
| `CaseInsights-<uniqueId>-StateMachineFailures` | `AWS/States` `ExecutionsFailed` + `ExecutionsTimedOut` + `ExecutionsAborted` (metric math) | Sum, 5 minutes | > 0 | At least one `CaseAnalysis` execution did not succeed. | [Step Functions failures](runbook.md#step-functions-failures) |
| `CaseInsights-<uniqueId>-ActiveAccountsDlqNotEmpty` | `AWS/SQS` `ApproximateNumberOfMessagesVisible`, `CaseInsights-ActiveAccounts-DLQ-<uniqueId>` | Maximum, 5 minutes | > 0 | An account message failed Case Retrieval `dlqMaxReceiveCount` times. | [DLQ messages](runbook.md#dlq-messages) |
| `CaseInsights-<uniqueId>-AnnotationDlqNotEmpty` | as above, `CaseInsights-Annotation-DLQ-<uniqueId>` | Maximum, 5 minutes | > 0 | A case message failed Case Annotation `dlqMaxReceiveCount` times. | [DLQ messages](runbook.md#dlq-messages) |
| `CaseInsights-<uniqueId>-FailedCasesDlqNotEmpty` | as above, `CaseInsights-Summary-DLQ-<uniqueId>` | Maximum, 5 minutes | > 0 | A case failed analysis (sent by HandleFailure), or a summary message failed Start Step Function `dlqMaxReceiveCount` times. | [DLQ messages](runbook.md#dlq-messages) |
| `CaseInsights-<uniqueId>-InvocationDlqNotEmpty` | as above, `CaseInsights-Invocation-DLQ-<uniqueId>` | Maximum, 5 minutes | > 0 | EventBridge Scheduler or the account-list EventBridge rule could not invoke its target. | [DLQ messages](runbook.md#dlq-messages) |
| `CaseInsights-<uniqueId>-CleanupErrors` | `CaseInsights/<uniqueId>` `CleanupErrors`, `service=case-cleanup` | Sum, 1 hour | > 0 | Case Cleanup could not delete one or more stale folders. | [Cleanup errors](runbook.md#cleanup-errors) |
| `CaseInsights-<uniqueId>-DailyRunMissing` | `CaseInsights/<uniqueId>` `DailyRunHeartbeat`, `service=account-reader` | Sum, 1 hour | < 1 for 24 out of 24 periods; missing data is breaching | No run has reached the fan-out stage in the last 24 hours. | [Daily run missing](runbook.md#daily-run-missing) |
| `CaseInsights-<uniqueId>-McpAuthFailures` | `CaseInsights/<uniqueId>` `McpAuthFailures` | Sum, 5 minutes | > `mcpAuthFailureAlarmThreshold` - 1 (so at least 10 by default) | Repeated unauthenticated or unauthorised calls to the MCP API. Only created when `enableMcp` is true. | [MCP auth failures](runbook.md#mcp-auth-failures) |
| `CaseInsights-<uniqueId>-Mcp5xxErrors` | `AWS/ApiGateway` `5XXError`, `ApiName=CaseInsights-Mcp-<uniqueId>`, `Stage=v1` | Sum, 5 minutes | > 0 | The MCP API returned server errors. Only created when `enableMcp` is true. | [MCP 5xx errors](runbook.md#mcp-5xx-errors) |
| `CaseInsights-<uniqueId>-McpServerErrors` | `AWS/Lambda` `Errors`, `Lambda-McpServer-<uniqueId>` | Sum, 5 minutes | > 0 | The MCP server function failed outright. Only created when `enableMcp` is true. | [Lambda errors](runbook.md#lambda-errors) |

Points to keep in mind:

- One failed case raises two alarms at once: `StateMachineFailures` (the execution ends in the `CaseAnalysisFailed` state) and `FailedCasesDlqNotEmpty` (HandleFailure has queued the case for redrive). Treat them as one incident.
- The SQS-triggered functions (Case Retrieval, Case Annotation and Start Step Function) report partial batch failures. A record that fails without failing the whole batch does not count as a Lambda error. It is retried by SQS and, after `dlqMaxReceiveCount` receives (default 3), it moves to the queue's DLQ, where the `*DlqNotEmpty` alarm catches it.
- Errors in the three Bedrock functions are often transient. Step Functions retries `ThrottlingException`, `ServiceUnavailableException` and `Lambda.TooManyRequestsException` up to six times with exponential backoff, so these alarms can fire for a case that later succeeds.
- `DailyRunMissing` uses a 24-hour window of hourly periods. It goes into ALARM roughly 24 hours after the last heartbeat, and returns to OK in the hour after the next successful fan-out. Straight after the first deployment it may report INSUFFICIENT_DATA until enough periods have been evaluated.
- The MCP alarms live in the core stack and refer to the MCP API and function by name, so they exist (and stay in OK) even before the MCP stack is deployed.

To see the current state of every alarm:

```bash
aws cloudwatch describe-alarms --alarm-name-prefix "CaseInsights-<uniqueId>-" \
  --query 'MetricAlarms[].[AlarmName,StateValue]' --output table
```

## Dashboard

The dashboard is named `CaseInsights-<uniqueId>`, defaults to a 7-day range, and is linked from the `DashboardUrl` output of `CaseInsightsCoreStack-<uniqueId>`. Widgets, from top to bottom:

| Widget | Contents | How to read it |
|--------|----------|----------------|
| Header (text) | Deployment name and a pointer to the runbook. | |
| Accounts discovered and skipped (bar, daily sums) | `AccountsDiscovered`, `AccountsExcluded`, `AccountsQueued`, `AccountsSkipped`, `AccountsSkippedNoRole`, `AccountsSkippedNoSupportPlan` | `AccountsQueued` should equal `AccountsDiscovered`. A steady `AccountsSkippedNoSupportPlan` is normal for accounts on Basic or Developer Support. A rise in `AccountsSkippedNoRole` usually means new accounts outside the StackSet targets or failed stack instances. |
| Cases retrieved, processed and failed (bar, daily sums) | `CasesRetrieved`, `CasesAlreadyProcessed`, `CasesAnnotated`, `ExecutionsStarted`, `CasesProcessed`, `CasesFailed`, `CasesUnclassified` | On a healthy day `CasesRetrieved`, `CasesAnnotated`, `ExecutionsStarted` and `CasesProcessed` match. `CasesAlreadyProcessed` grows as history accumulates and shows the de-duplication working. Any `CasesFailed` needs a redrive. |
| Bedrock latency (ms) | `BedrockLatency` average and p90, 5-minute periods | Summaries take longer than classifications. A sustained rise in p90 usually means throttling or a larger model. |
| Bedrock tokens and throttles | Left axis: `BedrockInputTokens`, `BedrockOutputTokens`. Right axis: `BedrockThrottles`, `ClassificationRetries` | Tokens drive Bedrock cost. Throttles above zero for more than a few periods mean you are at the Bedrock quota (see [runbook.md](runbook.md#bedrock-throttling-and-quota-increases)). Frequent classification retries suggest a prompt problem. |
| Step Functions success rate (%) | `100 * succeeded / (succeeded + failed)`, hourly. Shows 100 when nothing ran. | Should sit at 100. Dips line up with `CasesFailed`. |
| DLQ depth | `ApproximateNumberOfMessagesVisible` (maximum) for the `ActiveAccounts`, `Annotation`, `FailedCases` and `Invocation` DLQs | Should be zero. See [DLQ messages](runbook.md#dlq-messages). |
| Lambda errors | `Errors` for each of the eleven pipeline functions | Identifies which stage is failing. The MCP server function is not on this widget; it has its own alarm. |
| Cleanup (bar, daily sums) | `StaleCasesFound`, `StaleCasesDeleted`, `CleanupErrors` | A few stale cases per day are normal after transient failures. Found but not deleted means cleanup errors. |
| MCP requests and errors (only with `enableMcp`) | `Count`, `4XXError`, `5XXError`, and p90 `Latency` on the right axis | 4XX includes authentication failures, throttling (429) and WAF blocks. |
| MCP auth failures and tool calls (only with `enableMcp`) | `McpAuthFailures`, `McpToolCalls`, `McpToolErrors`, `McpSqlRejected` | Tool errors without auth failures usually mean Athena problems; see [troubleshooting.md](troubleshooting.md#mcp). |
| Alarms | Status of every alarm listed above | Red tiles link to the alarm. |

For a walk-through of reading the dashboard after a run, see [usage.md](usage.md#reading-the-dashboard).

## X-Ray tracing

Tracing is on for every component that supports it:

- **Lambda**: every function uses `Tracing.ACTIVE`. Powertools Tracer wraps each handler (`@tracer.capture_lambda_handler`) and key methods such as `list_active_accounts`, `process_account`, `process_case` and `start_execution` (`@tracer.capture_method`), and records AWS SDK calls (Organizations, STS, Support, S3, SQS, Step Functions, Bedrock, Athena) as subsegments. Each handler segment carries the `ColdStart` and `Service` annotations.
- **Step Functions**: the `CaseAnalysis-<uniqueId>` state machine has `tracingEnabled`, so each execution shows the four task states and their Lambda invocations, including retries.
- **API Gateway**: the MCP API's `v1` stage has tracing on, so an MCP request traces from API Gateway through the MCP Lambda to Athena or Bedrock.

To find traces, open the CloudWatch console, choose **X-Ray traces** then **Traces**, and filter, for example:

```text
annotation.Service = "case-analysis" AND fault = true
```

```text
service("Lambda-CaseRetrieval-<uniqueId>") AND responsetime > 60
```

Powertools Tracer records each handler's return value and any exception as trace metadata by default. CaseSummary returns the case summary text and the MCP server returns query results, so trace metadata can contain case content. Restrict access to X-Ray (`xray:BatchGetTraces`, `xray:GetTraceSummaries`) to the same people who may read the processed data. See [security.md](security.md) for the data classification.

## SNS notifications

Alarms publish to the SNS topic `CaseInsights-Alarms-<uniqueId>` (output `AlarmTopicArn`). The topic is encrypted with the solution's customer-managed KMS key and only accepts TLS connections. The key policy lets CloudWatch publish to it.

### Email (`alarmEmail`)

When `alarmEmail` is set in `config/<env>.json` (required when `environment` is `prod`), the stack subscribes that address to the topic. After the first deployment:

1. Look for an email from AWS Notifications with the subject "AWS Notification - Subscription Confirmation".
2. Choose **Confirm subscription**. Until you do, no alarm emails are delivered.
3. Check the subscription status:

   ```bash
   aws sns list-subscriptions-by-topic --topic-arn <AlarmTopicArn> \
     --query 'Subscriptions[].[Protocol,Endpoint,SubscriptionArn]' --output table
   ```

   A `SubscriptionArn` of `PendingConfirmation` means the link has not been used yet. Confirmation links expire after three days; to get a new one, remove `alarmEmail`, deploy, add it back and deploy again, or run `aws sns subscribe --topic-arn <AlarmTopicArn> --protocol email --notification-endpoint <alarmEmail>`.

To send a test notification:

```bash
aws cloudwatch set-alarm-state --alarm-name "CaseInsights-<uniqueId>-CleanupErrors" \
  --state-value ALARM --state-reason "Testing alarm notifications"
```

The alarm returns to its real state at its next evaluation, which sends an OK notification.

Use a distribution list rather than a personal address, so notifications survive staff changes. To add more recipients without changing the configuration, subscribe them directly:

```bash
aws sns subscribe --topic-arn <AlarmTopicArn> --protocol email --notification-endpoint <address>
```

Subscriptions added this way are not managed by CDK, so record them in your operational documentation.

### Slack or Microsoft Teams (optional)

To send alarms to a chat channel, use Amazon Q Developer in chat applications (formerly AWS Chatbot):

1. In the Amazon Q Developer in chat applications console, configure your Slack workspace or Microsoft Teams tenant.
2. Create a channel configuration, choose the target channel, and add the topic `CaseInsights-Alarms-<uniqueId>` in the Region you deployed to.
3. Give the channel's IAM role read-only permissions (for example the `CloudWatchReadOnlyAccess` managed policy) so alarm notifications render with graphs.
4. Run the test notification above and check that it arrives.

No change to the solution is needed: the service subscribes itself to the topic. You can also subscribe an incident management tool through an HTTPS endpoint subscription.

## Recommended thresholds for production

The defaults alarm on the first error, which suits a pipeline that runs once a day and processes a modest number of cases: every error is worth a look. For production:

| Area | Recommendation |
|------|----------------|
| Lambda, Step Functions and DLQ alarms | Keep the threshold at zero. Each one points at a case or account that needs attention. If transient Bedrock errors cause noise, raise the evaluation to 2 out of 3 periods on the three Bedrock function alarms only, rather than raising thresholds on the DLQ alarms. |
| `DailyRunMissing` | Keep as is. If you change `schedules.accountLookup` to run less than once a day, change the alarm's evaluation window to match. |
| `McpAuthFailures` | Set `mcpAuthFailureAlarmThreshold` in config to suit your MCP usage. 10 per 5 minutes catches misconfigured clients and probing without alerting on a single expired credential. |
| `Mcp5xxErrors` | Keep at zero. |
| Additional alarms to consider | `AWS/SQS` `ApproximateAgeOfOldestMessage` on `CaseInsights-Summary-<uniqueId>` above 21,600 seconds (6 hours), which shows a backlog that is not draining; `BedrockThrottles` sum above 50 in an hour; `CasesUnclassified` or `SummaryLengthOutOfRange` above a few per day, which suggest a prompt or model problem; `AWS/WAFV2` `BlockedRequests` on the web ACL; and `AWS/Lambda` `Throttles` on `Lambda-McpServer-<uniqueId>`, which hits its reserved concurrency of 20. |

Apart from `mcpAuthFailureAlarmThreshold`, alarm thresholds are set in code. To change them or add alarms, edit `lib/constructs/observability.ts` (use the private `alarm()` helper so the new alarm gets SNS actions and appears on the dashboard), add a runbook entry, update the CDK snapshot and deploy. See [development.md](development.md).
