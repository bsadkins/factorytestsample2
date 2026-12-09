# Configuration reference

Every setting the solution uses comes from one typed JSON file per environment, `config/<env>.json`. Nothing is hard-coded: account IDs, the Region, the Bedrock model and every resource name are derived from this file.

- [How configuration is loaded](#how-configuration-is-loaded)
- [Required fields](#required-fields)
- [Optional fields](#optional-fields)
- [Schedules](#schedules)
- [Cross-field rules](#cross-field-rules)
- [Example dev configuration](#example-dev-configuration)
- [Example prod configuration](#example-prod-configuration)
- [Validation at synth time](#validation-at-synth-time)
- [Changing configuration after deployment](#changing-configuration-after-deployment)

## How configuration is loaded

1. The CDK app (`bin/case-insights.ts`) reads the `env` context value, for example `-c env=prod`. If you leave it out, it uses `dev`.
2. It loads `config/<env>.json`. The environment name must contain only lowercase letters, digits and hyphens.
3. `lib/config.ts` validates the file, applies defaults to optional fields, and stops the synth with a list of every problem if anything is wrong.

```bash
npx cdk synth -c env=dev            # uses config/dev.json
npx cdk deploy --all -c env=prod    # uses config/prod.json
```

`npm run synth` (and therefore `npm run verify`) synthesises every file in `config/` except `schema.json` and `example.json`, so every committed environment file must be valid.

`config/schema.json` is a JSON Schema that gives editors such as Visual Studio Code autocompletion and inline hints through the `"$schema": "./schema.json"` line. It is for editing only; the authoritative validation is in `lib/config.ts`.

Unknown fields are rejected, so a misspelt field name fails the synth instead of being silently ignored.

## Required fields

| Field | Type | Allowed values | Effect |
|-------|------|----------------|--------|
| `uniqueId` | string | 3–12 lowercase letters or digits (`^[a-z0-9]{3,12}$`) | Included in every stack and resource name (for example `CaseInsightsCoreStack-<uniqueId>` and `ci-<uniqueId>-raw-<account>-<region>`), so you can deploy the solution more than once in the same account. Changing it creates a completely new deployment. |
| `orgId` | string | Organization ID, `o-` followed by 10–32 lowercase letters or digits | Used in the member-role trust condition (`aws:PrincipalOrgID`), the `sts:AssumeRole` condition (`aws:ResourceOrgID`) and the MCP API resource policy. Get it with `aws organizations describe-organization --query 'Organization.Id' --output text`. |
| `managementAccountId` | string | 12 digits | Account that all stacks deploy into. The Account Lookup function excludes this account from collection. Get it with `aws sts get-caller-identity --query Account --output text`. |
| `region` | string | An AWS Region such as `us-east-1` | Region for every stack, and the single Region the StackSet deploys member roles into. |
| `environment` | string | `dev` or `prod` | Controls removal policies and protection settings; see [Environment differences](#environment-differences). |
| `memberRoleTargets` | list of strings | At least one root ID (`r-...`) or OU ID (`ou-...`) | Where the StackSet deploys the member-account role. Use the root ID to cover the whole Organization. Accounts that join a targeted OU later get the role automatically. |

### Environment differences

| Setting | `dev` | `prod` |
|---------|-------|--------|
| KMS key, S3 buckets, DynamoDB idempotency table | Deleted with the stack; buckets are emptied automatically | Retained when the stack is deleted |
| KMS key deletion waiting period | 7 days | 30 days |
| DynamoDB deletion protection | Off | On |
| `alarmEmail` | Optional | Required |

## Optional fields

| Field | Type | Default | Allowed values | Effect |
|-------|------|---------|----------------|--------|
| `enableAnalytics` | boolean | `true` | `true`, `false` | Deploys `CaseInsightsAnalyticsStack-<uniqueId>`: Glue database `case_insights_<uniqueId>`, table `case_summary`, the partition crawler, the Athena workgroup and its results bucket. |
| `enableMcp` | boolean | `false` | `true`, `false` | Deploys `CaseInsightsMcpStack-<uniqueId>`: the MCP API, AWS WAF web ACL and MCP Lambda function. Requires `enableAnalytics` and at least one entry in `mcpAllowedPrincipals`. |
| `memberRoleName` | string | `Support-Case-Analysis-Role` | A valid IAM role name, 1–64 characters | Name of the role the StackSet creates in member accounts and that the pipeline assumes. |
| `bedrockModelId` | string | `global.anthropic.claude-haiku-4-5-20251001-v1:0` | `global.anthropic.claude-haiku-4-5-20251001-v1:0` or `global.anthropic.claude-sonnet-4-5-20250929-v1:0` | Bedrock global cross-Region inference profile used by the pipeline and the MCP server. IAM policies allow only this model and deny every other one. Synth rejects any other value. |
| `bedrockMaxTokens` | integer | `1000` | 100–8192 | `max_tokens` sent with every Bedrock request. |
| `bedrockMaxConcurrency` | integer | `2` | 1–50 | Reserved concurrency of the three Bedrock-calling functions, and the maximum concurrency of the Start Step Function event source (at least 2, which is the SQS minimum). Raise it only within your Bedrock quotas. |
| `lookbackMonths` | integer | `12` | 1–12 | How many months of resolved cases each run looks at. The AWS Support API keeps case history for 12 months. |
| `rawRetentionDays` | integer | `90` | 1–3650 | Days before objects in the raw bucket (case metadata and conversations) expire. Must be longer than `cleanupStaleAfterHours`. |
| `processedIaTransitionDays` | integer | `90` | 30–3650 | Days before processed records move to S3 Standard-Infrequent Access. Processed records never expire automatically. |
| `logRetentionDays` | integer | `90` | 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288 or 3653 | Retention for every CloudWatch log group the solution creates. |
| `alarmEmail` | string | none | An email address | Subscribes the address to the alarm topic `CaseInsights-Alarms-<uniqueId>`. The recipient must confirm the subscription. Required when `environment` is `prod`. |
| `mcpAllowedPrincipals` | list of strings | `[]` | IAM role or user ARNs, for example `arn:aws:iam::<account>:role/<name>` | Principals allowed to call the MCP API. Everyone else is denied by the API resource policy. Use role ARNs, including any path (for IAM Identity Center roles, `role/aws-reserved/sso.amazonaws.com/...`); the policy matches `aws:PrincipalArn`, which is the role ARN for an assumed-role session. Synth rejects assumed-role session ARNs (`arn:aws:sts::<account>:assumed-role/...`) because the policy could never match them. |
| `schedules` | object | See [Schedules](#schedules) | See [Schedules](#schedules) | When the account lookup, cleanup and crawler run. |
| `dlqMaxReceiveCount` | integer | `3` | 1–20 | Receives before a message moves from the active-accounts, annotation or summary queue to its DLQ. |
| `athenaBytesScannedCutoffBytes` | integer | `1073741824` (1 GiB) | At least 10,000,000 | Per-query data scanned limit enforced by the Athena workgroup. Queries that exceed it are cancelled. Applies to the MCP server and to anyone querying in the workgroup. |
| `cleanupStaleAfterHours` | integer | `12` | 1–168 | Age after which a case folder in the raw bucket with no processed record is treated as stale and deleted by the cleanup function, so the next run retries it. |
| `failedRetentionDays` | integer | `14` | 1–14 | How long the cleanup function keeps raw data for cases that reached the failure handler, so a DLQ redrive can still use it. The maximum matches the 14-day DLQ message retention. |
| `supportApiRegion` | string | `us-east-1` | An AWS Region | Region whose AWS Support API endpoint the pipeline calls. |
| `mcpThrottleRateLimit` | integer | `10` | 1–10000 | Steady-state requests per second allowed by the MCP API stage. |
| `mcpThrottleBurstLimit` | integer | `20` | 1–5000 | Burst limit of the MCP API stage. |
| `mcpWafRateLimit` | integer | `300` | 10–2,000,000,000 | Requests allowed from one IP address in any 5-minute window before AWS WAF blocks it. |
| `mcpAuthFailureAlarmThreshold` | integer | `10` | 1–100000 | Number of rejected MCP requests in 5 minutes (API Gateway access-log entries with an `ACCESS_DENIED`, `MISSING_AUTHENTICATION_TOKEN`, `INVALID_SIGNATURE`, `EXPIRED_TOKEN` or `UNAUTHORIZED` error type) that raises the `CaseInsights-<uniqueId>-McpAuthFailures` alarm. |

## Schedules

All expressions are evaluated in UTC.

| Field | Default | Format | What it runs |
|-------|---------|--------|--------------|
| `schedules.accountLookup` | `cron(0 0 * * ? *)` (00:00 daily) | EventBridge Scheduler `cron(...)` or `rate(...)` | Account Lookup function, which starts the daily run |
| `schedules.cleanup` | `cron(0 22 * * ? *)` (22:00 daily) | EventBridge Scheduler `cron(...)` or `rate(...)` | Case Cleanup function |
| `schedules.crawler` | `cron(0 9 * * ? *)` (09:00 daily) | AWS Glue `cron(...)` only | Partition crawler, so new cases appear in Athena |

You can set any subset of the three; missing entries keep their defaults. The `CaseInsights-<uniqueId>-DailyRunMissing` alarm expects a heartbeat at least once every 24 hours, so if you schedule the account lookup less often than daily, expect that alarm to fire.

## Cross-field rules

Synth also fails when:

- `memberRoleTargets` is empty;
- `enableMcp` is `true` but `enableAnalytics` is `false`;
- `enableMcp` is `true` but `mcpAllowedPrincipals` is empty;
- `rawRetentionDays` is not longer than `cleanupStaleAfterHours` (expressed in days);
- `environment` is `prod` and `alarmEmail` is missing.

## Example dev configuration

A low-retention development deployment with the MCP server turned on. Without `alarmEmail`, alarms still publish to the SNS topic, but nobody is notified until you subscribe.

```json
{
  "$schema": "./schema.json",
  "uniqueId": "cidev",
  "orgId": "<orgId>",
  "managementAccountId": "<managementAccountId>",
  "region": "us-east-1",
  "environment": "dev",
  "enableAnalytics": true,
  "enableMcp": true,
  "memberRoleTargets": ["<ou-id-of-a-test-ou>"],
  "bedrockModelId": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
  "bedrockMaxConcurrency": 2,
  "lookbackMonths": 12,
  "rawRetentionDays": 30,
  "logRetentionDays": 30,
  "mcpAllowedPrincipals": ["arn:aws:iam::<managementAccountId>:role/<developer-role>"]
}
```

## Example prod configuration

Retains data, turns on DynamoDB deletion protection, and sends alarms to an email address. This is the content of `config/example.json` with placeholders.

```json
{
  "$schema": "./schema.json",
  "uniqueId": "ciprod",
  "orgId": "<orgId>",
  "managementAccountId": "<managementAccountId>",
  "region": "us-east-1",
  "environment": "prod",
  "enableAnalytics": true,
  "enableMcp": true,
  "memberRoleTargets": ["<root-id-or-ou-id>"],
  "memberRoleName": "Support-Case-Analysis-Role",
  "bedrockModelId": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
  "bedrockMaxTokens": 1000,
  "bedrockMaxConcurrency": 2,
  "lookbackMonths": 12,
  "rawRetentionDays": 90,
  "processedIaTransitionDays": 90,
  "logRetentionDays": 90,
  "alarmEmail": "<alarm-email-address>",
  "mcpAllowedPrincipals": ["arn:aws:iam::<managementAccountId>:role/<analyst-role>"],
  "schedules": {
    "accountLookup": "cron(0 0 * * ? *)",
    "cleanup": "cron(0 22 * * ? *)",
    "crawler": "cron(0 9 * * ? *)"
  },
  "dlqMaxReceiveCount": 3,
  "athenaBytesScannedCutoffBytes": 1073741824
}
```

To find your root and OU IDs:

```bash
aws organizations list-roots --query 'Roots[].[Id,Name]' --output table
aws organizations list-organizational-units-for-parent --parent-id <root-id> \
  --query 'OrganizationalUnits[].[Id,Name]' --output table
```

## Validation at synth time

`cdk synth`, `cdk diff`, `cdk deploy` and `npm run verify` all validate the configuration before they build anything. Validation collects every problem, so one run reports them all. For example, this file:

```json
{
  "uniqueId": "CI-Prod",
  "orgId": "<orgId>",
  "managementAccountId": "<managementAccountId>",
  "region": "us-east-1",
  "environment": "prod",
  "enableMcp": true,
  "memberRoleTargets": ["<root-id>"],
  "bedrockModelId": "anthropic.claude-3-haiku-20240307-v1:0",
  "logRetentionDays": 100
}
```

fails with:

```text
Invalid Case Insights configuration (<repo>/config/prod.json):
  - bedrockModelId must be one of: global.anthropic.claude-haiku-4-5-20251001-v1:0, global.anthropic.claude-sonnet-4-5-20250929-v1:0 (got "anthropic.claude-3-haiku-20240307-v1:0")
  - logRetentionDays must be one of 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653
  - alarmEmail is required when environment is "prod"
  - uniqueId must be 3-12 lowercase letters or digits (got "CI-Prod")
  - mcpAllowedPrincipals must list at least one principal when enableMcp is true
```

Other messages you may see:

| Message | Cause |
|---------|-------|
| `config file not found; copy config/example.json to config/<env>.json` | No file for the `-c env=<env>` value |
| `not valid JSON: ...` | Syntax error, such as a trailing comma |
| `unknown field "<name>"` | Misspelt or unsupported field |
| `<field> must be an integer from <min> to <max> (got ...)` | Number out of range or not a whole number |
| `memberRoleTargets must be a list of organization root IDs (r-...) or OU IDs (ou-...)` | Account IDs or OU names used instead of IDs |
| `schedules.crawler must be a cron(...) expression` | Glue crawlers don't accept `rate(...)` expressions |

The configuration is checked by `test/cdk/config.test.ts`, so you can add a test case when you change the rules.

## Changing configuration after deployment

Edit the file, then run `npm run verify && npx cdk diff --all -c env=<env>` and deploy. Keep these effects in mind:

- **`uniqueId`, `managementAccountId` or `region`:** creates a new, separate deployment. The old stacks and their retained data stay until you remove them.
- **`memberRoleName`:** the StackSet replaces the role in every member account, and the pipeline uses the new name.
- **`memberRoleTargets`:** the StackSet adds or removes stack instances. Removing a target deletes the role from those accounts.
- **`bedrockModelId`:** new cases use the new model; existing records keep their `Model_Id`. Reprocess them with `scripts/reprocess-cases.py` if you need consistency (see [prompts.md](prompts.md)).
- **`rawRetentionDays` and `processedIaTransitionDays`:** lifecycle rules change for existing objects too.
- **`enableMcp: false` or `enableAnalytics: false`:** `cdk deploy --all` no longer includes the stack, so it is not deleted automatically. Delete it with `npx cdk destroy CaseInsightsMcpStack-<uniqueId> -c env=<env>` before you turn the flag off, removing the MCP stack before the analytics stack.
