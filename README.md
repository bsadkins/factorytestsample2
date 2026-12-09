# Case Insights for AWS Support

Case Insights collects resolved AWS Support cases from every member account in an AWS Organization, enriches each case with Amazon Bedrock, and makes the results queryable through Amazon Athena and a Model Context Protocol (MCP) server. It is defined and deployed with the AWS Cloud Development Kit (AWS CDK) v2 in TypeScript, and its AWS Lambda functions are written in Python 3.12.

## Table of contents

1. [Overview](#overview)
   - [Architecture](#architecture)
   - [Process flow](#process-flow)
   - [Cost](#cost)
2. [Prerequisites](#prerequisites)
3. [Deployment steps](#deployment-steps)
4. [Deployment validation](#deployment-validation)
5. [Running the guidance](#running-the-guidance)
6. [MCP tools](#mcp-tools)
7. [Next steps](#next-steps)
8. [Cleanup](#cleanup)
9. [FAQ, known issues and limitations](#faq-known-issues-and-limitations)
10. [Documentation](#documentation)
11. [Revisions](#revisions)
12. [Notices](#notices)
13. [Licence](#licence)

## Overview

Teams that run many AWS accounts raise support cases as problems happen, but rarely look at them in aggregate. Case Insights summarises every resolved case and classifies it twice:

- by **root cause** (for example *Lack Monitoring*, *Customer Release* or *Throttling*), and
- by the **resilience-lifecycle practice** that would most likely have prevented it (for example *Alarming*, *CICD*, *Load Testing* or *Fault Injection and GameDay*).

With every case summarised and classified, teams can see which services, failure types and time periods drive their support load, and move from firefighting to proactive governance.

The solution:

- deploys into the **management account** of a single AWS Organization (default Region `us-east-1`);
- deploys a read-only member-account role to the whole Organization, or to chosen organisational units (OUs), through a service-managed AWS CloudFormation StackSet with auto-deployment, so accounts that join later get the role automatically;
- is fully serverless and keeps all data inside your account;
- encrypts data at rest with a customer managed AWS KMS key, runs cdk-nag on every synth, and ships with alarms, a dashboard, structured logs and tracing.

### Architecture

![Case Insights architecture](docs/images/architecture.png)

The solution is split into four stacks. [docs/architecture.md](docs/architecture.md) has the full component breakdown, a Mermaid version of the diagram, and the design decisions.

| Stack | Contents | Deployed when |
|-------|----------|---------------|
| `CaseInsightsCoreStack-<uniqueId>` | Pipeline Lambda functions, SQS queues and DLQs, Step Functions state machine, S3 buckets, DynamoDB idempotency table, KMS key, alarms, SNS topic and dashboard | Always |
| `CaseInsightsMemberRoleStackSet-<uniqueId>` | Service-managed StackSet `CaseInsights-MemberRole-<uniqueId>` that deploys `Support-Case-Analysis-Role` to member accounts | Always |
| `CaseInsightsAnalyticsStack-<uniqueId>` | AWS Glue database, table, partition crawler, Athena workgroup and results bucket | `enableAnalytics` is `true` (default) |
| `CaseInsightsMcpStack-<uniqueId>` | Amazon API Gateway REST API, AWS WAF web ACL and MCP server Lambda function | `enableMcp` is `true` (requires analytics) |

### Process flow

1. **Account lookup.** An Amazon EventBridge Scheduler schedule (00:00 UTC by default) invokes the Account Lookup function. It pages through `organizations:ListAccounts`, keeps `ACTIVE` accounts, drops the management account, and writes the list to the account-list bucket at `runs/<runId>/accounts.json`.
2. **Account fan-out.** The new object raises an S3 event through Amazon EventBridge. The Account Reader function reads the list and sends one message per account to the active-accounts queue.
3. **Case retrieval.** The Case Retrieval function assumes `Support-Case-Analysis-Role` in each member account, calls `support:DescribeCases` for the trailing `lookbackMonths`, keeps resolved cases only, and skips any case already in the processed bucket. Each new case's metadata goes to the raw bucket, and the case is queued for annotation. Accounts without the role or without Business or Enterprise Support are skipped and counted in metrics; they never fail the run.
4. **Case annotation.** The Case Annotation function assumes the role again, pages through `support:DescribeCommunications`, stores the full conversation in the raw bucket, and queues the case for analysis.
5. **Analysis start.** The Start Step Function function consumes the summary queue with limited concurrency and starts one AWS Step Functions execution per case. Execution names are derived from the case, so duplicates are rejected.
6. **Bedrock analysis.** The `CaseAnalysis-<uniqueId>` state machine calls Amazon Bedrock three times (summary, root cause category, lifecycle category), then writes one enriched `data.json` to the processed bucket. Failures are retried with back-off; anything that still fails is recorded and sent to a dead-letter queue (DLQ) for scripted redrive.
7. **Cleanup.** A daily Case Cleanup function (22:00 UTC by default) removes half-processed cases from the raw bucket so the next run retries them, and publishes cleanup counts as metrics.
8. **Query and analyse.** The Glue crawler (09:00 UTC by default) registers new partitions so the data can be queried in Athena, exported to CSV, or explored in plain language from Kiro or Claude Desktop through the MCP server.

### Cost

You are responsible for the cost of the AWS services used while running this guidance. The table below is an indicative estimate for the `us-east-1` Region, at around **100 new resolved cases per month** with analytics and the MCP server turned on and moderate MCP use (about 1,000 MCP requests and 100 Bedrock-backed analyses per month). Prices were checked at the time of writing and change over time; use the [AWS Pricing Calculator](https://calculator.aws/) for your own estimate.

| AWS service | Dimensions | Cost (USD per month) |
|-------------|------------|----------------------|
| AWS WAF | 1 web ACL, 3 rules, under 1 million requests | 8.00 |
| Amazon CloudWatch | Up to 21 alarms, 1 dashboard, under 1 GB of logs, custom metrics | 2.00 – 7.00 |
| AWS Glue | Daily partition crawler run (10-minute minimum billing per run) | 1.50 – 4.50 |
| Amazon Bedrock (pipeline) | 100 cases × 3 calls to Claude Haiku 4.5, about 6,000 input and 400 output tokens per case | 1.00 |
| Amazon Bedrock (MCP) | About 100 analyses of about 10,000 input and 1,000 output tokens | 1.00 – 2.00 |
| AWS KMS | 1 customer managed key, rotation on, request charges | 1.00 – 1.50 |
| AWS Lambda, Amazon SQS, AWS Step Functions, Amazon EventBridge, Amazon DynamoDB, Amazon S3, Amazon API Gateway, Amazon Athena, AWS X-Ray | Pay-per-request use at this volume | 0.50 – 1.50 |
| **Total** | | **about 15 – 25** |

Bedrock, Lambda and Step Functions costs grow linearly with case volume. Athena and MCP costs depend on how often you query, not on how many cases are stored. Turning off the MCP server (`enableMcp: false`) removes the WAF charge. [docs/cost.md](docs/cost.md) has the detailed model, scaling examples, the built-in cost controls and an AWS Budgets example.

## Prerequisites

- **Node.js 20 LTS or later** and npm. The AWS CDK v2 CLI version is pinned in `package.json`; run it with `npx cdk`.
- **Python 3.12 or later**. Lambda assets are bundled locally with `pip` (downloading Linux ARM64 wheels, so the build machine needs access to PyPI). Docker or Finch is only needed as a fallback if local bundling fails.
- **AWS CLI v2**, authenticated to the **management account**, with the deployment permissions listed in [docs/permissions.md](docs/permissions.md).
- **Business or Enterprise Support** on the member accounts you want to analyse.
- **Trusted access for CloudFormation StackSets** turned on in AWS Organizations:

  ```bash
  aws organizations enable-aws-service-access --service-principal member.org.stacksets.cloudformation.amazonaws.com
  ```

  You can also turn it on from the CloudFormation console (**StackSets**, then **Activate trusted access**).
- **Amazon Bedrock** with Claude Haiku 4.5 (or Claude Sonnet 4.5) available through the global cross-Region inference profile in your chosen Region. The solution's IAM policies let Bedrock subscribe to the approved models on first use, so you don't need to enable model access by hand.

## Deployment steps

The full walkthrough, including every configuration field and a multi-environment setup, is in [docs/installation.md](docs/installation.md).

```bash
# 1. Clone and install
git clone https://github.com/bsadkins/factorytestsample2.git && cd factorytestsample2
npm ci
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements-dev.txt

# 2. Configure
cp config/example.json config/prod.json
aws organizations describe-organization --query 'Organization.Id' --output text   # -> orgId
aws sts get-caller-identity --query Account --output text                          # -> managementAccountId
# Edit config/prod.json: uniqueId, orgId, managementAccountId, region, memberRoleTargets,
# enableAnalytics, enableMcp, alarmEmail, bedrockModelId

# 3. Verify locally (lint, type-check, tests, synth, cdk-nag)
npm run verify

# 4. Bootstrap the management account (once per account/Region)
npx cdk bootstrap aws://<managementAccountId>/<region>

# 5. Review and deploy
npx cdk diff --all -c env=prod
npx cdk deploy --all -c env=prod --require-approval broadening

# 6. Confirm the SNS email subscription for alarms
```

The member-account role is deployed automatically to the targeted OUs through the StackSet in step 5, and new accounts receive it when they join. No per-account manual step is needed.

Configuration is validated at synth time: an invalid file stops `npm run verify`, `cdk diff` and `cdk deploy` with a list of every problem. See [docs/configuration.md](docs/configuration.md) for the field reference.

## Deployment validation

```bash
# Stacks healthy
aws cloudformation list-stacks --stack-status-filter CREATE_COMPLETE UPDATE_COMPLETE \
  --query "StackSummaries[?starts_with(StackName,'CaseInsights')].StackName"

# StackSet instances deployed to member accounts
aws cloudformation list-stack-instances --stack-set-name CaseInsights-MemberRole-<uniqueId> \
  --call-as SELF --query 'Summaries[].[Account,Status]' --output table

# Trigger a first run instead of waiting for the schedule
aws lambda invoke --function-name Lambda-AccountLookup-<uniqueId> /dev/stdout

# After processing, refresh partitions and query
aws glue start-crawler --name case-insights-partition-crawler-<uniqueId>
# In Athena (workgroup CaseInsights-<uniqueId>):
#   SELECT RCA_Category, count(*) FROM case_summary GROUP BY 1 ORDER BY 2 DESC;
```

Expected results:

- The core, member-role and (if enabled) analytics and MCP stacks are listed.
- Every targeted member account reports a stack instance status of `CURRENT`.
- After the first run, the CloudWatch dashboard `CaseInsights-<uniqueId>` shows accounts discovered, cases retrieved and cases processed, with no alarms in the `ALARM` state and no messages in the DLQs.
- The Athena query returns one row per RCA category, and every value is in the allowed list in [docs/prompts.md](docs/prompts.md).

## Running the guidance

Once deployed, the solution runs unattended:

| Schedule (UTC, default) | What runs |
|-------------------------|-----------|
| 00:00 daily | Account lookup, then case retrieval, annotation and Bedrock analysis for new resolved cases |
| 09:00 daily | Glue partition crawler, so new cases become visible in Athena |
| 22:00 daily | Case cleanup of half-processed cases, so they are retried on the next run |

Each case is analysed once. Cases already in the processed bucket are not fetched again and never trigger Bedrock again. Use the results:

- **Athena:** query the `case_summary` table in workgroup `CaseInsights-<uniqueId>`. See [docs/athena.md](docs/athena.md) for the schema and a library of example queries.
- **CSV:** export everything for Power BI or Excel without Athena using `scripts/generate_csv_insights.py`. See [docs/csv_export.md](docs/csv_export.md).
- **Kiro or Claude Desktop:** ask questions such as "which services drive most of our cases?" or "are incidents clustering on Mondays?" through the MCP server. See [docs/mcp-server-deployment.md](docs/mcp-server-deployment.md).
- **Amazon QuickSight (optional):** build dashboards on the Athena table. See [docs/installation.md](docs/installation.md#optional-amazon-quicksight).

[docs/usage.md](docs/usage.md) covers day-to-day use, triggering a run by hand and reading the dashboard. [docs/runbook.md](docs/runbook.md) explains what to do when an alarm fires.

### Connecting Kiro to the MCP server

1. Get the endpoint from the stack output: `aws cloudformation describe-stacks --stack-name CaseInsightsMcpStack-<uniqueId> --query 'Stacks[0].Outputs'`.
2. Copy `.kiro/settings/mcp.json.example` to `.kiro/settings/mcp.json`, then set `MCP_SERVER_URL` and `AWS_REGION`.
3. Make sure your local credentials belong to a principal listed in `mcpAllowedPrincipals`.

`scripts/mcp_aws_client.py` bridges the MCP stdio transport to the IAM-authenticated HTTPS endpoint and signs every request with SigV4 using your local AWS credentials. Set `AWS_PROFILE` in the same file if you use a named profile.

### Updating

- Code, prompt or config changes: `npm run verify && npx cdk deploy --all -c env=prod`.
- Reprocess historical cases after a prompt change (opt-in): `python scripts/reprocess-cases.py --from <date> --to <date>`.

The reprocess script only reports what it would do until you add `--yes`. See [docs/prompts.md](docs/prompts.md) before changing templates or categories.

## MCP tools

When `enableMcp` is `true`, the MCP server exposes eight tools. All queries run in the solution's Athena workgroup, so its bytes-scanned limit applies.

| Tool | What it does |
|------|--------------|
| `query_athena` | Runs a read-only SQL statement (`SELECT`, `SHOW`, `DESCRIBE` or `WITH` only, up to 10,000 characters) against the `case_summary` table and returns up to 1,000 rows (100 by default). |
| `analyze_with_bedrock` | Sends an analysis prompt, with optional supporting data, to the approved Bedrock model. |
| `get_case_summary` | Returns the distribution of cases by RCA category, with optional date, account, service and severity filters. |
| `analyze_case_summaries` | Uses Bedrock to summarise and analyse up to 200 case summaries in a required start and end date range. |
| `get_temporal_patterns` | Returns case counts by day of week, week of month and month (UTC). |
| `get_rca_analysis` | Returns RCA categories with counts, percentages, top services and optional example reasons. |
| `get_lifecycle_analysis` | Returns resilience-lifecycle categories with counts, percentages, top services, top RCA categories and optional example reasons. |
| `get_service_trends` | Returns case counts by service, period (day, week or month) and RCA category. |

[docs/mcp-server-deployment.md](docs/mcp-server-deployment.md) has the full argument reference and example prompts for each tool.

## Next steps

- Tune the schedules, lookback window, retention and Bedrock concurrency in [docs/configuration.md](docs/configuration.md).
- Review the security controls and shared-responsibility guidance in [docs/security.md](docs/security.md) with your security and legal teams.
- Customise the root cause and lifecycle taxonomies safely by following [docs/prompts.md](docs/prompts.md).
- Set alarm thresholds for production and subscribe your on-call channel to the SNS topic; see [docs/monitoring.md](docs/monitoring.md).
- Set up an AWS Budget for the solution; see [docs/cost.md](docs/cost.md#setting-up-an-aws-budget).
- Contribute improvements; see [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/development.md](docs/development.md).

## Cleanup

```bash
npx cdk destroy --all -c env=prod
```

In prod, the KMS key, the five data buckets and the DynamoDB idempotency table are retained by design so that case data is not lost by accident. In dev, they are deleted with the stacks. The API Gateway CloudWatch Logs role and account setting are retained in every environment because they are shared across the account. [docs/installation.md](docs/installation.md#teardown) explains how to empty and delete the retained resources by hand, and how to remove the StackSet instances if `cdk destroy` doesn't. [docs/resources.md](docs/resources.md) lists the removal policy of every resource.

## FAQ, known issues and limitations

**Do I need to deploy anything in each member account?**
No. The StackSet deploys the member-account role to every account in the targeted OUs, including accounts that join later.

**Why are some accounts skipped?**
The AWS Support API needs Business or Enterprise Support. Accounts without a qualifying plan, accounts where the role is missing, and the management account itself are skipped and counted in the `AccountsSkippedNoSupportPlan`, `AccountsSkippedNoRole` and `AccountsExcluded` metrics. The run carries on.

**Will changing a prompt reprocess existing cases?**
No. Existing records keep the `Prompt_Version` they were analysed with. Reprocessing is opt-in through `scripts/reprocess-cases.py`.

**Can I use a model other than Claude Haiku 4.5?**
Only Claude Sonnet 4.5 through the global cross-Region inference profile `global.anthropic.claude-sonnet-4-5-20250929-v1:0`. Synth rejects any other value, and IAM denies invocation of any other model.

**Why does a new case not appear in Athena straight away?**
New cases appear in Athena only after the partition crawler runs. Start it by hand with `aws glue start-crawler --name case-insights-partition-crawler-<uniqueId>`.

Known limitations:

- Only resolved cases are processed. Open or pending cases are out of scope.
- One AWS Organization per deployment. You can deploy the solution more than once in the same account with different `uniqueId` values, but each deployment reads one Organization.
- The solution depends on Amazon Bedrock and Claude Haiku 4.5 (or Sonnet 4.5) being available through the global cross-Region inference profile in the chosen Region.
- New cases show up in Athena only after a crawler run.
- The AWS Support API is called through `supportApiRegion` (default `us-east-1`).

[docs/troubleshooting.md](docs/troubleshooting.md) lists symptoms, causes and fixes for common problems.

## Documentation

| Document | Contents |
|----------|----------|
| [docs/architecture.md](docs/architecture.md) | Architecture diagrams, components per stack and construct, data flow, S3 layout, record schema and design decisions |
| [docs/installation.md](docs/installation.md) | Full deployment guide, multi-environment deployment, Kiro setup, updating, teardown and optional QuickSight |
| [docs/configuration.md](docs/configuration.md) | Reference for every configuration field, example configs and synth-time validation |
| [docs/permissions.md](docs/permissions.md) | Deployer policy, every IAM role the solution creates, the member-account role and analyst permissions |
| [docs/security.md](docs/security.md) | Threat model, data classification, encryption, API controls, cdk-nag suppressions and shared responsibility |
| [docs/resources.md](docs/resources.md) | Inventory of every AWS resource, naming convention, dependencies and removal policies |
| [docs/usage.md](docs/usage.md) | Day-to-day use, manual runs, the dashboard, Athena, QuickSight, CSV and Kiro |
| [docs/athena.md](docs/athena.md) | Analytics setup, table schema, partitions and example queries |
| [docs/csv_export.md](docs/csv_export.md) | Exporting processed cases to CSV for Power BI or Excel |
| [docs/mcp-server-deployment.md](docs/mcp-server-deployment.md) | MCP server architecture, security, client setup and tool reference |
| [docs/prompts.md](docs/prompts.md) | Prompt design, RCA and lifecycle taxonomies, customisation, versioning and reprocessing |
| [docs/monitoring.md](docs/monitoring.md) | Metrics, alarms, dashboard, tracing and notifications |
| [docs/logging.md](docs/logging.md) | Log groups, structured log fields and CloudWatch Logs Insights queries |
| [docs/runbook.md](docs/runbook.md) | What to do for each alarm, DLQ redrive and other operational procedures |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Symptom, cause and fix for common problems |
| [docs/development.md](docs/development.md) | Local development, tests, linting, cdk-nag workflow and CI |
| [docs/cost.md](docs/cost.md) | Detailed cost model, scaling, cost controls and AWS Budgets |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to raise issues and pull requests |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Code of conduct |
| [CHANGELOG.md](CHANGELOG.md) | Release notes |
| [LICENSE](LICENSE) | Licence terms |

## Revisions

See [CHANGELOG.md](CHANGELOG.md) for versioned release notes.

## Notices

*Customers are responsible for making their own independent assessment of the information in this Guidance. This Guidance: (a) is for informational purposes only, (b) represents AWS current product offerings and practices, which are subject to change without notice, and (c) does not create any commitments or assurances from AWS and its affiliates, suppliers or licensors. AWS products or services are provided "as is" without warranties, representations, or conditions of any kind, whether express or implied. AWS responsibilities and liabilities to its customers are controlled by AWS agreements, and this Guidance is not part of, nor does it modify, any agreement between AWS and its customers.*

Support case content can include personal data and confidential information. Review [docs/security.md](docs/security.md) with your security, privacy and legal teams before you deploy the solution in production.

## Licence

This library is licensed under the MIT-0 Licence. See the [LICENSE](LICENSE) file.
