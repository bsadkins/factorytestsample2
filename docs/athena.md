# Analysing cases with Athena

With `enableAnalytics` set to `true` (the default), `CaseInsightsAnalyticsStack-<uniqueId>` makes the processed bucket queryable in Amazon Athena. This guide covers what the stack creates, the table schema, how partitions are kept up to date, and a library of example queries.

## Contents

- [What the analytics stack creates](#what-the-analytics-stack-creates)
- [Running queries](#running-queries)
- [Table schema](#table-schema)
- [Partitions and the crawler](#partitions-and-the-crawler)
- [Example queries](#example-queries)
- [Writing efficient queries](#writing-efficient-queries)

## What the analytics stack creates

| Resource | Name | Notes |
|----------|------|-------|
| Glue database | `case_insights_<uniqueId>` | |
| Glue table | `case_summary` | External JSON table over the whole processed bucket, partitioned by `account_number` and `case_number`. |
| Glue crawler | `case-insights-partition-crawler-<uniqueId>` | Adds new partitions to `case_summary`. Runs daily at 09:00 UTC by default (`schedules.crawler`). It never changes the table schema. |
| Athena workgroup | `CaseInsights-<uniqueId>` | Athena engine version 3. Enforces its own settings, so results always go to the results bucket, encrypted with the solution's KMS key. Stops any query that scans more than `athenaBytesScannedCutoffBytes` (default 1 GiB). Publishes query metrics to CloudWatch. |
| Results bucket | `ci-<uniqueId>-athena-<managementAccountId>-<region>` | Query results expire after 30 days. |

The stack outputs `GlueDatabaseName`, `GlueTableName`, `AthenaWorkgroupName`, `CrawlerName` and `AthenaResultsBucketName` hold these names:

```bash
aws cloudformation describe-stacks --stack-name CaseInsightsAnalyticsStack-<uniqueId> --region <region> \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output table
```

To use Athena, your principal needs read access to the processed bucket, permission to decrypt and generate data keys with the solution's KMS key, Glue catalogue read access, and permission to run queries in the workgroup. The full policy is in [permissions.md](permissions.md#querying-with-athena).

## Running queries

### In the console

1. Open the Athena console in `<region>` and choose **Query editor**.
2. Under **Workgroup**, choose `CaseInsights-<uniqueId>`. The workgroup sets the results location for you.
3. Under **Database**, choose `case_insights_<uniqueId>`.
4. Paste a query from [Example queries](#example-queries) and choose **Run**.

### From the AWS CLI

```bash
# Start the query
QUERY_ID=$(aws athena start-query-execution --region <region> \
  --work-group CaseInsights-<uniqueId> \
  --query-execution-context Database=case_insights_<uniqueId> \
  --query-string "SELECT rca_category, count(*) AS cases FROM case_summary GROUP BY 1 ORDER BY 2 DESC" \
  --query 'QueryExecutionId' --output text)

# Check it has SUCCEEDED (repeat until it is no longer QUEUED or RUNNING)
aws athena get-query-execution --region <region> --query-execution-id "$QUERY_ID" \
  --query 'QueryExecution.Status.[State,StateChangeReason]' --output text

# Print the results
aws athena get-query-results --region <region> --query-execution-id "$QUERY_ID" \
  --query 'ResultSet.Rows[].Data[].VarCharValue' --output text
```

## Table schema

The table has one row per processed case. Its columns come from `src/lambda/common/processed_record_fields.json`, the same file that defines the processed record, so the table and the records cannot drift apart.

Every column is of type `string`. Column names are lower case; the OpenX JSON SerDe matches them to the mixed-case JSON keys without regard to case, and Athena identifiers are not case-sensitive either, so `RCA_Category` and `rca_category` both work in queries.

| Column | JSON key | Contents |
|--------|----------|----------|
| `caseid` | `caseId` | The AWS Support case ID, for example `case-111122223333-muen-2026-0a1b2c3d4e5f6a7b`. |
| `displayid` | `displayId` | The case number shown in the Support console. Same value as the `case_number` partition. |
| `subject` | `subject` | Case subject as entered by the requester. |
| `servicecode` | `serviceCode` | Support service code, for example `elastic-load-balancing`. |
| `categorycode` | `categoryCode` | Support category code within the service. |
| `severitycode` | `severityCode` | `low`, `normal`, `high`, `urgent` or `critical`. |
| `submittedby` | `submittedBy` | Email address of the person who opened the case. Personal data. |
| `timecreated` | `timeCreated` | When the case was opened, as an ISO 8601 UTC string, for example `2026-02-03T09:12:00.123Z`. |
| `case_retrieval_date` | `Case_Retrieval_Date` | When the case was retrieved from the member account (ISO 8601 UTC). |
| `case_summary` | `Case_Summary` | Plain-prose summary of 600 to 650 characters. |
| `rca_category` | `RCA_Category` | One of the 16 RCA categories, or `Unclassified`. |
| `rca_reason` | `RCA_Reason` | One-sentence reason for the RCA category. |
| `rca_retrieval_date` | `RCA_Retrieval_Date` | When the RCA classification was made (ISO 8601 UTC). |
| `lifecycle_category` | `Lifecycle_Category` | One of the 20 resilience lifecycle categories, or `Unclassified`. |
| `lifecycle_reason` | `Lifecycle_Reason` | One-sentence reason for the lifecycle category. |
| `lifecycle_retrieval_date` | `Lifecycle_Retrieval_Date` | When the lifecycle classification was made (ISO 8601 UTC). |
| `model_id` | `Model_Id` | The Bedrock model that produced the analysis. |
| `prompt_version` | `Prompt_Version` | Version of the prompt templates, from `src/templates/manifest.json`. |

| Partition column | Contents |
|------------------|----------|
| `account_number` | 12-digit member account ID. |
| `case_number` | The case display ID. |

The category lists and their definitions are in [prompts.md](prompts.md#taxonomies). The record layout in S3 is described in [architecture.md](architecture.md).

Because the dates are stored as strings, convert them before comparing or grouping:

```sql
try(from_iso8601_timestamp(timecreated))
```

`try(...)` returns `NULL` instead of failing the whole query if a value is empty or malformed.

The table is defined with `ignore.malformed.json`, so an object that is not valid JSON shows up as a row of `NULL` values instead of failing queries. Records written by the pipeline are always valid single-line JSON.

## Partitions and the crawler

The processed bucket uses Hive-style keys:

```text
account_number=<accountId>/case_number=<displayId>/data.json
```

Each case is its own partition, and Athena only reads partitions that are registered in the Glue catalogue. A newly processed case is therefore invisible in Athena until its partition is added. The crawler `case-insights-partition-crawler-<uniqueId>` does this. With the default schedules, the daily run starts at 00:00 UTC and the crawler runs at 09:00 UTC, so cases processed overnight are queryable by the morning.

To add partitions straight away, for example after the first run or after a reprocess:

```bash
aws glue start-crawler --name case-insights-partition-crawler-<uniqueId> --region <region>

# READY plus SUCCEEDED means it has finished
aws glue get-crawler --name case-insights-partition-crawler-<uniqueId> --region <region> \
  --query 'Crawler.[State,LastCrawl.Status,LastCrawl.ErrorMessage]' --output text

# Number of partitions now registered
aws glue get-partitions --database-name case_insights_<uniqueId> --table-name case_summary --region <region> \
  --query 'length(Partitions)'
```

How the crawler is set up:

- It crawls the existing `case_summary` table (a catalogue target) rather than creating tables, so the column definitions in the stack always win.
- Schema changes are only logged (`updateBehavior: LOG`), and partitions whose objects have gone are also only logged (`deleteBehavior: LOG`). If you delete processed records by hand, delete the matching partitions too, or they return empty results.
- It re-crawls the whole bucket each time. With many thousands of cases this takes a few minutes and is billed per DPU-hour; see [cost.md](cost.md).
- Its logs go to a KMS-encrypted log group under `/aws-glue/crawlers-role/`.

To change when it runs, set `schedules.crawler` in the config file to a Glue cron expression (UTC) and deploy. A sensible rule is to leave enough time after `schedules.accountLookup` for a normal run to finish.

If you prefer not to wait for the crawler and have the Glue permissions to add partitions, Athena can also register them directly. This scans the whole bucket listing, so it is best kept for small deployments:

```sql
MSCK REPAIR TABLE case_summary;
```

To register a single case, for example to check a reprocessed record:

```sql
ALTER TABLE case_summary ADD IF NOT EXISTS
PARTITION (account_number = '<accountId>', case_number = '<displayId>')
LOCATION 's3://ci-<uniqueId>-processed-<managementAccountId>-<region>/account_number=<accountId>/case_number=<displayId>/';
```

## Example queries

All queries assume the workgroup `CaseInsights-<uniqueId>` and the database `case_insights_<uniqueId>` are selected.

### RCA distribution

```sql
SELECT rca_category,
       count(*) AS cases,
       round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS percentage
FROM case_summary
GROUP BY rca_category
ORDER BY cases DESC;
```

### RCA distribution for the last 90 days

```sql
SELECT rca_category, count(*) AS cases
FROM case_summary
WHERE try(from_iso8601_timestamp(timecreated)) >= current_timestamp - INTERVAL '90' DAY
GROUP BY rca_category
ORDER BY cases DESC;
```

### Lifecycle practice by service

Which practices would have helped most, per service:

```sql
SELECT servicecode, lifecycle_category, count(*) AS cases
FROM case_summary
GROUP BY servicecode, lifecycle_category
ORDER BY cases DESC
LIMIT 50;
```

### Top lifecycle practice for each service

```sql
WITH counts AS (
  SELECT servicecode, lifecycle_category, count(*) AS cases,
         row_number() OVER (PARTITION BY servicecode ORDER BY count(*) DESC) AS rn
  FROM case_summary
  GROUP BY servicecode, lifecycle_category
)
SELECT servicecode, lifecycle_category AS top_practice, cases
FROM counts
WHERE rn = 1
ORDER BY cases DESC;
```

### RCA against lifecycle

A cross-tabulation of why cases happened against what would have prevented them:

```sql
SELECT rca_category, lifecycle_category, count(*) AS cases
FROM case_summary
GROUP BY rca_category, lifecycle_category
ORDER BY cases DESC
LIMIT 40;
```

### Day of the week

Are cases clustering on particular days? Days are in UTC.

```sql
WITH cases AS (
  SELECT try(from_iso8601_timestamp(timecreated)) AS ts FROM case_summary
)
SELECT day_of_week(ts) AS day_number, date_format(ts, '%W') AS day, count(*) AS cases
FROM cases
WHERE ts IS NOT NULL
GROUP BY day_of_week(ts), date_format(ts, '%W')
ORDER BY day_number;
```

### Monthly trend by RCA category

```sql
SELECT date_trunc('month', try(from_iso8601_timestamp(timecreated))) AS month,
       rca_category,
       count(*) AS cases
FROM case_summary
WHERE try(from_iso8601_timestamp(timecreated)) IS NOT NULL
GROUP BY 1, 2
ORDER BY 1, 3 DESC;
```

### Severity trend

```sql
SELECT date_trunc('month', try(from_iso8601_timestamp(timecreated))) AS month,
       count_if(severitycode = 'critical') AS critical,
       count_if(severitycode = 'urgent') AS urgent,
       count_if(severitycode = 'high') AS high,
       count_if(severitycode = 'normal') AS normal,
       count_if(severitycode = 'low') AS low,
       count(*) AS total
FROM case_summary
WHERE try(from_iso8601_timestamp(timecreated)) IS NOT NULL
GROUP BY 1
ORDER BY 1;
```

### Top accounts

The accounts that raise the most cases, with their most common RCA category:

```sql
WITH per_category AS (
  SELECT account_number, rca_category, count(*) AS cases
  FROM case_summary
  GROUP BY account_number, rca_category
)
SELECT account_number,
       sum(cases) AS total_cases,
       max_by(rca_category, cases) AS top_rca_category,
       max(cases) AS top_rca_cases
FROM per_category
GROUP BY account_number
ORDER BY total_cases DESC
LIMIT 20;
```

### Top services

```sql
SELECT servicecode, count(*) AS cases,
       count_if(severitycode IN ('urgent', 'critical')) AS urgent_or_critical
FROM case_summary
GROUP BY servicecode
ORDER BY cases DESC
LIMIT 20;
```

### Cases for one account

Filtering on the `account_number` partition means Athena reads only that account's objects:

```sql
SELECT displayid, timecreated, servicecode, severitycode, rca_category, lifecycle_category, case_summary
FROM case_summary
WHERE account_number = '<accountId>'
ORDER BY timecreated DESC
LIMIT 100;
```

### Searching the summaries

```sql
SELECT account_number, displayid, servicecode, rca_category, case_summary
FROM case_summary
WHERE lower(case_summary) LIKE '%throttl%'
ORDER BY timecreated DESC
LIMIT 50;
```

### Checking data quality

Every category value should be in the allowed lists in [prompts.md](prompts.md#taxonomies). `Unclassified` is allowed but should be rare.

```sql
SELECT 'rca' AS taxonomy, rca_category AS category, count(*) AS cases FROM case_summary GROUP BY rca_category
UNION ALL
SELECT 'lifecycle', lifecycle_category, count(*) FROM case_summary GROUP BY lifecycle_category
ORDER BY taxonomy, cases DESC;
```

Summaries outside the 600 to 650 character target:

```sql
SELECT account_number, displayid, length(case_summary) AS summary_length
FROM case_summary
WHERE length(case_summary) NOT BETWEEN 600 AND 650
ORDER BY summary_length;
```

Which prompt version and model produced the records, for example after a prompt change:

```sql
SELECT prompt_version, model_id, count(*) AS cases
FROM case_summary
GROUP BY prompt_version, model_id
ORDER BY cases DESC;
```

## Writing efficient queries

- **Filter on `account_number` where you can.** It is a partition column, so Athena skips the other accounts' objects entirely.
- **Select only the columns you need.** `case_summary` and the reason columns are the largest fields.
- **Mind the scan cutoff.** Queries that scan more than `athenaBytesScannedCutoffBytes` are cancelled with `Bytes scanned limit was exceeded`. Each record is a few kilobytes, so the 1 GiB default covers hundreds of thousands of cases. Raise it in the config file if you need to.
- **Expect many small objects.** The table has one partition and one object per case. Queries over the whole table spend most of their time opening objects, not reading data, so a full-table query over tens of thousands of cases takes several seconds.
- **Use `try(from_iso8601_timestamp(...))`** for every date column, so one bad value does not fail the query.

For problems with empty results, access errors or the scan cutoff, see [troubleshooting.md](troubleshooting.md#data).
