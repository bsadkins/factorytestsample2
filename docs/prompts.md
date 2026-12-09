# Prompts and taxonomies

Each case is analysed with three Amazon Bedrock calls: a summary, a root cause (RCA) classification and a resilience lifecycle classification. This guide explains how the prompts work, lists the full taxonomies, and describes how to change the categories or templates safely, how prompt versions are recorded, and how to reprocess historical cases after a change.

## Contents

- [How the three prompts work](#how-the-three-prompts-work)
  - [Summary](#summary)
  - [RCA classification](#rca-classification)
  - [Resilience lifecycle classification](#resilience-lifecycle-classification)
  - [Model settings](#model-settings)
- [Taxonomies](#taxonomies)
- [Where the prompts live](#where-the-prompts-live)
- [Customising the categories](#customising-the-categories)
- [Customising the templates](#customising-the-templates)
- [Prompt regression tests](#prompt-regression-tests)
- [Prompt versioning](#prompt-versioning)
- [Reprocessing historical cases](#reprocessing-historical-cases)

## How the three prompts work

The Step Functions state machine runs the three calls in order, each in its own Lambda function, and then writes the processed record:

```text
CaseSummary  ->  RCAAnalysis  ->  LifecycleAnalysis  ->  UpdateCaseMetadata
(call 1)         (call 2)         (call 3)
```

The two classifications work from the summary, not from the full conversation. This keeps the classification prompts short and cheap, and means both classifications see the same, already cleaned, description of the case. The reasons for this design are discussed in [architecture.md](architecture.md).

### Summary

Template: `src/templates/summary-template.txt`. Code: `src/lambda/common/summary.py`.

1. The full case conversation (every communication, oldest first, with timestamps and senders) replaces `{case_annotation}`. Conversations longer than 150,000 characters are shortened by keeping the first and last 75,000 characters with a `[... conversation truncated ...]` marker between them.
2. The model is asked for 4 to 6 sentences of plain British English prose, between 600 and 650 characters, covering the issue, the technical details, the service, the resolution steps and the outcome, without names, email addresses, account IDs, ARNs or IP addresses.
3. The answer is cleaned: code fences, headers, labels such as `Summary:`, preambles such as "Here is the summary", bullet markers, markdown emphasis and character counts or self-checks are removed, and the text is joined into one paragraph.
4. If the cleaned text is longer than 650 characters but ends a sentence somewhere between 600 and 650 characters, it is cut at that sentence.
5. If the length is still outside 600 to 650 characters, the model is told how long its answer was and asked to rewrite it. Up to two such corrective follow-ups are sent, so there are at most three attempts.
6. If no attempt is in range, the attempt closest to 625 characters is kept, the case continues, and the `SummaryLengthOutOfRange` metric is recorded.

### RCA classification

Template: `src/templates/rca-template.txt`. Code: `src/lambda/common/classification.py`.

1. `{categories}` is replaced with the 16 RCA categories, one per line as `- Name: definition`, taken from `src/lambda/common/categories.py`. `{summary}` is replaced with the summary from call 1.
2. The model must return a single JSON object, `{"RCA_Category": "<category name>", "RCA_Reason": "<one-sentence reason>"}`. The template asks for a reason under 300 characters.
3. The first JSON object in the answer is extracted, even if it is wrapped in a code fence or surrounded by other text. The category is matched against the allowed names ignoring case, surrounding spaces and quotes, and stored with its canonical spelling. The reason is collapsed to one line and capped at 500 characters.
4. If there is no JSON object, the category is not in the list, or the reason is empty, one corrective follow-up is sent that explains the problem and repeats the allowed names. The `ClassificationRetries` metric is recorded.
5. If the second answer is also unusable, the category is set to `Unclassified`, the reason records why, and the `CasesUnclassified` metric is recorded. The case is not failed.

### Resilience lifecycle classification

Template: `src/templates/lifecycle-template.txt`. It works exactly like the RCA classification, with the 20 lifecycle categories and the keys `Lifecycle_Category` and `Lifecycle_Reason`. The question it answers is different: which operational practice, had it been in place, would most likely have prevented the issue or reduced its impact. The categories follow the resilience lifecycle of the AWS Well-Architected Framework.

### Model settings

| Setting | Value |
|---------|-------|
| Model | `bedrockModelId` from the config file. Only the two approved global inference profiles are accepted: `global.anthropic.claude-haiku-4-5-20251001-v1:0` (the default) and `global.anthropic.claude-sonnet-4-5-20250929-v1:0`. |
| Maximum output tokens | `bedrockMaxTokens` (default 1000). |
| Temperature | 0, so the same input gives the same answer as far as the model allows. |
| Retries | The Bedrock client retries throttling and transient errors up to three times with adaptive back-off. Step Functions then retries each Bedrock task up to six more times on transient Bedrock errors, with exponential back-off and jitter. |
| Concurrency | At most `bedrockMaxConcurrency` cases are analysed at a time (default 2). |

To change the model, see [runbook.md](runbook.md#changing-the-model).

## Taxonomies

`src/lambda/common/categories.py` is the single source of truth for both taxonomies. The prompt templates, the validation of model output, the MCP tool schemas and the tables below all read it. The tables are generated by `scripts/generate_taxonomy_docs.py`; do not edit them by hand.

<!-- taxonomy:start -->
<!-- Generated by scripts/generate_taxonomy_docs.py from src/lambda/common/categories.py. Do not edit by hand; run the script with --write instead. -->

### RCA categories (16)

| Category | Definition |
| --- | --- |
| Customer Question | The customer needed guidance, clarification or how-to help; nothing was broken. |
| Limit reached | A service quota or account limit was reached and had to be raised or designed around. |
| Development Issue | A defect in the customer's code, configuration or infrastructure as code. |
| Customer Release | A deployment or change made by the customer introduced the problem. |
| Lack Monitoring | The problem went unnoticed or grew because monitoring, alarms or visibility were missing. |
| Customer Dependency | A third-party or customer-owned dependency outside AWS caused the problem. |
| Throttling | Request rates exceeded API or service limits and requests were throttled. |
| Feature Request | The customer asked for functionality that AWS does not currently offer. |
| Exceeding Capability | The workload pushed a service beyond its designed capability or performance envelope. |
| Security Issue | A security concern such as exposed credentials, unauthorised access or a vulnerability. |
| Transient Issues | A short-lived problem that resolved itself with no lasting root cause identified. |
| ICE Error | Insufficient Capacity Error: AWS lacked capacity for the requested instance type or zone. |
| Service Event | A wider AWS service event or outage affected the workload. |
| AWS Release | A deployment or change made by AWS introduced the problem. |
| AWS Single Component Failure | A single AWS hardware or software component, such as a host or volume, failed. |
| Upgrade Management | Problems managing version upgrades, deprecations or end of life of engines and runtimes. |

### Resilience lifecycle categories (20)

| Category | Definition |
| --- | --- |
| Anomaly Detection | Automatically detecting unusual behaviour in metrics or logs before it causes impact. |
| Alarming | Alerting the right people on thresholds that indicate customer impact or imminent failure. |
| AB Testing | Releasing changes to a subset of traffic and comparing results before full rollout. |
| Architecture | Designing the workload with the right services, patterns and fault isolation for its needs. |
| Backup/DR | Backing up data and rehearsing disaster recovery to meet recovery time and point objectives. |
| CICD | Automated build, test and deployment pipelines with safe rollout and rollback. |
| Code Review | Peer review of code and configuration changes to catch defects before release. |
| Dependency Mapping | Knowing and documenting upstream and downstream dependencies and their limits. |
| Event Management | Planning for known events such as launches, peaks and AWS scheduled maintenance. |
| Load Testing | Testing the workload at expected and peak load to find limits before production does. |
| Logging | Capturing structured application and service logs needed to diagnose problems. |
| Monitoring | Collecting and reviewing metrics and dashboards that show workload and quota health. |
| Performance Benchmarking | Measuring performance baselines to choose resources and detect regressions. |
| Resilience | Building redundancy, retries, timeouts and graceful degradation into the workload. |
| Run Books | Documented, tested procedures for routine operations and incident response. |
| Training | Making sure teams have the AWS knowledge and skills to build and operate the workload. |
| Fault Injection and GameDay | Deliberately injecting failures and running game days to validate recovery. |
| Ops Reviews | Regular operational reviews of metrics, incidents and action items. |
| Tracing | Distributed tracing to follow requests across services and pinpoint failures. |
| Risk Evaluation | Assessing risks such as quotas, single points of failure and end-of-life before they bite. |

If the model does not return a valid category after one corrective retry, the case is recorded as `Unclassified`.
<!-- taxonomy:end -->

## Where the prompts live

| File | Purpose |
|------|---------|
| `src/templates/summary-template.txt` | Summary prompt. Placeholder: `{case_annotation}`. |
| `src/templates/rca-template.txt` | RCA prompt. Placeholders: `{categories}`, `{summary}`. |
| `src/templates/lifecycle-template.txt` | Lifecycle prompt. Placeholders: `{categories}`, `{summary}`. |
| `src/templates/manifest.json` | Prompt version and the SHA-256 hash of each template. |
| `src/lambda/common/categories.py` | Category names and definitions. |
| `src/lambda/common/summary.py` | Summary cleaning, length checks and corrective prompts. |
| `src/lambda/common/classification.py` | Classification parsing and the corrective prompt. |
| `test/prompts/` | Static template checks, offline regression tests and live Bedrock tests, with fictional case fixtures in `test/prompts/fixtures/`. |

The templates and the manifest are deployed as a Lambda layer, mounted at `/opt/templates` in the three Bedrock functions. Changing a template changes the layer's asset hash, so the next `cdk deploy` publishes a new layer version and updates the functions.

Placeholders are replaced by plain text substitution. Other braces, such as the JSON examples in the classification templates, are left as they are.

## Customising the categories

You can rename, add, remove or redefine categories to fit your organisation. Do it only in `src/lambda/common/categories.py`, and follow these steps.

1. **Edit the dictionaries.** `RCA_CATEGORIES` and `LIFECYCLE_CATEGORIES` map each category name to a one-line definition. Keep definitions short, concrete and mutually exclusive: the model chooses between them using only the summary and these lines. Do not add `Unclassified`; it is reserved for cases the model could not classify.

2. **Update the counts in the tests.** `test/prompts/test_templates.py` (`test_category_counts`) checks that there are 16 RCA and 20 lifecycle categories. Change the expected numbers if you add or remove categories. Check the fixtures in `test/prompts/fixtures/*/canned_outputs.json` too: their `expected` categories must still exist.

3. **Regenerate the tables in this document:**

   ```bash
   python3 scripts/generate_taxonomy_docs.py --write docs/prompts.md
   ```

   `python3 scripts/generate_taxonomy_docs.py --check docs/prompts.md` exits with status 1 if the tables are out of date.

4. **Bump the prompt version** in `src/templates/manifest.json`, for example from `1.0.0` to `1.1.0`. The category list is part of every classification prompt, so records produced with the new list must be distinguishable from older ones even though the template files themselves have not changed. See [Prompt versioning](#prompt-versioning).

5. **Run the tests,** including the live prompt tests, and check that the fictional cases still land in sensible categories:

   ```bash
   npm run test:py
   npm run test:prompts:live
   ```

6. **Deploy:**

   ```bash
   npm run verify && npx cdk deploy --all -c env=<env>
   ```

   The MCP tool schemas pick up the new names with the deployment, so clients see the new `rca_category` and `lifecycle_category` choices after reconnecting.

7. **Decide about history.** Existing records keep their old categories. If you renamed or removed categories, either reprocess the affected cases (see [Reprocessing historical cases](#reprocessing-historical-cases)) or map old names to new ones in your queries and reports. Saved Athena queries, QuickSight analyses and dashboards that filter on category names may need updating.

The Glue table does not need changing, because categories are stored as strings.

## Customising the templates

You can reword the templates, for example to change the tone or add organisation-specific guidance. These rules keep the parsing code working:

- **Keep every placeholder exactly once:** `{case_annotation}` in the summary template, and `{categories}` and `{summary}` in both classification templates. The tests check this, and rendering fails if a placeholder is missing.
- **Do not list categories in the classification templates.** They come from `{categories}`. The tests fail if a category line is hard-coded.
- **Keep the JSON output contract** of the classification templates: a single JSON object with the keys `RCA_Category` and `RCA_Reason`, or `Lifecycle_Category` and `Lifecycle_Reason`.
- **Keep the summary length at 600 to 650 characters,** unless you also change `SUMMARY_MIN_CHARS` and `SUMMARY_MAX_CHARS` in `src/lambda/common/summary.py` and the tests. The static tests also expect the summary template to keep its instructions against headers, character counts, markdown, alternative versions and preambles.
- **Do not add files** to `src/templates/`. The tests check that only the three templates and the manifest ship.

After editing a template:

1. Bump `version` in `src/templates/manifest.json`.
2. Update the template's hash in the `sha256` section of the manifest. Print the new hashes with:

   ```bash
   sha256sum src/templates/*.txt
   ```

   If you forget, `test_manifest_hashes_match_templates` fails and prints the values to use.

3. Run the static and offline tests, then the live tests:

   ```bash
   python3 -m pytest test/prompts
   npm run test:prompts:live
   ```

4. Deploy with `npm run verify && npx cdk deploy --all -c env=<env>`.

Changes to the cleaning, parsing or corrective prompts in `summary.py` and `classification.py` are code changes: run the full `npm run verify`, and bump the prompt version if they change what the model is asked.

## Prompt regression tests

The tests in `test/prompts/` use four fictional cases in `test/prompts/fixtures/<case>/`. Each folder has an `annotation.json` (the case and its conversation) and a `canned_outputs.json` with the expected categories and summary, plus sample model outputs in three groups:

- `good`: outputs that must be accepted unchanged.
- `repairable`: outputs with preambles, headers, markdown, code fences, character counts or extra text that the cleaning and parsing code must repair.
- `invalid`: outputs that must trigger the corrective follow-up, such as a summary that is too short or too long, an unknown category, or malformed JSON.

| Test module | What it checks | Runs |
|-------------|----------------|------|
| `test_templates.py` | Placeholders, instructions, no hard-coded categories, every category listed exactly once in the rendered prompt, category counts, manifest hashes and version format. | With `npm run test:py` and `npm run verify`. |
| `test_prompt_regression.py` | The canned outputs go through the production cleaning, parsing and retry code and give the expected results. | With `npm run test:py` and `npm run verify`. |
| `test_prompts_live.py` | Each fictional case goes through the real model: the summary must be plain prose and in range within the three attempts, and both classifications must give a valid category without a corrective retry. | Only with `npm run test:prompts:live`. |

The live tests call Bedrock with the shipped templates. A run makes a few model calls per fixture, so it costs very little, but it is not free. They need AWS credentials that can invoke the model, and they use `BEDROCK_MODEL_ID` (default `global.anthropic.claude-haiku-4-5-20251001-v1:0`) and your AWS Region settings:

```bash
AWS_PROFILE=<profile> AWS_REGION=<region> npm run test:prompts:live

# Try the other approved model
AWS_PROFILE=<profile> AWS_REGION=<region> BEDROCK_MODEL_ID=global.anthropic.claude-sonnet-4-5-20250929-v1:0 npm run test:prompts:live
```

Model output varies slightly between runs, so run the live tests more than once before concluding that a change is safe, and treat occasional failures as a signal to tighten the wording.

To add a fixture, create a new folder under `test/prompts/fixtures/` with the same two files, using an existing folder as a model. Use only fictional data with `example.com` addresses; the offline tests check this. A good fixture is a case type your organisation sees often, or one that a template change got wrong.

## Prompt versioning

`version` in `src/templates/manifest.json` is the prompt version. It must be a three-part version such as `1.0.0`. Every processed record stores it in `Prompt_Version`, next to the `Model_Id` that produced it, so you can always tell which prompt and model produced an analysis.

Suggested convention:

| Change | Bump |
|--------|------|
| Wording changes that should not change results noticeably | Patch, for example `1.0.0` to `1.0.1`. |
| New, renamed or redefined categories, or wording changes that can change classifications | Minor, for example `1.0.0` to `1.1.0`. |
| Changes to the output format or summary length | Major, for example `1.0.0` to `2.0.0`. |

To see which versions your data contains:

```sql
SELECT prompt_version, model_id, count(*) AS cases
FROM case_summary
GROUP BY prompt_version, model_id
ORDER BY cases DESC;
```

Record notable prompt changes in [CHANGELOG.md](../CHANGELOG.md).

## Reprocessing historical cases

The pipeline analyses each case once. When the processed record exists, later runs do not fetch the case again or call Bedrock for it. After a prompt, category or model change, existing records therefore keep their old analysis. `scripts/reprocess-cases.py` reprocesses a chosen set of cases with the templates and model that are currently deployed. It is opt-in and never runs on its own.

### What it does

1. Lists the processed records and selects those whose `timeCreated` (UTC) falls between `--from` and `--to`, optionally limited by account, by prompt version and by number.
2. Checks that each case's raw `data.json` and `annotation.json` still exist. Raw objects expire after `rawRetentionDays` (default 90).
3. Prints the plan and asks for confirmation on the terminal (`--yes` skips the question; `--dry-run`, or running without a terminal, stops after the plan). Once confirmed, sends each case to the summary queue in the same format the pipeline uses, so it goes through CaseSummary, RCAAnalysis, LifecycleAnalysis and UpdateCaseMetadata again.

The existing record is not deleted. UpdateCaseMetadata overwrites it when the new analysis finishes, so Athena keeps returning the previous record until then, and the processed bucket's versioning keeps the old version. If the new analysis fails, the old record stays and the case goes to the failed-cases DLQ as usual. Each invocation uses a fresh run ID (`reprocess-<UTC timestamp>`), which becomes part of the execution names, so reprocessing never collides with earlier executions while duplicate messages within one reprocess run are still ignored.

Partitions already exist for reprocessed cases, so the results are visible in Athena as soon as they are written; there is no need to run the crawler.

### Running it

Install the script dependencies first (`pip install -r scripts/requirements.txt`, or use the development environment). The short form from the [installation guide](installation.md#updating) works when the Region has one Case Insights deployment; the script finds its core stack and asks before queueing anything:

```bash
python scripts/reprocess-cases.py --from <date> --to <date>
```

To check the plan without being asked, do a dry run against a named deployment:

```bash
python3 scripts/reprocess-cases.py --unique-id <uniqueId> --region <region> \
  --from 2026-01-01 --to 2026-03-31 --dry-run
```

The output lists up to 50 selected cases with the action for each and the execution name they will get, and ends with totals, for example:

```text
Scanned 1250 processed records: 312 selected, 938 outside the date range, 0 already on the requested prompt version, 0 over --max-cases, 0 malformed.
Run ID reprocess-20260410T091500Z: 290 to the summary queue, 0 to the annotation queue (refetch), 22 skipped because their raw objects have expired.
Dry run: nothing was queued. Re-run with --yes to reprocess these cases (each makes 3+ Bedrock calls).
```

When the plan looks right, queue the cases without the confirmation prompt (for example from a script):

```bash
python3 scripts/reprocess-cases.py --unique-id <uniqueId> --region <region> \
  --from 2026-01-01 --to 2026-03-31 --yes
```

Reprocess in batches and make the runs resumable by skipping cases already on the new version:

```bash
python3 scripts/reprocess-cases.py --unique-id <uniqueId> --region <region> \
  --from 2025-04-01 --to 2026-03-31 --skip-prompt-version 1.1.0 --max-cases 200 --yes
```

Repeat the same command until it reports nothing left to reprocess.

### Options

| Option | Description |
|--------|-------------|
| `--from YYYY-MM-DD` | Required. Earliest case creation date (UTC). |
| `--to YYYY-MM-DD` | Required. Latest case creation date, inclusive (UTC). |
| `--unique-id <uniqueId>` | The deployment's `uniqueId`; the script reads the bucket and queue names from `CaseInsightsCoreStack-<uniqueId>`. Without this or `--stack-name`, the script uses the only `CaseInsightsCoreStack-*` stack in the Region and stops if there are none or several. |
| `--stack-name <name>` | Core stack name, if you need to give it directly. |
| `--region <region>`, `--profile <profile>` | AWS Region and named profile. |
| `--account <accountId>` | Only this account. Repeat for more than one. |
| `--max-cases <n>` | Reprocess at most this many cases, oldest first. |
| `--skip-prompt-version <version>` | Skip records whose `Prompt_Version` already equals this version. |
| `--refetch-missing` | For cases whose raw objects have expired, rebuild the raw `data.json` from the processed record and queue the case to the annotation queue, so the conversation is fetched again from the member account. The Support API keeps case history for 12 months. Needs `--unique-id`, or a stack name of the form `CaseInsightsCoreStack-<uniqueId>`. |
| `--run-id <id>` | Use this run ID instead of the generated one (1 to 40 letters, digits, `_` or `-`). |
| `--workers <n>` | Parallel S3 reads (default 16). |
| `--dry-run` | Report only, without asking. Without a terminal this is what happens anyway. |
| `--yes` | Queue the cases without asking for confirmation. |
| `--verbose` | Log progress to standard error. |

### Permissions

| Permission | Resource |
|------------|----------|
| `cloudformation:DescribeStacks` | `CaseInsightsCoreStack-<uniqueId>` |
| `cloudformation:ListStacks` (only without `--unique-id` or `--stack-name`) | `*` |
| `s3:ListBucket`, `s3:GetObject` | The processed bucket |
| `s3:ListBucket`, `s3:GetObject` (and `s3:PutObject` with `--refetch-missing`) | The raw bucket |
| `sqs:SendMessage` | The summary queue (`CaseInsights-Summary-<uniqueId>`) |
| `sqs:GetQueueUrl`, `sqs:SendMessage` (only with `--refetch-missing`) | The annotation queue (`CaseInsights-Annotation-<uniqueId>`) |
| `kms:Decrypt`, `kms:GenerateDataKey` | The solution's KMS key |

The script checks whether raw objects exist with `HeadObject`. Without `s3:ListBucket` on the raw bucket, S3 answers that check with 403 instead of 404 for expired objects, and the script stops with `AccessDenied`. The permissions for every operator script are also listed in [permissions.md](permissions.md#running-the-operator-scripts).

### Cost and pace

Each reprocessed case makes at least three Bedrock calls, the same as a new case; see [cost.md](cost.md) for the cost per case. Cases are analysed at most `bedrockMaxConcurrency` at a time, so a large reprocess takes hours and competes with the daily run. Prefer batches with `--max-cases`, start them after the day's run has finished, and watch progress on the dashboard (see [usage.md](usage.md#following-a-run)). If some cases fail, redrive them as described in [runbook.md](runbook.md#dlq-redrive).
