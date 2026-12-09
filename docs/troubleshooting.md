# Troubleshooting

Each section lists a symptom, its likely cause and the fix. For alarm-driven procedures, see [runbook.md](runbook.md). For log queries that help you confirm a cause, see [logging.md](logging.md#cloudwatch-logs-insights-queries).

## Contents

- [Installation](#installation)
- [StackSet](#stackset)
- [Permissions](#permissions)
- [Data](#data)
- [Bedrock](#bedrock)
- [MCP](#mcp)
- [Performance](#performance)
- [Getting more help](#getting-more-help)

## Installation

| Symptom | Cause | Fix |
|---------|-------|-----|
| `Invalid Case Insights configuration (config/<env>.json): config file not found; copy config/example.json to config/<env>.json` | No config file for the `-c env=<env>` you passed (the default is `dev`). | `cp config/example.json config/<env>.json` and edit it. See [configuration.md](configuration.md). |
| `Invalid Case Insights configuration (...)` followed by a list of problems | Synth-time validation in `lib/config.ts` failed. Every problem is listed, for example `orgId must be an Organization ID such as o-abc123def4`, `alarmEmail is required when environment is "prod"`, `enableMcp requires enableAnalytics to be true`, `unknown field "..."`. | Fix each listed field. [configuration.md](configuration.md) gives the type and allowed values of every field. |
| `bedrockModelId must be one of: ...` | A model other than the two approved IDs. | Use `global.anthropic.claude-haiku-4-5-20251001-v1:0` or `global.anthropic.claude-sonnet-4-5-20250929-v1:0`. |
| `npm run synth` fails with `[Error at /CaseInsights...] AwsSolutions-...` | A change introduced an unsuppressed cdk-nag finding. | Fix the finding, or add a justified suppression. See [development.md](development.md#cdk-nag). |
| `This stack uses assets, so the toolkit stack must be deployed to the environment` | The account and Region are not bootstrapped. | `npx cdk bootstrap aws://<managementAccountId>/<region>` |
| Synth or deploy hangs or fails while building the `Dependencies` layer, with a `docker` error | Local bundling runs `python3 -m pip install --platform manylinux2014_aarch64 ...`. If that fails (no Python 3 with pip on the `PATH`, or no access to PyPI), CDK falls back to Docker, which is not running. | Make sure `python3 -m pip --version` works, or point CDK at a specific interpreter with `export CASE_INSIGHTS_PYTHON=/path/to/python3`. Otherwise start Docker or Finch. Behind a proxy, set `HTTPS_PROXY` or `PIP_INDEX_URL`. |
| `pip` reports `THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE` | A requirements file was edited by hand. | Regenerate it with `pip-compile` (see [development.md](development.md#updating-python-dependencies)). |
| `Specified ReservedConcurrentExecutions for function decreases account's UnreservedConcurrentExecution below its minimum value of [100]` | The account's Lambda concurrency quota is too low for the reserved concurrency (`3 x bedrockMaxConcurrency`, plus 20 for the MCP server). New accounts can start with a quota of 10. | Request a Lambda concurrent executions increase in Service Quotas (1,000 is the usual default), or lower `bedrockMaxConcurrency`. |
| `<bucket name> already exists` or `Table already exists: CaseInsights-Idempotency-<uniqueId>` | A previous `prod` deployment with the same `uniqueId` retained its buckets and table. Bucket names are also global, so another account may own the name. | Use a new `uniqueId`, or delete the retained resources. See [runbook.md](runbook.md#name-conflicts-with-retained-resources). |
| `cdk destroy` fails with `Stack [CaseInsightsCoreStack-<uniqueId>] cannot be deleted while TerminationProtection is enabled` | Termination protection was turned on for the stack outside the CDK app. The solution does not enable it, so that `cdk destroy --all` works; production data survives teardown because the buckets, the KMS key and the idempotency table are retained. | `aws cloudformation update-termination-protection --no-enable-termination-protection --stack-name CaseInsightsCoreStack-<uniqueId>`, then destroy again. |
| A stack is in `UPDATE_ROLLBACK_FAILED` or `ROLLBACK_COMPLETE` | A previous deployment failed. | See [runbook.md](runbook.md#recovering-from-a-failed-deployment). |
| After deployment, API Gateway logging for other APIs in the account stops working or uses a different role | The MCP stack sets the account-level API Gateway CloudWatch Logs role (`cloudWatchRole: true`), replacing any role set before. | Check `aws apigateway get-account`. If another team relies on a specific role, agree on one shared role for the account. |
| A second `cdk deploy` with no changes still shows differences | Usually local changes to `src/` or `config/`, or a different Python dependency build. | Run `npx cdk diff --all -c env=<env>` and read which resources change; asset hash changes point to source changes. |

## StackSet

| Symptom | Cause | Fix |
|---------|-------|-----|
| Deployment of `CaseInsightsMemberRoleStackSet-<uniqueId>` fails with a message about trusted access, or `ValidationError: You must enable organizations access to operate a service managed stack set` | Trusted access for CloudFormation StackSets is not turned on in AWS Organizations. | `aws cloudformation activate-organizations-access`, or `aws organizations enable-aws-service-access --service-principal member.org.stacksets.cloudformation.amazonaws.com`, or use **Activate trusted access** in the StackSets console. Then deploy again. |
| Deployment fails with an error about the caller not being the management account | The StackSet uses `callAs: SELF`, which only works from the management account. Delegated administrator accounts are not supported. | Deploy from the management account. |
| `list-stack-instances` shows `OUTDATED` with `DetailedStatus` `FAILED` for some accounts | Stack creation failed in those accounts. | Find the reason with `list-stack-set-operation-results` (see [runbook.md](runbook.md#stackset-operation-failures)). |
| Failure reason: `Support-Case-Analysis-Role already exists` | The role name is taken in that account, for example by an older manual installation or a second deployment (such as dev and prod) targeting the same accounts. | Delete the old role, or set a different `memberRoleName` for one of the deployments, then retry the instances. |
| Failure reason mentions `AccessDenied` for `iam:CreateRole` | An SCP blocks IAM changes by the StackSets execution role. | Exempt the `stacksets-exec-*` role from the SCP for this role, or apply the SCP to a different OU. |
| A newly created account does not have the role | It is not in a targeted OU, or auto-deployment is still running. | Check `aws organizations list-parents --child-id <accountId>`. Add the OU to `memberRoleTargets` if needed (see [runbook.md](runbook.md#adding-ous-or-accounts)). |
| The management account has no role | By design: service-managed StackSets never deploy to the management account, and the pipeline excludes it. | None. |

## Permissions

| Symptom | Cause | Fix |
|---------|-------|-----|
| `AccountsSkippedNoRole` above zero; log shows `Account skipped` with `reason: no-role` and `Cannot assume arn:aws:iam::<accountId>:role/<memberRoleName>` | The role is missing in that account (account outside the targeted OUs, or failed stack instance), or the trust policy does not trust the caller. The role trusts only `CaseInsights-CaseRetrieval-<uniqueId>` and `CaseInsights-CaseAnnotation-<uniqueId>`, and only with `aws:PrincipalOrgID` equal to your `orgId`. | Check the stack instance for the account. If `orgId` in config is wrong, fix it and deploy. If the Lambda roles were recreated, update the StackSet so the trust policy refers to the new roles. |
| `Account skipped` with `reason: no-role` and an `AccessDeniedException` from `DescribeCases` | The role exists but an SCP or permissions boundary denies `support:DescribeCases` or `support:DescribeCommunications`. | Allow both actions for the member role in your SCPs. |
| `AccountsSkippedNoSupportPlan` above zero; log shows `Account skipped` with `reason: no-support-plan` | The Support API returned `SubscriptionRequiredException`: the account has Basic or Developer Support. The API is only available with Business, Enterprise On-Ramp or Enterprise Support. | Expected for those accounts. Upgrade the support plan if you want their cases analysed. |
| Account Lookup fails with `AccessDeniedException` from `ListAccounts` | The solution is deployed in an account that is not the Organization's management account, or an SCP blocks `organizations:ListAccounts`. | Deploy in the management account. |
| Case Retrieval or Annotation fails with errors calling `support` in an unexpected Region | `supportApiRegion` does not match your partition's Support API endpoint. | Use `us-east-1` for the commercial partition (the default). |
| `AccessDenied` or `KMS.AccessDeniedException` when you read objects, messages or logs by hand | Everything is encrypted with the solution's KMS key, and your principal is not allowed to use it. | Grant `kms:Decrypt` on the key (output `KmsKeyArn`) to your operator role, as described in [permissions.md](permissions.md). |
| `scripts/generate_csv_insights.py` or `scripts/reprocess-cases.py` fails with `AccessDenied` | Missing script permissions. | See the permission lists in [csv_export.md](csv_export.md#required-permissions) and [prompts.md](prompts.md#reprocessing-historical-cases). |

## Data

| Symptom | Cause | Fix |
|---------|-------|-----|
| No cases at all after the first run | Every account was skipped (check the dashboard), there are no resolved cases in the last `lookbackMonths`, or the run has not finished. | Check `AccountsSkipped*`, `CasesRetrieved` and `ExecutionsStarted`. Only cases with status `resolved` are collected; open and pending cases are out of scope. |
| A specific resolved case is missing | It was created before the lookback window, it was in an account that was skipped, it is still in flight, or it failed. | Search the raw bucket: `aws s3 ls s3://ci-<uniqueId>-raw-<managementAccountId>-<region>/account_number=<accountId>/case_number=<displayId>/`. A `failed.json` means it is waiting in the failed-cases DLQ (see [runbook.md](runbook.md#dlq-messages)). A folder with only `data.json` means annotation has not finished. No folder means it was never retrieved. |
| A case appears in the raw bucket but never in the processed bucket | The case failed or is stuck. Case Retrieval treats a raw folder without a processed record as in flight and will not queue it again until Case Cleanup removes it (after `cleanupStaleAfterHours`, or `failedRetentionDays` if it failed). | Redrive the DLQ, or wait for cleanup and the next run. |
| Athena returns no rows, or fewer rows than the processed bucket holds | The partition crawler has not added the new `account_number`/`case_number` partitions yet. It runs at 09:00 UTC by default. | `aws glue start-crawler --name case-insights-partition-crawler-<uniqueId>`, wait for it to finish, then query again. See [athena.md](athena.md#partitions-and-the-crawler). |
| Athena: `Table case_summary does not exist` or `Schema case_insights_<uniqueId> does not exist` | Wrong database or workgroup selected, or analytics is not enabled. | Select workgroup `CaseInsights-<uniqueId>` and database `case_insights_<uniqueId>`. Check `enableAnalytics` is true. |
| Athena: `Access Denied (Service: Amazon S3 ...)` or `KMS ... AccessDenied` | Your principal cannot read the processed bucket, decrypt with the solution key, or write encrypted results. | Grant the Athena query permissions in [permissions.md](permissions.md). |
| Athena: `Query exhausted resources` or `Bytes scanned limit was exceeded` | The workgroup's per-query cutoff (`athenaBytesScannedCutoffBytes`, default 1 GiB) was reached. | Filter on the partition column `account_number`, select fewer columns, or raise the cutoff in config. |
| Athena: `INVALID_FUNCTION_ARGUMENT: Invalid format` from `from_iso8601_timestamp` | A record has an empty or non-ISO `timecreated`. | Wrap the call in `try(...)` as the examples in [athena.md](athena.md) do. |
| Some columns are empty in Athena | The table uses the OpenX JSON SerDe with `ignore.malformed.json`, so unreadable records appear as rows of nulls. | Check the object in S3. Records written by the pipeline are single-line JSON. |
| `RCA_Category` or `Lifecycle_Category` is `Unclassified` | The model returned an invalid category twice. The reason explains why. | Occasional cases are expected. Many suggest a template or model problem; see [prompts.md](prompts.md). |
| A summary is shorter than 600 or longer than 650 characters | The model missed the length after three attempts; the closest attempt is kept and `SummaryLengthOutOfRange` is recorded. | Occasional cases are expected. |
| Cases analysed with an old prompt after a template change | Existing cases are never reprocessed automatically. | Use `scripts/reprocess-cases.py` (see [prompts.md](prompts.md#reprocessing-historical-cases)). |

## Bedrock

| Symptom | Cause | Fix |
|---------|-------|-----|
| `AccessDeniedException ... not authorized to perform the required AWS Marketplace actions (aws-marketplace:ViewSubscriptions, aws-marketplace:Subscribe)` | The first call to a model subscribes the account through Marketplace. An SCP denies those actions, or the subscription is still being set up. | Allow `aws-marketplace:Subscribe` and `aws-marketplace:ViewSubscriptions` in your SCPs for calls made through Bedrock (the roles already limit them to the two approved product IDs). If the error stops after a few minutes, the subscription has completed; redrive the failed cases. |
| `AccessDeniedException: You don't have access to the model with the specified model ID` | Model access is blocked for the account, for example by an organisation-level Bedrock policy, or the Anthropic use-case form has not been submitted for the account. | In the Bedrock console, open the model catalogue, select the model and complete any access request. Then redrive. |
| `AccessDeniedException` mentioning `aws:RequestedRegion` or an explicit deny from an SCP | Global cross-Region inference sends requests to any commercial Region, and for the global foundation-model resource `aws:RequestedRegion` is `unspecified`. A Region-restriction SCP blocks this. | Exempt `bedrock:InvokeModel` on the global inference profile and `arn:aws:bedrock:::foundation-model/*` from the Region restriction, as AWS documents for global cross-Region inference. |
| `ValidationException: The provided model identifier is invalid` or `Invocation of model ID ... with on-demand throughput isn't supported` | The global inference profile is not available in your deployment Region. | Deploy in a Region that supports global cross-Region inference for the model (for example `us-east-1`). Check with `aws bedrock list-inference-profiles`. |
| `ThrottlingException` in task failures, `BedrockThrottles` above zero | Bedrock quota reached. | See [runbook.md](runbook.md#bedrock-throttling-and-quota-increases). |
| `ServiceUnavailableException` or `ModelNotReadyException` | Temporary Bedrock unavailability. | Step Functions retries automatically. Redrive any cases that still failed. |
| `ConfigurationError: Model ... is not an approved model` | The function's `BEDROCK_MODEL_ID` was changed by hand to an unapproved value. | Redeploy to restore the configured model. |

## MCP

| Symptom | Cause | Fix |
|---------|-------|-----|
| HTTP 403 `{"message":"Missing Authentication Token"}` | The request is not SigV4-signed, or the path is wrong. API Gateway returns this for any unknown path too. | Call `POST <McpServerUrl>` (ending in `/v1/mcp`) through `scripts/mcp_aws_client.py` or `awscurl --service execute-api`. See [mcp-server-deployment.md](mcp-server-deployment.md). |
| HTTP 403 `User: arn:aws:sts::<account>:assumed-role/<role>/<session> is not authorized to perform: execute-api:Invoke ... with an explicit deny` | The resource policy denied the caller: its role is not in `mcpAllowedPrincipals`, or the caller is outside the Organization. | Add the role ARN (`arn:aws:iam::<account>:role/<role>`, including any path such as `aws-reserved/sso.amazonaws.com/`) to `mcpAllowedPrincipals` and deploy. Use role ARNs, not `assumed-role` session ARNs: the deny condition compares against `aws:PrincipalArn`, which is the role ARN. |
| HTTP 403 `The security token included in the request is expired` | Temporary credentials expired. | Refresh them (for example `aws sso login --profile <profile>`) and restart the MCP client. |
| HTTP 403 `The request signature we calculated does not match the signature you provided` | Wrong signing Region or service, clock skew, or a proxy modified the request. | Set `AWS_REGION` to the API's Region; sign for service `execute-api`; check the system clock. |
| HTTP 403 `{"message":"Forbidden"}` with `wafStatus` and `errorType: WAF_FILTERED` in the access log | AWS WAF blocked the request: more than `mcpWafRateLimit` requests in 5 minutes from one IP, a body over 32 KB, or a match in the AWS managed common rule set (for example a URL or path in a prompt). | Check **Sampled requests** for web ACL `CaseInsights-Mcp-<uniqueId>-waf` to see which rule matched. Slow the client down, shorten the request, or rephrase the content. |
| HTTP 413, or the client error `Request body ... the MCP server accepts at most 32768 bytes (32 KB)` | The JSON-RPC message is over 32 KB. | Send less data, for example a shorter `context` for `analyze_with_bedrock`. |
| HTTP 429 `Too Many Requests` | Stage throttling (`mcpThrottleRateLimit` requests per second, burst `mcpThrottleBurstLimit`). | Slow the client down, or raise the limits in config. |
| HTTP 400 `Invalid request body` | API Gateway's JSON-RPC model rejected the body: `jsonrpc` must be `"2.0"`, `method` a string of at most 128 characters, `params` an object. | Fix the request. |
| JSON-RPC error `-32602` `Invalid arguments for <tool>: ...` | The tool arguments failed validation, for example `start_date has an invalid format` or `Unknown argument(s): ...`. | Use the argument names and formats in [mcp-server-deployment.md](mcp-server-deployment.md#tool-reference). Dates are `YYYY-MM-DD`. |
| Tool result `{"error": "SQL rejected: Only SELECT, SHOW, DESCRIBE and WITH statements are allowed"}` (also `Only a single statement is allowed`, `Statement contains forbidden keyword(s): ...`) | `query_athena` only runs one read-only statement. | Rewrite as a single `SELECT` or `WITH` query. Keywords such as `DELETE` inside string literals are allowed. |
| Tool result `{"error": "Query failed: ... Bytes scanned limit was exceeded"}` | The query scanned more than `athenaBytesScannedCutoffBytes`. | Filter on `account_number`, select fewer columns, or raise the cutoff. |
| Tool result `{"error": "Query did not finish within N seconds and was stopped"}` | Athena could not finish inside the API Gateway 29-second limit. | Narrow the query with filters. |
| HTTP 504 | `analyze_case_summaries` or `analyze_with_bedrock` took longer than 29 seconds. | Lower `max_cases` or narrow the date range. |
| Tool results are empty | Partitions not yet added, or filters exclude everything. | Start the crawler (see [Data](#data)). |
| Kiro or Claude Desktop shows the server as failed, or lists no tools | The bridge could not start: `MCP_SERVER_URL` or `AWS_REGION` not set, Python without `boto3`, or no credentials. | Run the bridge by hand to see its error: `MCP_SERVER_URL=<url> AWS_REGION=<region> python3 scripts/mcp_aws_client.py --log-level DEBUG`, then type a request (see [mcp-server-deployment.md](mcp-server-deployment.md#testing-the-bridge-locally)). |
| The client reports `Not authorised (HTTP 403): check the AWS credentials, Region and that your principal is listed in mcpAllowedPrincipals` | The bridge received a 401 or 403; `data.detail` in the error carries API Gateway's message. | Use the 403 rows above. |

## Performance

| Symptom | Cause | Fix |
|---------|-------|-----|
| The first run takes hours | It processes the full `lookbackMonths` of history. Bedrock calls run at most `bedrockMaxConcurrency` at a time per stage. | Expected. Later runs only process new cases. Raise `bedrockMaxConcurrency` (after checking Bedrock quotas) to go faster. |
| Many cases fail with `Lambda.TooManyRequestsException` during a large backlog | Executions start faster than the Bedrock functions can serve them, and some wait longer than the retry window. | Redrive in rounds; see [runbook.md](runbook.md#step-functions-failures). |
| Case Retrieval times out for one account | An account with thousands of resolved cases in the lookback window exceeds the 5-minute timeout. | Lower `lookbackMonths` for the first run, then raise it again, or increase the function timeout in `lib/constructs/account-discovery.ts` (`RETRIEVAL_TIMEOUT`); the queue's visibility timeout follows it. |
| Case Annotation times out | Very long case conversations, or slow Support API responses. | Redrive the annotation DLQ; increase `ANNOTATION_TIMEOUT` in `lib/constructs/case-collection.ts` if it recurs. |
| Athena queries are slow | The table has one partition per case, so queries over the whole table read many small objects. | Filter on `account_number` where you can, and select only the columns you need. |
| MCP tools are slow or time out | Same as above, plus the 29-second API limit. | Pass `start_date`, `end_date` or `account_id` filters. |
| `scripts/generate_csv_insights.py` is slow | It reads every processed object. | Use `--account`, or raise `--workers`. |

## Getting more help

When asking for help, include the `uniqueId`, the Region, the alarm or error message, the time of the failure in UTC, and the `xray_trace_id` or execution name from the logs. Do not paste case content or summaries into tickets or chat.
