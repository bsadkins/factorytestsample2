# Installation guide

This guide deploys Case Insights into the management account of your AWS Organization with the AWS CDK. One configuration file and `npx cdk deploy --all` deploy the whole solution, including the member-account role in every targeted account. There is no manual packaging, bucket editing or per-account stack deployment.

- [Quick reference](#quick-reference)
- [Prerequisites](#prerequisites)
- [Step 0: Turn on trusted access for CloudFormation StackSets](#step-0-turn-on-trusted-access-for-cloudformation-stacksets)
- [Step 1: Clone and install](#step-1-clone-and-install)
- [Step 2: Configure](#step-2-configure)
- [Step 3: Verify locally](#step-3-verify-locally)
- [Step 4: Bootstrap the management account](#step-4-bootstrap-the-management-account)
- [Step 5: Review and deploy](#step-5-review-and-deploy)
- [Step 6: Confirm the alarm email subscription](#step-6-confirm-the-alarm-email-subscription)
- [Validation](#validation)
- [Multi-environment deployment (dev and prod)](#multi-environment-deployment-dev-and-prod)
- [Connecting Kiro to the MCP server](#connecting-kiro-to-the-mcp-server)
- [Updating](#updating)
- [Teardown](#teardown)
- [Optional: Amazon QuickSight](#optional-amazon-quicksight)

## Quick reference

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

## Prerequisites

| Requirement | Version or detail | Check |
|-------------|-------------------|-------|
| Node.js and npm | Node.js 20 LTS or later | `node --version` |
| AWS CDK v2 CLI | Pinned in `package.json` (`aws-cdk` 2.1149.0) and installed by `npm ci`; always run it as `npx cdk` | `npx cdk --version` |
| Python | 3.12 or later, with `venv` and `pip` | `python3 --version` |
| AWS CLI | v2 | `aws --version` |
| Docker or Finch | Optional. Lambda assets are bundled locally with `pip`, which downloads Linux ARM64 wheels from PyPI, so the build machine needs access to PyPI. Docker or Finch is only used as a fallback if local bundling fails. | `docker --version` |
| AWS credentials | For the **management account**, with the permissions in [permissions.md](permissions.md#deploying-principal) | `aws sts get-caller-identity` |
| AWS Support plan | Business or Enterprise Support on the member accounts you want to analyse. Accounts without one are skipped and counted. | AWS Support Center in each account |
| Amazon Bedrock | Claude Haiku 4.5 (or Claude Sonnet 4.5) available through the global cross-Region inference profile in your Region | `aws bedrock list-inference-profiles --region <region> --query "inferenceProfileSummaries[?contains(inferenceProfileId,'global.anthropic.claude-haiku-4-5')].inferenceProfileId"` |

To use a specific Python interpreter for Lambda bundling, set `CASE_INSIGHTS_PYTHON` to its path; otherwise `python3` is used.

You don't need to enable Bedrock model access in the console. The Bedrock-calling roles are allowed to subscribe to the two approved models on first use, and every other model is denied.

## Step 0: Turn on trusted access for CloudFormation StackSets

The member-account role is deployed by a service-managed StackSet, which needs trusted access between CloudFormation StackSets and AWS Organizations. Turn it on once per Organization, from the management account:

```bash
aws organizations enable-aws-service-access --service-principal member.org.stacksets.cloudformation.amazonaws.com
```

Alternatively, open the CloudFormation console, choose **StackSets**, and choose **Activate trusted access**.

Check that it is on:

```bash
aws organizations list-aws-service-access-for-organization \
  --query "EnabledServicePrincipals[?ServicePrincipal=='member.org.stacksets.cloudformation.amazonaws.com']"
```

The output must contain one entry. If it is empty, the StackSet deployment in step 5 fails.

## Step 1: Clone and install

```bash
git clone https://github.com/bsadkins/factorytestsample2.git && cd factorytestsample2
npm ci
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements-dev.txt
```

- `npm ci` installs the exact versions in `package-lock.json`, including the CDK CLI and `aws-cdk-lib`.
- `requirements-dev.txt` is a hash-pinned lock file. It installs the test and lint tools and the dependencies of the operator scripts in `scripts/` (boto3 and pandas).

Keep the virtual environment active for the remaining steps (`source .venv/bin/activate` in each new shell).

## Step 2: Configure

Create the configuration for your environment from the example, and look up your Organization and account IDs:

```bash
cp config/example.json config/prod.json
aws organizations describe-organization --query 'Organization.Id' --output text   # -> orgId
aws sts get-caller-identity --query Account --output text                          # -> managementAccountId
```

The repository ships `config/dev.json` and `config/prod.json` with example values; the copy replaces `config/prod.json` with the example. Find the root and OU IDs to target:

```bash
aws organizations list-roots --query 'Roots[].[Id,Name]' --output table
aws organizations list-organizational-units-for-parent --parent-id <root-id> \
  --query 'OrganizationalUnits[].[Id,Name]' --output table
```

Edit `config/prod.json`. At a minimum, set `uniqueId`, `orgId`, `managementAccountId`, `region`, `memberRoleTargets`, `enableAnalytics`, `enableMcp`, `alarmEmail` and `bedrockModelId`. The table below explains every field. [configuration.md](configuration.md) has the types, ranges, cross-field rules and example files.

| Field | Set it to | Notes |
|-------|-----------|-------|
| `uniqueId` | A short lowercase name, for example `ciprod` (3–12 letters or digits) | Appears in every resource name. Use a different value for each deployment in the same account. |
| `orgId` | The `orgId` from the command above | Scopes all cross-account trust to your Organization. |
| `managementAccountId` | The account ID from the command above | Must be the management account; the stacks deploy here and this account is excluded from collection. |
| `region` | The Region to deploy into, for example `us-east-1` | Must offer the Bedrock global cross-Region inference profile for your model. Member roles are deployed to this Region only, which is enough because IAM is global. |
| `environment` | `prod` (or `dev`) | `prod` retains data, turns on DynamoDB deletion protection and requires `alarmEmail`. |
| `enableAnalytics` | `true` | Creates the Glue and Athena resources. Needed for the MCP server. |
| `enableMcp` | `true` to deploy the MCP server, otherwise `false` | Adds the API Gateway, WAF and MCP Lambda function. |
| `memberRoleTargets` | Root ID (`r-...`) for the whole Organization, or a list of OU IDs (`ou-...`) | Accounts in these targets get the member role, including accounts that join later. |
| `memberRoleName` | Leave as `Support-Case-Analysis-Role` unless the name is taken | Must be unique per deployment if two deployments target the same accounts. |
| `bedrockModelId` | `global.anthropic.claude-haiku-4-5-20251001-v1:0` (default) or `global.anthropic.claude-sonnet-4-5-20250929-v1:0` | Sonnet costs about three times as much per token. |
| `bedrockMaxTokens` | `1000` | Enough for the summary and classification responses. |
| `bedrockMaxConcurrency` | `2` | Caps parallel Bedrock calls. Raise it with your Bedrock quotas to process a large backlog faster. |
| `lookbackMonths` | `12` | Months of resolved cases each run looks at (the Support API keeps 12 months). |
| `rawRetentionDays` | `90` | Retention of raw case data, which includes full case conversations. Shorten it to reduce the amount of personal data you hold. |
| `processedIaTransitionDays` | `90` | When processed records move to Infrequent Access. |
| `logRetentionDays` | `90` | Retention of every log group. Must be a CloudWatch Logs retention value. |
| `alarmEmail` | Your operations mailbox or distribution list | Required for `prod`. |
| `mcpAllowedPrincipals` | Role ARNs of the people or tools that use the MCP server | Required when `enableMcp` is `true`. Use the role ARN, including any path, not an assumed-role session ARN. |
| `schedules` | Leave the defaults (00:00, 22:00 and 09:00 UTC) | Account lookup and cleanup accept `cron(...)` or `rate(...)`; the crawler accepts `cron(...)` only. |
| `dlqMaxReceiveCount` | `3` | Receives before a message moves to its DLQ. |
| `athenaBytesScannedCutoffBytes` | `1073741824` (1 GiB) | Per-query scan limit in the Athena workgroup. |
| `cleanupStaleAfterHours` | Leave at `12` | Age at which an unfinished case is cleaned up and retried. |
| `failedRetentionDays` | Leave at `14` | How long raw data for failed cases is kept for redrive. |
| `supportApiRegion` | Leave at `us-east-1` | Region of the AWS Support API endpoint. |
| `mcpThrottleRateLimit`, `mcpThrottleBurstLimit` | Leave at `10` and `20` | API Gateway stage throttling. |
| `mcpWafRateLimit` | Leave at `300` | Requests per IP address per 5 minutes before WAF blocks. |
| `mcpAuthFailureAlarmThreshold` | Leave at `10` | Rejected MCP requests in 5 minutes that raise an alarm. |

The configuration is validated when you run any CDK command. If something is wrong, you get a list of every problem; see [configuration.md](configuration.md#validation-at-synth-time).

## Step 3: Verify locally

```bash
npm run verify
```

This runs linting (ESLint and ruff), type checks (`tsc` and mypy), the Python unit tests with coverage, the CDK assertion and snapshot tests, and `cdk synth` for every file in `config/` with cdk-nag. It needs no AWS credentials and makes no AWS calls. It must pass before you deploy. If it fails, [troubleshooting.md](troubleshooting.md) lists common causes.

The synthesised templates and cdk-nag reports are written to `cdk.out/<env>/`.

## Step 4: Bootstrap the management account

Bootstrap once per account and Region. If the account and Region are already bootstrapped with the default qualifier (`hnb659fds`), you can skip this step.

```bash
npx cdk bootstrap aws://<managementAccountId>/<region>
```

Bootstrapping creates the `CDKToolkit` stack: an assets bucket, an ECR repository, and the `cdk-hnb659fds-*` roles the CDK uses to deploy. It needs broader permissions than a normal deployment; see [permissions.md](permissions.md#bootstrapping).

By default the CloudFormation execution role created by bootstrapping has `AdministratorAccess`. To narrow it, pass `--cloudformation-execution-policies <policy-arn>` with a policy that covers every service in [resources.md](resources.md), including StackSet and Organizations permissions for the member-role StackSet.

## Step 5: Review and deploy

```bash
npx cdk diff --all -c env=prod
npx cdk deploy --all -c env=prod --require-approval broadening
```

- `cdk diff` shows every resource and IAM change. On a first deployment, everything is new.
- `--require-approval broadening` stops and asks you to confirm (`y`) whenever the deployment adds or widens IAM permissions or security group rules. Review the list before you confirm.
- The CDK deploys the stacks in dependency order: `CaseInsightsCoreStack-<uniqueId>`, then `CaseInsightsMemberRoleStackSet-<uniqueId>` and `CaseInsightsAnalyticsStack-<uniqueId>`, then `CaseInsightsMcpStack-<uniqueId>`.
- The member-role stack waits until the StackSet has deployed the role to every account in `memberRoleTargets`. With many accounts this can take a while; the StackSet deploys to 25% of accounts at a time and tolerates failures in up to 10%.
- Lambda code, the shared layers and the prompt templates are bundled and uploaded by the CDK as assets. There is nothing to package by hand.

Keep the stack outputs; you need them for validation and for the MCP client:

```bash
aws cloudformation describe-stacks --stack-name CaseInsightsCoreStack-<uniqueId> --query 'Stacks[0].Outputs' --output table
```

## Step 6: Confirm the alarm email subscription

If you set `alarmEmail`, Amazon SNS sends a message titled **AWS Notification - Subscription Confirmation** to that address. Choose **Confirm subscription**. Until you do, alarms are published to the `CaseInsights-Alarms-<uniqueId>` topic but not delivered.

Check the subscription:

```bash
aws sns list-subscriptions-by-topic \
  --topic-arn "$(aws cloudformation describe-stacks --stack-name CaseInsightsCoreStack-<uniqueId> \
    --query "Stacks[0].Outputs[?OutputKey=='AlarmTopicArn'].OutputValue" --output text)" \
  --query 'Subscriptions[].[Endpoint,SubscriptionArn]' --output table
```

A `SubscriptionArn` of `PendingConfirmation` means the email has not been confirmed yet. See [monitoring.md](monitoring.md) to add other subscribers, such as a chat channel.

## Validation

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

What to expect:

1. **Stacks:** `CaseInsightsCoreStack-<uniqueId>`, `CaseInsightsMemberRoleStackSet-<uniqueId>` and, if enabled, `CaseInsightsAnalyticsStack-<uniqueId>` and `CaseInsightsMcpStack-<uniqueId>`.
2. **StackSet instances:** one row per targeted member account with status `CURRENT`. The management account is never a target of a service-managed StackSet, which is expected because it is excluded from collection.
3. **First run:** the invocation returns JSON with the `runId`, the S3 `key` of the account list, the number of accounts written to the list (`accountCount`) and the number excluded (`excluded`). The rest of the pipeline runs asynchronously: case retrieval, annotation and Bedrock analysis can take from a few minutes to a few hours, depending on the number of accounts and cases and on `bedrockMaxConcurrency`. Follow progress on the `CaseInsights-<uniqueId>` dashboard or in the Step Functions console for `CaseAnalysis-<uniqueId>`.
4. **Crawler:** start it after executions have finished. It takes a few minutes; check with `aws glue get-crawler --name case-insights-partition-crawler-<uniqueId> --query 'Crawler.State'` until it returns `READY`.
5. **Athena:** in the Athena console, choose the `CaseInsights-<uniqueId>` workgroup and the `case_insights_<uniqueId>` database, then run the query. Every category must be one of the values in [prompts.md](prompts.md).

You can also run the query from the CLI:

```bash
aws athena start-query-execution --work-group CaseInsights-<uniqueId> \
  --query-execution-context Database=case_insights_<uniqueId> \
  --query-string "SELECT RCA_Category, count(*) FROM case_summary GROUP BY 1 ORDER BY 2 DESC"
aws athena get-query-results --query-execution-id <query-execution-id> --output table
```

A healthy deployment has no alarms in the `ALARM` state and no messages in the DLQs:

```bash
aws cloudwatch describe-alarms --alarm-name-prefix CaseInsights-<uniqueId>- --state-value ALARM \
  --query 'MetricAlarms[].AlarmName'
```

If cases don't appear, check the `AccountsSkippedNoRole` and `AccountsSkippedNoSupportPlan` metrics on the dashboard and see [troubleshooting.md](troubleshooting.md).

## Multi-environment deployment (dev and prod)

Each environment has its own file in `config/` and is selected with `-c env=<name>`. Without `-c env`, the CDK uses `dev`.

```bash
npx cdk diff --all -c env=dev
npx cdk deploy --all -c env=dev --require-approval broadening
```

Both environments deploy into the management account, because the Organizations API used for account discovery is called there. To run dev and prod side by side:

- Give each a different `uniqueId` (for example `cidev` and `ciprod`). Every resource name, including stack names, buckets and the StackSet, includes it.
- Point dev at a test OU in `memberRoleTargets`. If dev and prod target the same accounts, also give dev a different `memberRoleName` (for example `Support-Case-Analysis-Role-dev`); two StackSets can't create a role with the same name in the same account.
- Use `"environment": "dev"` for dev, so its data is deleted when you destroy it, and shorter retention periods if you like.
- With `enableMcp` in both, each MCP stack sets the account-level API Gateway CloudWatch Logs role for the Region. Both point at an equivalent role, so the last deployment wins without any effect on logging.

The [example dev configuration](configuration.md#example-dev-configuration) is a good starting point. To promote a change, deploy and validate it with `-c env=dev` first, then deploy with `-c env=prod`.

## Connecting Kiro to the MCP server

Requires `enableMcp: true`.

1. Get the endpoint from the stack output: `aws cloudformation describe-stacks --stack-name CaseInsightsMcpStack-<uniqueId> --query 'Stacks[0].Outputs'`.
2. Copy `.kiro/settings/mcp.json.example` to `.kiro/settings/mcp.json`, then set `MCP_SERVER_URL` and `AWS_REGION`.
3. Make sure your local credentials belong to a principal listed in `mcpAllowedPrincipals`.

In detail:

```bash
aws cloudformation describe-stacks --stack-name CaseInsightsMcpStack-<uniqueId> \
  --query "Stacks[0].Outputs[?OutputKey=='McpServerUrl'].OutputValue" --output text
cp .kiro/settings/mcp.json.example .kiro/settings/mcp.json
```

In `.kiro/settings/mcp.json`:

- replace `<absolute-path-to-repo>` with the path of your clone;
- set `MCP_SERVER_URL` to the `McpServerUrl` output (it ends in `/v1/mcp`) and `AWS_REGION` to the deployment Region;
- set `AWS_PROFILE` to the named profile for an allowed principal, or remove the line to use your default credentials;
- set `command` to a Python interpreter that has boto3, for example `<absolute-path-to-repo>/.venv/bin/python`.

`scripts/mcp_aws_client.py` is a stdio-to-HTTPS bridge. Kiro starts it as a local MCP server; it signs every request with SigV4 using your local credentials and forwards it to the IAM-authenticated API. Check it outside Kiro first:

```bash
echo '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | \
  MCP_SERVER_URL=<McpServerUrl> AWS_REGION=<region> python scripts/mcp_aws_client.py
```

The response lists the eight tools. A 403 error means your credentials don't belong to a principal in `mcpAllowedPrincipals`, or the principal is outside the Organization; see [permissions.md](permissions.md#calling-the-mcp-server). For Claude Desktop, tool examples and `awscurl` testing, see [mcp-server-deployment.md](mcp-server-deployment.md).

## Updating

- Code, prompt or config changes: `npm run verify && npx cdk deploy --all -c env=prod`.
- Reprocess historical cases after a prompt change (opt-in): `python scripts/reprocess-cases.py --from <date> --to <date>`.

Notes:

- Changing a file in `src/templates/` creates a new version of the templates layer on the next deploy, and every function picks it up. Bump the version in `src/templates/manifest.json` when you change a template, so new records carry the new `Prompt_Version`.
- Existing cases are not reprocessed automatically. `scripts/reprocess-cases.py` shows what it would do and asks before queueing anything; see [prompts.md](prompts.md#reprocessing-historical-cases) for its options.
- To pick up new versions of dependencies, update the pinned versions, run `npm ci` or `pip install -r requirements-dev.txt`, then `npm run verify` and deploy.
- Run `npx cdk diff --all -c env=prod` before every production deployment. A second deployment with no changes shows no differences.

If a deployment fails, CloudFormation rolls the stack back. See [runbook.md](runbook.md#recovering-from-a-failed-deployment) for recovering from a failed deployment.

## Teardown

```bash
npx cdk destroy --all -c env=prod
```

`cdk destroy` asks for confirmation, then deletes the stacks in reverse dependency order. Deleting the member-role stack deletes the StackSet's instances, which removes the member role from every account.

### What is retained

| Resource | Name | `dev` | `prod` |
|----------|------|-------|--------|
| S3 buckets (account list, raw, processed, access logs, Athena results) | `ci-<uniqueId>-<acctlist\|raw\|processed\|accesslogs\|athena>-<managementAccountId>-<region>` | Emptied and deleted | Retained |
| DynamoDB idempotency table | `CaseInsights-Idempotency-<uniqueId>` | Deleted | Retained, with deletion protection on |
| KMS key | Alias `alias/case-insights-<uniqueId>` (the alias is deleted; the key is retained) | Scheduled for deletion after 7 days | Retained |
| API Gateway CloudWatch Logs role and account setting | Generated role name in the MCP stack | Retained | Retained |
| CDK bootstrap stack | `CDKToolkit` | Not managed by this app | Not managed by this app |

Retained resources keep their `Application`, `Environment` and `UniqueId` tags. Before you delete anything, make sure you no longer need the data, or copy it elsewhere. List them with:

```bash
aws resourcegroupstaggingapi get-resources --tag-filters Key=UniqueId,Values=<uniqueId> \
  --query 'ResourceTagMappingList[].ResourceARN' --output table
```

### Deleting retained resources by hand

Delete the resources in this order: buckets, then the table, then the KMS key. The data in the buckets and the table is encrypted with the key, so it must go first.

1. **Empty and delete the buckets.** The buckets are versioned, so `aws s3 rm --recursive` is not enough; every object version and delete marker must be removed. With the virtual environment active (boto3 is installed), run this for each bucket, leaving the access-logs bucket until last because the other buckets write their access logs to it:

   ```bash
   for purpose in acctlist raw processed athena accesslogs; do
     bucket="ci-<uniqueId>-${purpose}-<managementAccountId>-<region>"
     python3 -c 'import boto3, sys; b = boto3.resource("s3").Bucket(sys.argv[1]); b.object_versions.delete(); b.delete()' "$bucket" \
       && echo "deleted $bucket"
   done
   ```

   A `NoSuchBucket` error means the bucket was already gone (for example, `athena` when analytics was off). S3 delivers server access logs with a delay, so if deleting the access-logs bucket fails with `BucketNotEmpty`, run the command for `accesslogs` again later.

2. **Delete the idempotency table.** Turn off deletion protection first:

   ```bash
   aws dynamodb update-table --table-name CaseInsights-Idempotency-<uniqueId> --no-deletion-protection-enabled
   aws dynamodb delete-table --table-name CaseInsights-Idempotency-<uniqueId>
   ```

3. **Schedule deletion of the KMS key.** Find the key in the tag listing above (or in the `KmsKeyArn` output you saved), then:

   ```bash
   aws kms schedule-key-deletion --key-id <kms-key-arn> --pending-window-in-days 30
   ```

   You can cancel with `aws kms cancel-key-deletion --key-id <kms-key-arn>` during the waiting period. After it ends, anything still encrypted with the key can't be decrypted.

4. **API Gateway CloudWatch Logs role (optional).** This role is set at account level for each Region and is used by every API Gateway REST API in that Region that writes logs to CloudWatch. Only delete it if no other API needs it:

   ```bash
   aws apigateway get-account --query cloudwatchRoleArn --output text
   aws iam detach-role-policy --role-name <role-name> \
     --policy-arn arn:aws:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs
   aws iam delete-role --role-name <role-name>
   ```

5. **CDK bootstrap (optional).** Leave `CDKToolkit` in place if anything else in the account or Region is deployed with the CDK.

### If the StackSet instances are not removed

If `cdk destroy` fails on `CaseInsightsMemberRoleStackSet-<uniqueId>` (for example, because an account left the Organization or an instance is in a failed state), remove the instances and the StackSet with the CLI, then run `cdk destroy` again:

```bash
# See what is left
aws cloudformation list-stack-instances --stack-set-name CaseInsights-MemberRole-<uniqueId> \
  --call-as SELF --query 'Summaries[].[Account,Region,Status,StatusReason]' --output table

# Delete the instances for every target in memberRoleTargets
aws cloudformation delete-stack-instances --stack-set-name CaseInsights-MemberRole-<uniqueId> \
  --deployment-targets OrganizationalUnitIds=<root-or-ou-id> --regions <region> \
  --no-retain-stacks --call-as SELF

# Wait until the operation reports SUCCEEDED
aws cloudformation list-stack-set-operations --stack-set-name CaseInsights-MemberRole-<uniqueId> \
  --call-as SELF --query 'Summaries[0].[OperationId,Action,Status]' --output table

# Delete the empty StackSet, then retry the stack
aws cloudformation delete-stack-set --stack-set-name CaseInsights-MemberRole-<uniqueId> --call-as SELF
npx cdk destroy CaseInsightsMemberRoleStackSet-<uniqueId> -c env=prod
```

If the StackSet could not remove the role from an account that has left the Organization, it can no longer reach that account. Sign in to the account and delete the stack whose name starts with `StackSet-CaseInsights-MemberRole-<uniqueId>`, or delete the `Support-Case-Analysis-Role` role directly.

## Optional: Amazon QuickSight

QuickSight is not deployed by the CDK app. These steps build dashboards on the Athena table by hand. They need `enableAnalytics: true` and a QuickSight Enterprise edition subscription in the deployment Region. Case summaries can contain personal data, so share QuickSight analyses only with people who are allowed to see case content.

1. **Give QuickSight access to the data.** In QuickSight, open **Manage QuickSight**, then **Security & permissions**, then **Manage** under QuickSight access to AWS services. Select **Amazon Athena** and **Amazon S3**, and in Amazon S3 select the processed bucket `ci-<uniqueId>-processed-<managementAccountId>-<region>` and the Athena results bucket `ci-<uniqueId>-athena-<managementAccountId>-<region>`, with write permission for the results bucket.
2. **Let QuickSight use the KMS key.** The data and query results are encrypted with the solution's key. Grant the QuickSight service role access to it:

   ```bash
   aws kms create-grant --key-id <kms-key-arn> \
     --grantee-principal arn:aws:iam::<managementAccountId>:role/service-role/aws-quicksight-service-role-v0 \
     --operations Decrypt GenerateDataKey DescribeKey
   ```

   If your QuickSight account uses a different service role, use its ARN instead.
3. **Create the data set.** Choose **Datasets**, **New dataset**, then **Athena**. Name the data source, choose the `CaseInsights-<uniqueId>` workgroup, and validate the connection. Choose the `case_insights_<uniqueId>` database and the `case_summary` table.
4. **Import to SPICE.** Choose **Import to SPICE for quicker analytics**. SPICE keeps queries off Athena, so dashboard use does not add Athena scan charges.
5. **Schedule a refresh.** In the data set, add a daily refresh schedule after the crawler has run, for example 10:00 UTC with the default crawler schedule.
6. **Build visuals.** Useful starting points are RCA category counts (`rca_category`), lifecycle category by service (`lifecycle_category` and `servicecode`), cases over time (`timecreated`), and severity trends (`severitycode`). [athena.md](athena.md) has queries you can use as custom SQL data sets.

To remove QuickSight access later, delete the data set and data source, and revoke the KMS grant with `aws kms revoke-grant --key-id <kms-key-arn> --grant-id <grant-id>`.
