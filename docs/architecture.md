# Architecture

This document describes how Case Insights is built: the stacks and constructs, the end-to-end data flow, the storage layout and record schema, and the main design decisions.

- [Overview diagram](#overview-diagram)
- [Stacks](#stacks)
- [Constructs](#constructs)
- [End-to-end data flow](#end-to-end-data-flow)
- [Analysis state machine](#analysis-state-machine)
- [S3 layout](#s3-layout)
- [Processed record schema](#processed-record-schema)
- [Key design decisions](#key-design-decisions)
- [Security considerations](#security-considerations)

## Overview diagram

![Case Insights architecture](images/architecture.png)

The same architecture as a Mermaid diagram (the numbers match the [data flow](#end-to-end-data-flow)):

```mermaid
flowchart LR
  subgraph Members["Member accounts (targeted OUs)"]
    MR["Support-Case-Analysis-Role<br/>support:DescribeCases<br/>support:DescribeCommunications"]
  end

  subgraph Mgmt["Management account"]
    subgraph Core["CaseInsightsCoreStack"]
      SCH["EventBridge Scheduler<br/>00:00 UTC"] -->|1| AL["Account Lookup"]
      AL -->|"accounts.json"| AB[("Account-list bucket")]
      AB -->|"2: S3 event via EventBridge"| AR["Account Reader"]
      AR --> Q1[["Active-accounts queue"]]
      Q1 -->|3| CR["Case Retrieval"]
      CR --> RAW[("Raw bucket")]
      CR --> Q2[["Annotation queue"]]
      Q2 -->|4| CA["Case Annotation"]
      CA --> RAW
      CA --> Q3[["Summary queue"]]
      Q3 -->|5| SSF["Start Step Function"]
      SSF --> SM{{"6: CaseAnalysis state machine"}}
      SM <--> BR["Amazon Bedrock<br/>Claude Haiku 4.5"]
      SM --> PROC[("Processed bucket")]
      SM -. failure .-> DLQ[["Summary DLQ<br/>(failed cases)"]]
      CL["7: Case Cleanup<br/>22:00 UTC"] -. stale folders .-> RAW
      DDB[("DynamoDB<br/>idempotency")]
      CR -.-> DDB
      CA -.-> DDB
      SSF -.-> DDB
      OBS["CloudWatch dashboard,<br/>alarms, SNS topic"]
    end

    subgraph SS["CaseInsightsMemberRoleStackSet"]
      STK["Service-managed StackSet<br/>auto-deployment"]
    end

    subgraph An["CaseInsightsAnalyticsStack (optional)"]
      CRW["Glue crawler<br/>09:00 UTC"] --> GL[("Glue table<br/>case_summary")]
      ATH["Athena workgroup"] --> GL
    end

    subgraph Mc["CaseInsightsMcpStack (optional)"]
      API["API Gateway /mcp<br/>IAM auth + WAF"] --> MCP["MCP Server"]
    end
  end

  STK -. deploys role .-> MR
  CR -->|AssumeRole| MR
  CA -->|AssumeRole| MR
  PROC -->|8| CRW
  MCP --> ATH
  MCP --> BR
  USER["Kiro or Claude Desktop<br/>via mcp_aws_client.py"] -->|SigV4| API
  ANALYST["Analysts: Athena, QuickSight, CSV"] --> ATH
```

The PNG is generated from `docs/images/architecture.svg`. If you change the architecture, update the SVG and regenerate the PNG, for example with a headless browser:

```bash
google-chrome --headless=new --disable-gpu --hide-scrollbars --window-size=1600,1000 \
  --screenshot=docs/images/architecture.png "file://$PWD/docs/images/architecture.svg"
```

## Stacks

The CDK app (`bin/case-insights.ts` and `lib/app.ts`) creates up to four stacks in the management account. All share the same `env` (`managementAccountId` and `region`), tags and cdk-nag checks.

| Stack | Constructs | Always deployed | Purpose |
|-------|------------|-----------------|---------|
| `CaseInsightsCoreStack-<id>` | `DataStores`, `CaseInsightsLayers`, `AccountDiscovery`, `CaseCollection`, `CaseAnalysis`, `Observability` | Yes | The pipeline, storage, encryption key and observability |
| `CaseInsightsMemberRoleStackSet-<id>` | StackSet with the template from `member-role-template.ts` | Yes | Deploys the member-account role to the targeted OUs |
| `CaseInsightsAnalyticsStack-<id>` | `Analytics` | When `enableAnalytics` is `true` | Glue Data Catalog, crawler and Athena workgroup |
| `CaseInsightsMcpStack-<id>` | `CaseInsightsLayers`, `McpServer` | When `enableMcp` is `true` (needs analytics) | The MCP API and server |

The stacks pass values through typed props, which the CDK turns into cross-stack references. [resources.md](resources.md) lists every resource and dependency.

## Constructs

The L3 constructs in `lib/constructs/` each own one part of the solution.

| Construct | File | What it creates |
|-----------|------|-----------------|
| `DataStores` | `data-stores.ts` | The KMS key; the access-logs, account-list, raw and processed buckets with their lifecycle rules; the DynamoDB idempotency table |
| `AccountDiscovery` | `account-discovery.ts` | Account Lookup function and its schedule, the EventBridge rule on new account lists, Account Reader function, and the active-accounts queue with its DLQ |
| `CaseCollection` | `case-collection.ts` | Case Retrieval and Case Annotation functions, the annotation and summary queues with DLQs, and Case Cleanup with its schedule |
| `CaseAnalysis` | `case-analysis.ts` | The five task functions, the `CaseAnalysis-<id>` state machine and its log group, and Start Step Function |
| `Analytics` | `analytics.ts` | Glue database, `case_summary` table, security configuration, crawler and its role and log group, Athena workgroup and results bucket |
| `McpServer` | `mcp-server.ts` | MCP Lambda function, REST API, resource policy, request model and validator, access and execution logs, the auth-failure metric filter and the WAF web ACL |
| `Observability` | `observability.ts` | SNS alarm topic and optional email subscription, every alarm, and the `CaseInsights-<id>` dashboard |

Supporting building blocks:

| File | Purpose |
|------|---------|
| `python-function.ts` | `CaseInsightsFunction`: a Python 3.12 ARM64 function with its own role, KMS-encrypted log group, X-Ray tracing, Powertools settings and the shared layers. Also defines `CaseInsightsLayers`, which builds the three layers (`Dependencies`, `Common`, `Templates`) using the bundling helpers in `lib/bundling.ts` (local `pip` bundling, falling back to Docker). |
| `queue-with-dlq.ts` | `QueueWithDlq`: an encrypted, TLS-only queue with a DLQ and a visibility timeout of six times its consumer's timeout |
| `lambda-schedule.ts` | `LambdaSchedule`: an EventBridge Scheduler schedule that invokes a function, with retries, a DLQ and KMS encryption |
| `bedrock-access.ts` | `grantBedrockInvoke`: the Bedrock invoke, marketplace subscription and deny statements for a role |
| `member-role-template.ts` | The CloudFormation template the StackSet deploys to member accounts |

The Lambda code is in `src/lambda/<function>/app.py`, with shared helpers in `src/lambda/common/` (role assumption, retries, S3 and SQS helpers, `get_existing_cases_batch`, Bedrock invocation, JSON extraction, the category lists and idempotency). The shared code and prompt templates are deployed as Lambda layers.

## End-to-end data flow

1. **Account Lookup** (scheduled, 00:00 UTC by default) pages through `organizations:ListAccounts`, keeps `ACTIVE` accounts, removes the management account, and writes `runs/<runId>/accounts.json` to the account-list bucket. `runId` is the UTC start time, for example `20261209T000000Z`. Metrics: `AccountsDiscovered`, `AccountsExcluded`.
2. **Account Reader** is triggered through EventBridge when the object is created. It sends one message per account (`accountId`, `accountName`, `runId`) to the active-accounts queue and publishes `AccountsQueued` and the `DailyRunHeartbeat` metric.
3. **Case Retrieval** (one account per invocation) assumes the member role, calls `support:DescribeCases` with resolved cases included for the last `lookbackMonths`, and keeps cases whose status is `resolved`. It lists the account's prefix in the processed and raw buckets to skip cases that are already processed or in flight, writes `data.json` for each new case to the raw bucket, and queues the case to the annotation queue. Accounts where the role is missing or access is denied, and accounts without Business or Enterprise Support (`SubscriptionRequiredException`), are skipped and counted (`AccountsSkippedNoRole`, `AccountsSkippedNoSupportPlan`) without failing the batch.
4. **Case Annotation** assumes the member role again, pages through `support:DescribeCommunications`, writes the whole conversation to `annotation.json` in the raw bucket, and queues the case to the summary queue.
5. **Start Step Function** reads the summary queue with an event source maximum concurrency of `max(2, bedrockMaxConcurrency)` and starts one execution per case, named `<accountId>-<displayId>-<runId>-a<attempt>`. Step Functions rejects a second execution with the same name, which is counted as `DuplicateExecutions`.
6. **The `CaseAnalysis-<id>` state machine** summarises and classifies the case with three Bedrock calls and writes the enriched record to the processed bucket (see [below](#analysis-state-machine)).
7. **Case Cleanup** runs separately (22:00 UTC by default). For each case folder in the raw bucket with no processed record whose newest object is older than `cleanupStaleAfterHours`, it deletes the folder so the next run retrieves the case again. Folders with a `failed.json` marker are kept for `failedRetentionDays` so that a DLQ redrive can still use the raw data. Metrics: `StaleCasesFound`, `StaleCasesDeleted`, `CleanupErrors`.
8. **The Glue crawler** (09:00 UTC by default) adds new `account_number` and `case_number` partitions to the `case_summary` table, so the case can be queried in Athena, through the MCP server, or from QuickSight. The CSV export reads the processed bucket directly.

Every SQS-triggered function uses Powertools idempotency, keyed on the message body and stored in DynamoDB for 24 hours, and reports batch item failures, so a duplicate message is not processed twice and one bad message doesn't fail the whole batch. Messages that keep failing move to the queue's DLQ after `dlqMaxReceiveCount` receives.

## Analysis state machine

```mermaid
stateDiagram-v2
  [*] --> CaseSummary
  CaseSummary --> RCAAnalysis
  RCAAnalysis --> LifecycleAnalysis
  LifecycleAnalysis --> UpdateCaseMetadata
  UpdateCaseMetadata --> CaseProcessed
  CaseProcessed --> [*]
  CaseSummary --> HandleFailure: Catch States.ALL
  RCAAnalysis --> HandleFailure: Catch States.ALL
  LifecycleAnalysis --> HandleFailure: Catch States.ALL
  UpdateCaseMetadata --> HandleFailure: Catch States.ALL
  HandleFailure --> CaseAnalysisFailed
  CaseAnalysisFailed --> [*]
```

| State | Function | What it does |
|-------|----------|--------------|
| `CaseSummary` | `Lambda-CaseSummary-<id>` | Bedrock call 1: turns `annotation.json` into a 600–650 character plain-prose summary, with up to three attempts using corrective prompts if the length or format is wrong |
| `RCAAnalysis` | `Lambda-RCAAnalysis-<id>` | Bedrock call 2: classifies the summary into exactly one RCA category and returns `{RCA_Category, RCA_Reason}` |
| `LifecycleAnalysis` | `Lambda-LifecycleAnalysis-<id>` | Bedrock call 3: classifies the summary into exactly one resilience-lifecycle category and returns `{Lifecycle_Category, Lifecycle_Reason}` |
| `UpdateCaseMetadata` | `Lambda-UpdateCaseMetadata-<id>` | Merges the raw `data.json` with the results and writes the processed record in one `PutObject` |
| `HandleFailure` | `Lambda-HandleFailure-<id>` | Writes `failed.json` to the raw folder and sends the case to the summary DLQ with an incremented attempt number |

- **Retries.** Every task retries `ThrottlingException`, `ServiceUnavailableException` and `Lambda.TooManyRequestsException` up to 6 times, starting at 10 seconds and doubling up to 5 minutes, with full jitter. Lambda service errors and task timeouts are retried 3 times. The Bedrock client also retries in-process (adaptive mode, three attempts).
- **Defensive parsing.** Model output has markdown fences stripped, the first complete JSON object is extracted by brace counting, and the category is checked against the allowed list. An invalid category gets one corrective retry; after that, the case is marked `Unclassified`.
- **No half-written records.** Only `UpdateCaseMetadata` writes to the processed bucket, as its last action. A failure in any earlier state leaves the processed bucket untouched.
- **Settings.** Standard workflow, 45-minute timeout, X-Ray tracing, encryption with the solution key, logging at level `ALL` without execution data.

Prompts are loaded from the templates layer at `/opt/templates/`. The template version from `src/templates/manifest.json` is stored in each record as `Prompt_Version`. [prompts.md](prompts.md) describes the prompts and taxonomies.

## S3 layout

| Bucket | Key layout |
|--------|------------|
| `ci-<id>-acctlist-<account>-<region>` | `runs/<runId>/accounts.json` |
| `ci-<id>-raw-<account>-<region>` | `account_number=<accountId>/case_number=<displayId>/data.json` (case metadata) |
| | `account_number=<accountId>/case_number=<displayId>/annotation.json` (conversation) |
| | `account_number=<accountId>/case_number=<displayId>/failed.json` (only after a failure) |
| `ci-<id>-processed-<account>-<region>` | `account_number=<accountId>/case_number=<displayId>/data.json` (enriched record) |
| `ci-<id>-athena-<account>-<region>` | `results/` (Athena query results) |
| `ci-<id>-accesslogs-<account>-<region>` | `<purpose>/` (server access logs for each bucket, for example `raw/`) |

The `key=value` folder names are Hive-style partitions, so Athena and Glue read `account_number` and `case_number` as partition columns.

## Processed record schema

Each processed `data.json` is one JSON object with these fields. Glue exposes them as lowercase string columns of the `case_summary` table, plus the partition columns `account_number` and `case_number`.

| Field | Source | Description |
|-------|--------|-------------|
| `caseId` | Support API | Full case ID, in the form `case-<accountId>-<year>-<suffix>` |
| `displayId` | Support API | Case number shown in the Support Center |
| `subject` | Support API | Case subject |
| `serviceCode` | Support API | Service the case was raised against |
| `categoryCode` | Support API | Case category |
| `severityCode` | Support API | Severity, for example `low`, `normal`, `high`, `urgent`, `critical` |
| `submittedBy` | Support API | Email address of the submitter |
| `timeCreated` | Support API | Case creation time (ISO 8601, UTC) |
| `Case_Retrieval_Date` | Pipeline | When the case was retrieved |
| `Case_Summary` | Bedrock call 1 | 600–650 character plain-prose summary |
| `RCA_Category` | Bedrock call 2 | One RCA category, or `Unclassified` |
| `RCA_Reason` | Bedrock call 2 | Short reason for the RCA category |
| `RCA_Retrieval_Date` | Pipeline | When the RCA classification was made |
| `Lifecycle_Category` | Bedrock call 3 | One resilience-lifecycle category, or `Unclassified` |
| `Lifecycle_Reason` | Bedrock call 3 | Short reason for the lifecycle category |
| `Lifecycle_Retrieval_Date` | Pipeline | When the lifecycle classification was made |
| `Model_Id` | Pipeline | Bedrock model ID used |
| `Prompt_Version` | Templates manifest | Version of the prompt templates used |

[athena.md](athena.md) shows the table definition and example queries.

## Key design decisions

### SQS between stages

Each stage is a separate Lambda function connected to the next by an SQS queue with its own DLQ.

- **Isolation.** A failure for one account or one case affects only that message. It is retried, then moved to a DLQ, without holding up the rest of the run.
- **Back-pressure.** Bedrock is the slowest and most rate-limited dependency. The summary queue buffers work while Start Step Function drains it at a controlled rate, so a large backlog never exceeds the Bedrock quota.
- **Independent scaling.** Account retrieval runs one account per invocation (the Support API is paged and can be slow); annotation runs in small batches; the analysis start runs in larger batches with a concurrency cap.
- **Recovery.** Every stage can be redriven from its DLQ with `scripts/redrive-dlq.sh`, and the idempotency layer makes redrives and duplicate deliveries safe.

### Three Bedrock calls

The summary, the RCA classification and the lifecycle classification are separate calls instead of one large prompt.

- **Quality.** Each prompt has one job and a short, specific instruction set. Classifying the summary, rather than the whole conversation, gives the classifiers a clean, consistent input.
- **Validation and retries.** Each output is validated on its own (summary length and format, one category from the allowed list) and retried with a corrective prompt only when needed, without regenerating the other outputs.
- **Cost.** Only the first call reads the full conversation. The classification calls read a 650-character summary, so they are cheap.
- **Customisation.** Teams can change one taxonomy and its template without touching the others; see [prompts.md](prompts.md).

### Step Functions for the analysis

A Standard workflow per case gives built-in retries with back-off and jitter on Bedrock throttling, a Catch path to the failure handler, a visual execution history for each case, and duplicate protection through unique execution names.

### Service-managed StackSet for member roles

- **No per-account work.** The role is deployed to every account in the targeted OUs from the management account in the same `cdk deploy`.
- **New accounts are covered.** Auto-deployment adds the role to accounts that join a targeted OU, and removes it from accounts that leave.
- **Consistent, auditable trust.** Every account gets the same minimal role, with the same trust policy, managed from source control.
- **The management account is excluded.** Service-managed StackSets never deploy to the management account, which matches the pipeline excluding it from collection.

### Other decisions

- **Exactly-once analysis.** Case Retrieval skips any case already in the processed bucket, so Bedrock is never invoked again for a processed case. Reprocessing is a deliberate, scripted action.
- **Templates as a layer.** Prompt templates ship in a Lambda layer built from `src/templates/`, so changing a template and running `cdk deploy` publishes a new layer version automatically.
- **Single source of truth for categories.** The RCA and lifecycle lists are defined once in `src/lambda/common/categories.py`. They are rendered into the templates' `{categories}` placeholder at run time, and used by the output validation, the MCP tool schemas and the generated taxonomy docs.
- **ARM64 and local bundling.** Functions run on Graviton for lower cost. Assets are bundled locally with `pip` for the Linux ARM64 platform from hash-pinned requirements, so no Docker or Finch is needed.
- **Optional stacks.** Analytics and the MCP server are separate stacks, so you can run the pipeline alone and add query interfaces later.

## Security considerations

- Case content can contain personal data. All data is encrypted at rest with a customer managed KMS key, buckets block public access and require TLS, and logs never include case content or Step Functions execution data.
- Every function has its own least-privilege role. The member-account role can only read support cases, and only the two retrieval roles from your Organization can assume it.
- The MCP API requires SigV4, limits callers to `mcpAllowedPrincipals` in your Organization, and is protected by AWS WAF, throttling, a 32 KB body limit, argument validation and a read-only SQL allowlist.
- Bedrock calls go through the global cross-Region inference profile, so inference may be served from other Regions. Data at rest stays in your account and Region.

[security.md](security.md) has the full threat model, encryption inventory, cdk-nag suppressions and shared-responsibility guidance, and [permissions.md](permissions.md) lists every IAM role.
