# Cost

This document explains what Case Insights costs to run, how the cost changes with case volume and MCP use, the cost controls built into the solution, and how to set up an AWS Budget. All figures are indicative, in US dollars, for the `us-east-1` Region, and based on public on-demand prices at the time of writing. Prices change; check the linked pricing pages or the [AWS Pricing Calculator](https://calculator.aws/) for your own estimate. Free tier allowances are not included unless stated.

- [Summary](#summary)
- [Cost model per service](#cost-model-per-service)
- [How costs scale](#how-costs-scale)
- [Built-in cost controls](#built-in-cost-controls)
- [Reducing cost further](#reducing-cost-further)
- [Setting up an AWS Budget](#setting-up-an-aws-budget)

## Summary

| Scenario | Assumptions | Indicative monthly cost |
|----------|-------------|-------------------------|
| Baseline | 100 new resolved cases per month, analytics and MCP on, about 1,000 MCP requests and 100 Bedrock-backed analyses | **about $15–25** |
| Without the MCP server | As above, `enableMcp: false` | about $6–15 |
| Large estate | 1,000 new cases per month, otherwise as the baseline | about $23–35 |

About half of the baseline is fixed cost that doesn't depend on case volume: the AWS WAF web ACL, the KMS key, the CloudWatch dashboard and alarms, and the daily Glue crawler run. Bedrock, Lambda and Step Functions costs grow linearly with the number of new cases. Athena and MCP costs depend on how often people query, not on how many cases are stored.

## Cost model per service

| Service | What drives the cost | Price used (us-east-1) | Baseline estimate |
|---------|----------------------|------------------------|-------------------|
| [AWS WAF](https://aws.amazon.com/waf/pricing/) | One web ACL with three rules (rate limit, body size, managed common rule set), plus requests | $5 per web ACL and $1 per rule per month; $0.60 per million requests | $8.00 |
| [Amazon CloudWatch](https://aws.amazon.com/cloudwatch/pricing/) | Up to 21 standard alarms; one dashboard; log ingestion and storage; custom metrics (billed per hour of use, and most are published only during the daily run) | $0.10 per alarm per month; $3 per dashboard per month; $0.50 per GB ingested; $0.30 per metric per month | $2.00–7.00 (lower end if the always-free allowance of 10 alarms and 3 dashboards applies) |
| [AWS Glue](https://aws.amazon.com/glue/pricing/) | One crawler run per day; each run is billed for at least 10 minutes | $0.44 per DPU-hour | $1.50–4.50 |
| [Amazon Bedrock](https://aws.amazon.com/bedrock/pricing/) (pipeline) | Three calls per new case: about 6,000 input and 400 output tokens in total, more for long case conversations or retries | Claude Haiku 4.5: about $1 per million input tokens and $5 per million output tokens | $1.00 (about $0.008 per case) |
| Amazon Bedrock (MCP) | `analyze_with_bedrock` and `analyze_case_summaries` calls; about 10,000 input and 1,000 output tokens each | As above | $1.00–2.00 |
| [AWS KMS](https://aws.amazon.com/kms/pricing/) | One customer managed key; requests from S3 (with Bucket Keys), SQS, Lambda, CloudWatch Logs and Step Functions | $1 per key per month; $0.03 per 10,000 requests | $1.00–1.50 |
| [AWS Lambda](https://aws.amazon.com/lambda/pricing/) | Daily runs (one Case Retrieval invocation per member account per day) plus a few invocations per new case; ARM64 | $0.20 per million requests; $0.0000133 per GB-second (ARM) | Under $0.50 |
| [AWS Step Functions](https://aws.amazon.com/step-functions/pricing/) | About 6–10 state transitions per case (Standard workflow) | $0.025 per 1,000 transitions | Under $0.05 |
| [Amazon SQS](https://aws.amazon.com/sqs/pricing/) | A few messages per account per day and per case | $0.40 per million requests | Under $0.05 |
| [Amazon EventBridge](https://aws.amazon.com/eventbridge/pricing/) | Two schedules and one S3 event per day | Scheduler: first 14 million invocations per month free | Under $0.01 |
| [Amazon DynamoDB](https://aws.amazon.com/dynamodb/pricing/) | On-demand idempotency writes and reads; point-in-time recovery on a very small table | $0.625 per million writes; $0.20 per GB-month for backups | Under $0.10 |
| [Amazon S3](https://aws.amazon.com/s3/pricing/) | A few KB per case in the raw and processed buckets; daily list requests; access logs | $0.023 per GB-month; $0.005 per 1,000 PUT and LIST requests | Under $0.25 |
| [Amazon API Gateway](https://aws.amazon.com/api-gateway/pricing/) | REST API requests | $3.50 per million requests | Under $0.01 |
| [Amazon Athena](https://aws.amazon.com/athena/pricing/) | Data scanned by MCP and analyst queries (10 MB minimum per query); the processed data is small | $5 per TB scanned | Under $0.10 |
| [AWS X-Ray](https://aws.amazon.com/xray/pricing/) | Traces from every function, the state machine and the API | First 100,000 traces per month free, then $5 per million | Under $0.25 |
| **Total** | | | **about $15–25** |

There is no charge for the AWS Support API calls, the StackSet or the member-account IAM roles. The AWS Business or Enterprise Support plans the member accounts need are not included.

Claude Sonnet 4.5 (`bedrockModelId: global.anthropic.claude-sonnet-4-5-20250929-v1:0`) costs about three times as much per token as Claude Haiku 4.5, so it roughly triples the Bedrock lines.

## How costs scale

| Driver | Effect |
|--------|--------|
| **New cases per month** | Bedrock (about $0.008 per case with Haiku 4.5), Lambda, Step Functions, SQS, KMS requests and S3 grow linearly. 1,000 cases add about $8–10 a month; 10,000 cases add about $80–100. |
| **Number of member accounts** | Each daily run invokes Case Retrieval once per account and calls `DescribeCases`, even when there are no new cases. This adds Lambda invocations and log volume, but stays under a dollar a month for hundreds of accounts. |
| **First run (backlog)** | The first run processes every resolved case in the last `lookbackMonths` (up to 12 months). Budget for a one-off Bedrock cost of about $0.008 per historical case with Haiku 4.5. |
| **Stored history** | Processed records are a few KB each and move to Infrequent Access after `processedIaTransitionDays`. Even 100,000 cases are well under 1 GB, so storage stays at cents per month. |
| **MCP and Athena use** | Each query is charged for at least 10 MB scanned, so query cost depends on how many queries are run rather than how many cases are stored. `analyze_with_bedrock` and `analyze_case_summaries` add Bedrock cost per call; analysing 200 summaries in one call is about 40,000 input tokens. |
| **Reprocessing** | `scripts/reprocess-cases.py` runs selected cases through Bedrock again at the same per-case cost. It shows how many cases it would reprocess and asks before queueing them; use `--dry-run` to see the count only. |

## Built-in cost controls

| Control | Configuration | Effect |
|---------|---------------|--------|
| Exactly-once analysis | Always on | Cases already in the processed bucket are never sent to Bedrock again, and idempotency prevents duplicate executions from duplicate messages. |
| Bedrock concurrency caps | `bedrockMaxConcurrency` | Limits parallel Bedrock calls and Step Functions starts, which keeps a large backlog from triggering throttling and retry costs. |
| Bounded model output | `bedrockMaxTokens` (default 1000) | Caps output tokens per call. |
| Bounded retries | Step Functions retry policy; summary and classification correction retries | Transient failures are retried a fixed number of times, then sent to a DLQ instead of looping. |
| Athena scan limit | `athenaBytesScannedCutoffBytes` (default 1 GiB) | Cancels any query in the workgroup that would scan more, including MCP queries. |
| MCP request limits | `mcpThrottleRateLimit`, `mcpThrottleBurstLimit`, `mcpWafRateLimit`, reserved concurrency 20, `max_rows` and `max_cases` limits on tools | Caps request rates and the size of each Bedrock analysis. |
| S3 lifecycle rules | `rawRetentionDays`, `processedIaTransitionDays`, fixed expiry for account lists, Athena results, access logs and old versions | Removes data you no longer need and moves processed records to a cheaper storage class. |
| Log retention | `logRetentionDays` | Limits CloudWatch Logs storage. |
| ARM64 Lambda | Always on | About 20% cheaper per GB-second than x86. |

## Reducing cost further

- Turn off the MCP server (`enableMcp: false`) if nobody uses it. This removes the WAF charge, which is the largest fixed cost.
- Shorten `logRetentionDays` and `rawRetentionDays` in non-production environments.
- Run the crawler less often if analysts don't need next-day data (`schedules.crawler`), or start it by hand.
- Use QuickSight SPICE imports instead of direct queries for dashboards, so dashboard views don't scan Athena.
- Delete dev deployments when you aren't using them; `environment: dev` deletes everything except the retained API Gateway logging role.

## Setting up an AWS Budget

Create a monthly budget that alerts you before the solution costs more than you expect. Two options are shown: one filtered by the solution's tags, and one for the whole management account.

### 1. Activate the cost allocation tag (tag-filtered budget only)

The stacks tag their resources with `Application`, `Environment` and `UniqueId`. Activate `UniqueId` as a cost allocation tag once; it can take up to 24 hours to appear in billing data.

```bash
aws ce update-cost-allocation-tags-status \
  --cost-allocation-tags-status TagKey=UniqueId,Status=Active
```

If the command reports that the tag key is not found, wait a day after the first deployment for the tag to appear, then run it again.

On-demand Bedrock model invocations are not attributed to resource tags, so a tag-filtered budget doesn't include model costs. Anthropic Claude usage on Bedrock is billed through AWS Marketplace, under a service name such as `Claude Haiku 4.5 (Amazon Bedrock Edition)`. Add a second budget for that service, or use the account-wide budget below.

### 2. Create the budget definition

Save as `budget.json`, replacing `<uniqueId>` and choosing a limit that leaves headroom over your expected cost:

```json
{
  "BudgetName": "CaseInsights-<uniqueId>",
  "BudgetLimit": { "Amount": "40", "Unit": "USD" },
  "TimeUnit": "MONTHLY",
  "BudgetType": "COST",
  "CostFilters": { "TagKeyValue": ["user:UniqueId$<uniqueId>"] }
}
```

For an account-wide budget, remove the `CostFilters` line (and the comma before it).

Save the alert settings as `notifications.json`. This sends an email when actual spend passes 80% of the limit and when forecast spend passes 100%:

```json
[
  {
    "Notification": {
      "NotificationType": "ACTUAL",
      "ComparisonOperator": "GREATER_THAN",
      "Threshold": 80,
      "ThresholdType": "PERCENTAGE"
    },
    "Subscribers": [{ "SubscriptionType": "EMAIL", "Address": "<budget-alert-email>" }]
  },
  {
    "Notification": {
      "NotificationType": "FORECASTED",
      "ComparisonOperator": "GREATER_THAN",
      "Threshold": 100,
      "ThresholdType": "PERCENTAGE"
    },
    "Subscribers": [{ "SubscriptionType": "EMAIL", "Address": "<budget-alert-email>" }]
  }
]
```

### 3. Create the budget

```bash
aws budgets create-budget --account-id <managementAccountId> \
  --budget file://budget.json \
  --notifications-with-subscribers file://notifications.json
```

To also track model usage separately, find the exact service name in Cost Explorer (group by **Service** after the first run), then create a second budget with that name in the filter and a different `BudgetName`:

```json
"CostFilters": { "Service": ["<model-service-name-from-cost-explorer>"] }
```

Check your budgets with:

```bash
aws budgets describe-budgets --account-id <managementAccountId> \
  --query 'Budgets[].[BudgetName,BudgetLimit.Amount,CalculatedSpend.ActualSpend.Amount]' --output table
```

Creating budgets needs `budgets:ModifyBudget` and `budgets:ViewBudget`; activating cost allocation tags needs `ce:UpdateCostAllocationTagsStatus`. You can also send budget alerts to the solution's SNS topic instead of email, but the topic is encrypted with the solution key, so you would first need to let AWS Budgets use the key.
