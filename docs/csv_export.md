# Exporting cases to CSV

`scripts/generate_csv_insights.py` exports the processed case records to CSV for people who work in Excel or Power BI rather than Athena. It reads the processed bucket directly, so it works whether or not `enableAnalytics` is on, and new cases are included as soon as they are processed, without waiting for the crawler.

## Contents

- [Prerequisites](#prerequisites)
- [Required permissions](#required-permissions)
- [Running an export](#running-an-export)
- [Options](#options)
- [Output files](#output-files)
- [Scheduling an export](#scheduling-an-export)
- [Importing into Excel](#importing-into-excel)
- [Importing into Power BI](#importing-into-power-bi)
- [Troubleshooting](#troubleshooting)

## Prerequisites

- Python 3.12 or later.
- The script's dependencies (`boto3` and `pandas`, pinned with hashes in `scripts/requirements.txt`). They are separate from the development dependencies, so you can install them on a machine that never builds the solution:

  ```bash
  git clone https://github.com/bsadkins/factorytestsample2.git && cd factorytestsample2
  python3 -m venv .venv-scripts && source .venv-scripts/bin/activate
  pip install -r scripts/requirements.txt
  ```

  If you already followed the development setup in [development.md](development.md), `requirements-dev.txt` includes everything the scripts need.

- AWS credentials for the management account (or the account the solution is deployed to), with the permissions below.

## Required permissions

| Permission | Resource | Needed for |
|------------|----------|------------|
| `cloudformation:DescribeStacks` | `CaseInsightsCoreStack-<uniqueId>` | Looking up the processed bucket from the stack outputs. Not needed with `--bucket`. |
| `s3:ListBucket` | `arn:aws:s3:::ci-<uniqueId>-processed-<managementAccountId>-<region>` | Listing the processed records. |
| `s3:GetObject` | `arn:aws:s3:::ci-<uniqueId>-processed-<managementAccountId>-<region>/*` | Reading each record. |
| `kms:Decrypt` | The solution's KMS key (the `KmsKeyArn` output of the core stack) | The processed bucket is encrypted with that key. |

A ready-made policy is in [permissions.md](permissions.md#running-the-csv-export). The key policy delegates access to IAM in the deployment account, so an identity policy that grants `kms:Decrypt` on the key is enough. Without it, `GetObject` fails with `AccessDenied` even when the S3 permissions are correct.

## Running an export

Export every processed case, finding the bucket from the core stack:

```bash
python3 scripts/generate_csv_insights.py --unique-id <uniqueId> --region <region>
```

Export one quarter for two accounts, with the summary tables, to a named file:

```bash
python3 scripts/generate_csv_insights.py --unique-id <uniqueId> --region <region> \
  --from 2026-01-01 --to 2026-03-31 \
  --account <accountId> --account <otherAccountId> \
  --output output/q1-2026.csv --summary-csvs
```

Use the bucket name directly, for example when you only have S3 and KMS access:

```bash
python3 scripts/generate_csv_insights.py \
  --bucket ci-<uniqueId>-processed-<managementAccountId>-<region> --region <region>
```

The script prints a line such as `Exported 412 cases (37 outside the date range, 0 skipped)`, followed by the path of each file written.

## Options

| Option | Default | Description |
|--------|---------|-------------|
| `--bucket <name>` | | Processed bucket name. Give this, `--unique-id` or `--stack-name`. |
| `--unique-id <uniqueId>` | | Reads `ProcessedBucketName` from `CaseInsightsCoreStack-<uniqueId>`. |
| `--stack-name <name>` | `CaseInsightsCoreStack-<uniqueId>` | Core stack to read the bucket name from, if it has a different name. |
| `--region <region>` | From your AWS configuration | AWS Region. |
| `--profile <profile>` | Default credentials | AWS named profile. |
| `--from YYYY-MM-DD` | No lower limit | Earliest case creation date (`timeCreated`, UTC). |
| `--to YYYY-MM-DD` | No upper limit | Latest case creation date, inclusive (UTC). |
| `--account <accountId>` | All accounts | Only export this account. Repeat for more than one. Listing is limited to those accounts, so this is also faster. |
| `--output <path>` | `output/case_insights_<today>.csv` | Path of the main CSV. Parent directories are created. |
| `--summary-csvs` | Off | Also write the RCA, lifecycle and service summary CSVs. |
| `--no-sanitise` | Sanitising on | Turn off spreadsheet formula protection (see [Output files](#output-files)). |
| `--encoding <encoding>` | `utf-8-sig` | File encoding. The default adds a byte order mark so Excel detects UTF-8. |
| `--workers <n>` | `16` | Parallel S3 reads. |
| `--verbose` | Off | Log progress to stderr. |

With a date filter, records without a valid `timeCreated` are left out and counted as outside the date range. Objects that are not valid case records are skipped with a warning.

## Output files

### Main CSV

One row per case, sorted by creation time. The columns are the processed record fields in the same order as the Athena table, followed by the two partition values:

`caseId`, `displayId`, `subject`, `serviceCode`, `categoryCode`, `severityCode`, `submittedBy`, `timeCreated`, `Case_Retrieval_Date`, `Case_Summary`, `RCA_Category`, `RCA_Reason`, `RCA_Retrieval_Date`, `Lifecycle_Category`, `Lifecycle_Reason`, `Lifecycle_Retrieval_Date`, `Model_Id`, `Prompt_Version`, `account_number`, `case_number`

The meaning of each column is in [athena.md](athena.md#table-schema), and the category definitions are in [prompts.md](prompts.md#taxonomies). Dates are ISO 8601 UTC strings such as `2026-02-03T09:12:00.123Z`.

If nothing matches the filters, the script writes a file with only the header row.

### Summary CSVs

With `--summary-csvs`, three more files are written next to the main CSV, named after it. For `output/q1-2026.csv`:

| File | Columns |
|------|---------|
| `output/q1-2026_rca_summary.csv` | `RCA_Category`, `cases`, `percentage` |
| `output/q1-2026_lifecycle_summary.csv` | `Lifecycle_Category`, `cases`, `percentage` |
| `output/q1-2026_service_summary.csv` | `serviceCode`, `cases`, `percentage`, `top_rca_category`, `top_lifecycle_category` |

Missing values are counted as `Unknown`.

### Formula protection

Case subjects and summaries come from support conversations, so a value could start with a character that a spreadsheet treats as a formula. By default, any cell starting with `=`, `+`, `-`, `@`, a tab or a carriage return is prefixed with an apostrophe (`'`), so Excel shows it as text instead of evaluating it. The apostrophe is visible in the cell. Use `--no-sanitise` only when the file goes to a tool that never evaluates formulas.

### Handling the files

The export contains summarised support conversations and the `submittedBy` email address of each requester. Store and share it as you would the case data itself, and delete old exports you no longer need. See [security.md](security.md).

## Scheduling an export

The script is a one-off command, so any scheduler that can run Python with AWS credentials can run it. For example, a weekly export with cron on a Linux host that uses an instance profile or a named profile with the [required permissions](#required-permissions):

```bash
# crontab -e
# Every Monday at 10:00, after the crawler and the daily run have finished
0 10 * * 1 cd /opt/factorytestsample2 && .venv-scripts/bin/python scripts/generate_csv_insights.py --unique-id <uniqueId> --region <region> --profile <profile> --summary-csvs --output /srv/exports/case_insights_$(date +\%F).csv >> /var/log/case-insights-export.log 2>&1
```

To publish the files for others, copy them to a location they can read, for example a team share or an S3 bucket of your own with its own access controls. Do not write exports into the solution's buckets.

## Importing into Excel

1. Open Excel and choose **Data**, **From Text/CSV**, then select the main CSV.
2. Check that **File Origin** is **65001: Unicode (UTF-8)** and **Delimiter** is **Comma**. With the default `utf-8-sig` encoding Excel usually detects both.
3. Choose **Transform Data** if you want proper dates: select `timeCreated`, choose **Data Type**, **Date/Time/Timezone**, then **Close & Load**. Otherwise choose **Load**.
4. Build a PivotTable from the table, for example with `RCA_Category` as rows and a count of `caseId` as values.

Opening the CSV by double-clicking also works, but Excel then guesses column types and may show long `displayId` values in scientific notation. The import route above keeps them as text.

## Importing into Power BI

1. In Power BI Desktop, choose **Get data**, **Text/CSV**, and select the main CSV.
2. Check that **File Origin** is **65001: Unicode (UTF-8)** and choose **Transform Data**.
3. In Power Query, set these types:
   - `timeCreated`, `Case_Retrieval_Date`, `RCA_Retrieval_Date`, `Lifecycle_Retrieval_Date`: **Date/Time/Timezone**.
   - `displayId`, `account_number`, `case_number`: **Text**, so leading zeros and long numbers are kept.
4. Add a date column for reporting: select `timeCreated`, choose **Add Column**, **Date**, **Date Only**.
5. Choose **Close & Apply**.

Useful first visuals are a bar chart of cases by `RCA_Category`, a matrix of `serviceCode` against `Lifecycle_Category`, and a line chart of cases per month split by `severityCode`.

To refresh the report, write each new export to the same path (for example with a fixed `--output`) and choose **Refresh** in Power BI. A scheduled refresh in the Power BI service needs the file in a location the service can reach, such as SharePoint or OneDrive, or an on-premises data gateway.

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `give --bucket, --unique-id or --stack-name` | No source given. | Add one of the three options. |
| `Stack CaseInsightsCoreStack-<uniqueId> has no ProcessedBucketName output`, or a `ValidationError` saying the stack does not exist | Wrong `uniqueId` or Region. | Check with `aws cloudformation list-stacks --region <region>`. |
| `AccessDenied` on `ListObjectsV2` or `GetObject` | Missing S3 permissions or KMS permissions. | Grant the [required permissions](#required-permissions). |
| `ModuleNotFoundError: No module named 'pandas'` | Dependencies not installed in the active Python environment. | Activate the virtual environment and run `pip install -r scripts/requirements.txt`. |
| `Exported 0 cases` | The date range or accounts exclude everything, or no cases are processed yet. | Remove the filters to check, and see [troubleshooting.md](troubleshooting.md#data). |
| Many `Skipping ...` warnings | Objects in the processed bucket that are not case records. | Check the objects named in the warnings. |
| Garbled characters in Excel | The file was opened as ANSI. | Import with **File Origin** set to UTF-8, or keep the default `--encoding utf-8-sig`. |
| The export is slow | The script reads every processed object. | Use `--account`, a narrower date range, or more `--workers`. |
