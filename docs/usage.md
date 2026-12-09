# Using Case Insights

This guide covers day-to-day use once the solution is deployed: what happens on each scheduled run, how to start a run by hand, how to read the dashboard, and how to analyse the results in Athena, Amazon QuickSight, CSV files and Kiro.

Commands use these placeholders:

| Placeholder | Meaning |
|-------------|---------|
| `<uniqueId>` | The `uniqueId` from your config file, for example `prod01`. |
| `<region>` | The deployment Region. |
| `<managementAccountId>` | The management account ID, where the solution runs. |
| `<accountId>` | A member account ID. |
| `<displayId>` | The case number shown in the AWS Support console. |

## Contents

- [What happens on each run](#what-happens-on-each-run)
- [Starting a run by hand](#starting-a-run-by-hand)
- [Following a run](#following-a-run)
- [Reading the dashboard](#reading-the-dashboard)
- [Analysing results](#analysing-results)
  - [Athena](#athena)
  - [Amazon QuickSight](#amazon-quicksight)
  - [CSV for Excel or Power BI](#csv-for-excel-or-power-bi)
  - [Kiro and other MCP clients](#kiro-and-other-mcp-clients)
  - [Reading a single record](#reading-a-single-record)
- [Reprocessing after a prompt change](#reprocessing-after-a-prompt-change)

## What happens on each run

Three schedules drive the solution. All times are UTC and can be changed through `schedules` in the config file (see [configuration.md](configuration.md)).

| Time (default) | Schedule | What it does |
|----------------|----------|--------------|
| 00:00 | `CaseInsights-AccountLookup-<uniqueId>` (EventBridge Scheduler) | Starts the daily run. |
| 09:00 | `case-insights-partition-crawler-<uniqueId>` (Glue crawler, only with `enableAnalytics`) | Adds the partitions for newly processed cases so they appear in Athena. |
| 22:00 | `CaseInsights-CaseCleanup-<uniqueId>` (EventBridge Scheduler) | Removes half-processed cases so the next run retries them. |

A daily run goes through these stages:

1. **Account Lookup** (`Lambda-AccountLookup-<uniqueId>`) lists the `ACTIVE` accounts in the Organization, leaves out the management account, and writes `runs/<runId>/accounts.json` to the account-list bucket. The run ID is the start time, for example `20260209T000000Z`.
2. **Account Reader** is triggered by that object and sends one message per account to the `CaseInsights-ActiveAccounts-<uniqueId>` queue.
3. **Case Retrieval** assumes the member role in each account and lists the cases created in the last `lookbackMonths` months (default 12). Only cases with status `resolved` are kept. Cases already in the processed bucket, or already in flight, are left alone, so a case is analysed only once. Accounts without Business or Enterprise Support, or without the member role, are skipped and counted rather than failing the run.
4. **Case Annotation** fetches the full conversation of each new case and stores it in the raw bucket.
5. **Start Step Function** starts one Step Functions execution per case.
6. The **state machine** makes three Bedrock calls: a 600 to 650 character summary, an RCA classification and a resilience lifecycle classification. **Update Case Metadata** then writes the enriched record to the processed bucket as `account_number=<accountId>/case_number=<displayId>/data.json`.
7. If a case fails after retries, it is written to the failed-cases DLQ (`CaseInsights-Summary-DLQ-<uniqueId>`) for a scripted redrive. See [runbook.md](runbook.md#dlq-redrive).

How long a run takes depends on how many new cases there are. The first run processes up to 12 months of history and can take several hours, because Bedrock calls run at most `bedrockMaxConcurrency` at a time. Later runs usually only see the cases resolved since the day before and finish in minutes.

For the full data flow and the reasons behind each stage, see [architecture.md](architecture.md).

## Starting a run by hand

You do not need to wait for the schedule, for example after the first deployment or after adding accounts.

```bash
# Start a run now
aws lambda invoke --function-name Lambda-AccountLookup-<uniqueId> --region <region> /dev/stdout
```

The response includes the run ID and the number of accounts found, for example:

```json
{"runId": "20260209T101500Z", "key": "runs/20260209T101500Z/accounts.json", "accountCount": 14, "excluded": {"management": 1, "notActive": 2}}
```

Wait for a run to finish before starting another. Cases that an earlier run has already queued are recognised as in flight and skipped, but if two runs retrieve the same account at the same moment, both can queue the same case and it is analysed twice. The second analysis simply overwrites the first record.

To make new results visible in Athena straight away instead of waiting for the 09:00 crawler:

```bash
aws glue start-crawler --name case-insights-partition-crawler-<uniqueId> --region <region>

# Wait until the state is READY and the last crawl SUCCEEDED
aws glue get-crawler --name case-insights-partition-crawler-<uniqueId> --region <region> \
  --query 'Crawler.[State,LastCrawl.Status]' --output text
```

## Following a run

The stack outputs hold the names you need. Fetch them once:

```bash
aws cloudformation describe-stacks --stack-name CaseInsightsCoreStack-<uniqueId> --region <region> \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output table
```

Then, while the run is in progress:

```bash
# Cases waiting for analysis
aws sqs get-queue-attributes --queue-url <SummaryQueueUrl> --region <region> \
  --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible

# Executions still running
aws stepfunctions list-executions --state-machine-arn <StateMachineArn> --region <region> \
  --status-filter RUNNING --query 'length(executions)'

# Executions that failed (the name is <accountId>-<displayId>-<runId>-a<attempt>)
aws stepfunctions list-executions --state-machine-arn <StateMachineArn> --region <region> \
  --status-filter FAILED --query 'executions[].name' --output text

# Cases waiting in the failed-cases DLQ
aws sqs get-queue-attributes --queue-url <FailedCasesDlqUrl> --region <region> \
  --attribute-names ApproximateNumberOfMessages
```

The run is finished when the summary queue is empty and no executions are running. To follow a single case through every stage, use the Logs Insights query in [logging.md](logging.md#one-cases-journey).

## Reading the dashboard

Open the dashboard from the `DashboardUrl` output of `CaseInsightsCoreStack-<uniqueId>`, or in the CloudWatch console under **Dashboards**, `CaseInsights-<uniqueId>`. It shows the last 7 days by default. After a run, check the widgets in this order:

1. **Accounts discovered and skipped.** `AccountsQueued` should equal `AccountsDiscovered`. Accounts skipped with `AccountsSkippedNoSupportPlan` are on Basic or Developer Support and are expected. A rise in `AccountsSkippedNoRole` means some accounts do not have the member role yet; see [runbook.md](runbook.md#adding-ous-or-accounts).
2. **Cases retrieved, processed and failed.** On a healthy day `CasesRetrieved`, `CasesAnnotated`, `ExecutionsStarted` and `CasesProcessed` are equal. `CasesAlreadyProcessed` grows over time and shows that cases are not analysed twice. `CasesFailed` above zero means cases are waiting in the failed-cases DLQ.
3. **Step Functions success rate.** Should be 100%.
4. **DLQ depth.** Should be zero for every queue. If not, follow [runbook.md](runbook.md#dlq-messages).
5. **Bedrock tokens and throttles.** Tokens drive most of the running cost. Throttles that persist mean you have reached the Bedrock quota; see [runbook.md](runbook.md#bedrock-throttling-and-quota-increases).
6. **Alarms.** Every tile should be green. Each alarm has a runbook entry.

The full list of widgets and what each metric means is in [monitoring.md](monitoring.md#dashboard).

## Analysing results

Each processed case is one record with the case metadata, a summary, an RCA category and reason, a lifecycle category and reason, and the model ID and prompt version used. The schema is in [athena.md](athena.md#table-schema), and the category definitions are in [prompts.md](prompts.md#taxonomies).

Case records contain the text of support conversations in summarised form, and the `submittedBy` field holds the email address of the person who opened the case. Treat exports and query results with the same care as the case data itself; see [security.md](security.md).

### Athena

With `enableAnalytics` set to `true` (the default), the processed bucket is available as the `case_summary` table in the `case_insights_<uniqueId>` Glue database. Run queries in the `CaseInsights-<uniqueId>` workgroup, which encrypts results and stops any query that scans more than `athenaBytesScannedCutoffBytes` (1 GiB by default).

1. Open the Athena console in `<region>` and choose **Query editor**.
2. Select workgroup `CaseInsights-<uniqueId>` and database `case_insights_<uniqueId>`.
3. Run a first query:

   ```sql
   SELECT rca_category, count(*) AS cases
   FROM case_summary
   GROUP BY rca_category
   ORDER BY cases DESC;
   ```

New cases appear only after the crawler has added their partitions. The table schema, partition handling, a library of example queries and the CLI equivalents are in [athena.md](athena.md). The permissions you need to query are in [permissions.md](permissions.md#querying-with-athena).

### Amazon QuickSight

QuickSight can read the same table through Athena. Setting up QuickSight access to the solution's buckets and KMS key is described in [installation.md](installation.md#optional-amazon-quicksight). Once that is done:

1. In QuickSight, create a dataset from **Athena**, choose workgroup `CaseInsights-<uniqueId>`, then database `case_insights_<uniqueId>` and table `case_summary`.
2. To get a proper date field, choose **Use custom SQL** and add a parsed timestamp, for example:

   ```sql
   SELECT *, try(from_iso8601_timestamp(timecreated)) AS created_at
   FROM case_summary
   ```

3. Import into SPICE and schedule a daily refresh after the crawler run, for example at 10:00 UTC with the default schedules.

Useful first visuals are RCA category by count, lifecycle category by service code, and cases per month split by severity. The example queries in [athena.md](athena.md#example-queries) show the same views in SQL.

### CSV for Excel or Power BI

If you do not use Athena, `scripts/generate_csv_insights.py` reads the processed bucket directly and writes one CSV row per case, with optional summary tables per RCA category, lifecycle category and service:

```bash
python3 -m venv .venv-scripts && source .venv-scripts/bin/activate
pip install -r scripts/requirements.txt
python3 scripts/generate_csv_insights.py --unique-id <uniqueId> --region <region> --summary-csvs
```

Options, required permissions, scheduling and import steps for Excel and Power BI are in [csv_export.md](csv_export.md).

### Kiro and other MCP clients

With `enableMcp` set to `true`, the MCP server lets Kiro (or another MCP client such as Claude Desktop) answer plain-language questions from the case data. The client runs `scripts/mcp_aws_client.py`, which signs each request with your AWS credentials. Your principal must be listed in `mcpAllowedPrincipals`.

Questions that work well:

- "Which services drive most of our cases?"
- "What is our top RCA category this quarter?"
- "Are incidents clustering on Mondays?"
- "Summarise last month's cases."
- "Which lifecycle practices would have prevented most of the EC2 cases in account 111122223333?"
- "How has the number of throttling cases changed month by month this year?"

The server exposes eight tools. Setup for Kiro and Claude Desktop, and a reference for every tool, are in [mcp-server-deployment.md](mcp-server-deployment.md).

### Reading a single record

Every processed case is a single JSON object in the processed bucket:

```bash
aws s3 cp \
  s3://ci-<uniqueId>-processed-<managementAccountId>-<region>/account_number=<accountId>/case_number=<displayId>/data.json - \
  --region <region>
```

The raw bucket holds the original case metadata (`data.json`) and the full conversation (`annotation.json`) under the same key layout. Raw objects expire after `rawRetentionDays` (90 by default); processed records are kept.

## Reprocessing after a prompt change

Cases are analysed once. After you change a prompt template, the categories or the model, existing records keep their old analysis until you reprocess them. Each record's `Prompt_Version` and `Model_Id` show what produced it. To reprocess a date range, use `scripts/reprocess-cases.py` as described in [prompts.md](prompts.md#reprocessing-historical-cases).
