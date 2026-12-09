# Security

This document summarises the security design of Case Insights: what data it handles, how that data is protected, the threat model, the cdk-nag results and the responsibilities that stay with you. Review it with your security, privacy and legal teams before you deploy to production.

- [Shared responsibility](#shared-responsibility)
- [Data classification](#data-classification)
- [Encryption](#encryption)
- [Identity and cross-account trust](#identity-and-cross-account-trust)
- [Network and API controls](#network-and-api-controls)
- [Generative AI considerations](#generative-ai-considerations)
- [Threat model (STRIDE)](#threat-model-stride)
- [Logging and audit](#logging-and-audit)
- [cdk-nag findings and suppressions](#cdk-nag-findings-and-suppressions)
- [Environment variable inventory](#environment-variable-inventory)
- [Security review checklist](#security-review-checklist)
- [Reporting a security issue](#reporting-a-security-issue)

## Shared responsibility

Security and compliance are a [shared responsibility](https://aws.amazon.com/compliance/shared-responsibility-model/) between AWS and you. This solution configures the AWS services it deploys securely by default, but you remain responsible for:

- deciding whether support case content may be processed by Amazon Bedrock, summarised, and stored for analysis, under your data protection, privacy and contractual obligations;
- choosing retention periods (`rawRetentionDays`, `logRetentionDays`, processed data, which never expires automatically) that meet your data minimisation and retention policies;
- deciding who may query the data, and keeping `mcpAllowedPrincipals`, Athena access and QuickSight sharing to that group;
- what happens to data after it leaves AWS: MCP tool results go to the MCP client (Kiro or Claude Desktop) and, from there, to whatever model that client uses; CSV exports are written to the operator's machine;
- account-level controls outside this solution, such as AWS CloudTrail, AWS Config, Amazon GuardDuty, IAM Identity Center, service control policies and the X-Ray encryption setting;
- reviewing and approving the IAM changes shown by `cdk diff` before each deployment, and keeping dependencies up to date.

## Data classification

AWS Support cases are written by your engineers and AWS Support engineers. They can contain personal data (names, email addresses, phone numbers), resource identifiers, IP addresses, error output, configuration and occasionally credentials pasted by mistake. Treat all case-derived data as **confidential, may contain personal data**.

| Data | Where it is stored | Contents | Classification | Retention |
|------|--------------------|----------|----------------|-----------|
| Account list | `ci-<uniqueId>-acctlist-...` bucket, `runs/<runId>/accounts.json` | Account IDs and names | Internal | 30 days |
| Raw case metadata | Raw bucket, `account_number=<id>/case_number=<displayId>/data.json` | Case subject, service, category, severity, submitter email, creation time | Confidential, personal data | `rawRetentionDays` (default 90) |
| Case conversations (annotations) | Raw bucket, `.../annotation.json` | Full text of every case communication | Confidential, personal data, highest sensitivity | `rawRetentionDays` |
| Failure records | Raw bucket, `.../failed.json` | Error name and trimmed cause | Internal | Until cleanup (`failedRetentionDays`) or `rawRetentionDays` |
| Processed records | Processed bucket, `.../data.json` | Metadata plus a Bedrock summary, categories and reasons | Confidential, may contain personal data | Indefinite (Infrequent Access after `processedIaTransitionDays`) |
| Idempotency records | DynamoDB `CaseInsights-Idempotency-<uniqueId>` | Hash of the message and the function result | Internal | 24 hours (TTL) |
| Queue messages | SQS queues and DLQs | Account IDs and names, case identifiers, run IDs and error details; no conversation text | Internal | 4 days (queues), 14 days (DLQs) |
| Step Functions execution history | `CaseAnalysis-<uniqueId>` | State input and output, including the case summary and reasons | Confidential | 90 days (Step Functions service limit) |
| Athena results | Athena results bucket | Query results, which can include summaries | Confidential | 30 days |
| Logs | CloudWatch Logs | Identifiers, counts, error messages. The state machine logs omit execution data. | Internal | `logRetentionDays` |
| X-Ray traces | AWS X-Ray | Timing, identifiers and error details; function responses are not recorded (see [below](#x-ray-trace-metadata)) | Internal | 30 days (X-Ray service limit) |
| Server access logs | Access-logs bucket | Requests made to the data buckets | Internal | 365 days |

All data stays in the management account, in the deployment Region, except for Bedrock inference (see [Generative AI considerations](#generative-ai-considerations)) and anything a user takes out through the MCP server, Athena or the CSV export.

### X-Ray trace metadata

By default the Powertools tracer records each handler's return value as X-Ray metadata. Those values can include generated summaries and MCP tool results, so every function sets `POWERTOOLS_TRACER_CAPTURE_RESPONSE=false` (in `lib/constructs/python-function.ts`). Traces still record timings, identifiers and exceptions. X-Ray encrypts trace data at rest with an AWS owned key; to use your own key instead, run `aws xray put-encryption-config --type KMS --key-id <kms-key-arn>` (the key policy must allow X-Ray to use it).

## Encryption

### At rest

One customer managed KMS key per deployment (`alias/case-insights-<uniqueId>`) with automatic annual rotation. It is retained in prod, and its deletion waiting period is 30 days in prod and 7 days in dev.

| Resource | Encryption |
|----------|------------|
| Account-list, raw, processed and Athena results buckets | SSE-KMS with the solution key, S3 Bucket Keys on |
| Access-logs bucket | SSE-S3 (S3 server access logging can't deliver to buckets encrypted with SSE-KMS) |
| SQS queues and DLQs | SSE-KMS with the solution key |
| DynamoDB idempotency table | Customer managed key |
| Step Functions state machine (execution data) | Customer managed key |
| CloudWatch log groups (Lambda, Step Functions, API Gateway, Glue crawler) | Solution key |
| SNS alarm topic | Solution key |
| EventBridge Scheduler schedules | Solution key |
| Lambda environment variables | Solution key |
| Athena query results | SSE-KMS with the solution key, enforced by the workgroup |
| Glue crawler (CloudWatch logs, S3 and bookmarks) | Glue security configuration `case-insights-<uniqueId>` with the solution key |
| Glue Data Catalog metadata | Account-level Data Catalog encryption setting (not changed by this solution). The catalog holds the table schema only. |

### In transit

- Every bucket, queue and topic has a policy that denies requests not made over TLS.
- All AWS API calls, including Bedrock, the AWS Support API and cross-account STS calls, use TLS.
- The MCP API is HTTPS-only and every request is signed with SigV4.

## Identity and cross-account trust

- **One role per function.** Each Lambda function has its own role with only the actions it needs, on the resources it uses. [permissions.md](permissions.md) lists every role and statement.
- **Member-account role.** Deployed by a service-managed StackSet to the targeted OUs. It trusts only the Case Retrieval and Case Annotation roles, only when they belong to your Organization (`aws:PrincipalOrgID`), and allows only `support:DescribeCases` and `support:DescribeCommunications`. Sessions last at most one hour.
- **Management-account side.** The two Lambda roles can assume only a role with the configured name, and only in accounts in your Organization (`aws:ResourceOrgID`).
- **Service roles.** EventBridge Scheduler and Step Functions roles are scoped with `aws:SourceAccount` (and `aws:SourceArn` for Step Functions) to prevent confused-deputy use.
- **Bedrock.** Only the approved model can be invoked, only through the global inference profile, and the marketplace subscription permissions are limited to the two approved product IDs and to calls made by Bedrock. Every other model is explicitly denied.
- **No long-term credentials.** The solution creates no IAM users or access keys, and stores no secrets.

## Network and API controls

The pipeline functions are not attached to a VPC; they call AWS service endpoints over TLS and expose no inbound endpoints. The only inbound interface is the optional MCP API.

| Control | Setting |
|---------|---------|
| Authorisation | `AWS_IAM` on `POST /mcp`; unsigned requests get HTTP 403 |
| Resource policy | Allows only `mcpAllowedPrincipals`; explicitly denies any other principal (`aws:PrincipalArn`) and any principal outside the Organization (`aws:PrincipalOrgID`) |
| AWS WAF web ACL `CaseInsights-Mcp-<uniqueId>-waf` | `RateLimitPerIp` blocks an IP address that exceeds `mcpWafRateLimit` requests in 5 minutes; `BodyLargerThan32KB` blocks bodies over 32 KB (and bodies too large for WAF to inspect); `AWSManagedRulesCommonRuleSet`, with its `SizeRestrictions_BODY` rule set to count because the 32 KB rule replaces it |
| Stage throttling | `mcpThrottleRateLimit` requests per second, `mcpThrottleBurstLimit` burst |
| Request validation | API Gateway JSON-RPC request model and body validator; the Lambda function also rejects bodies over 32 KB (HTTP 413) and validates every tool's arguments against its JSON Schema |
| SQL allowlist | `query_athena` accepts one `SELECT`, `SHOW`, `DESCRIBE` or `WITH` statement of up to 10,000 characters. Keywords that change data or metadata (for example `INSERT`, `DELETE`, `CREATE`, `DROP`, `ALTER`, `UNLOAD`, `MSCK`, `GRANT`) are rejected anywhere outside string literals and comments. |
| Athena limits | Queries run only in workgroup `CaseInsights-<uniqueId>`, which enforces its results location, KMS encryption and the `athenaBytesScannedCutoffBytes` limit. The MCP role has read-only access to the case table. |
| Concurrency | The MCP Lambda function has a reserved concurrency of 20 |
| CORS | Off. Browsers can't call the API from other origins. |
| Logging and tracing | Access logs to `/aws/apigateway/CaseInsights-Mcp-<uniqueId>/access`, execution logs at `ERROR` level without request or response data, X-Ray tracing on |
| Monitoring | `McpAuthFailures`, `Mcp5xxErrors` and `McpServerErrors` alarms |

The API has a regional endpoint that is reachable from the internet, protected by the controls above. If you need it to be reachable only from your network, change it to a private endpoint with a VPC endpoint in `lib/constructs/mcp-server.ts`.

## Generative AI considerations

- **Where inference happens.** The solution uses Bedrock **global** cross-Region inference profiles. Bedrock may route each request to any supported commercial AWS Region to serve it. Data at rest stays in your deployment Region, but case text is processed in transit wherever the request is served. Confirm this is acceptable for your data residency requirements.
- **Data use.** Amazon Bedrock doesn't store prompts and completions, and doesn't use them to train models or share them with model providers. See the [Amazon Bedrock data protection documentation](https://docs.aws.amazon.com/bedrock/latest/userguide/data-protection.html).
- **Prompt injection.** Case text is untrusted input to the model. Outputs are never executed: summaries are cleaned and length-checked, and categories are only accepted if they exactly match the allowed lists (otherwise the case is marked `Unclassified`). A manipulated case can at worst skew its own summary and classification.
- **MCP tools.** Tool results are returned to the MCP client and the model behind it. `analyze_with_bedrock` and `analyze_case_summaries` send user-supplied prompts and case summaries to the approved Bedrock model. The MCP role can't modify data, so a malicious prompt can't change records.
- **Accuracy.** Summaries and classifications are generated by a model and can be wrong. Treat them as decision support, not as an authoritative record.

## Threat model (STRIDE)

| Threat | Example | Mitigations | Residual risk |
|--------|---------|-------------|---------------|
| **Spoofing** | A principal outside the Organization calls the MCP API, or assumes the member role | SigV4 authorisation; resource policy limited to listed principals and the Organization; member-role trust limited to two role ARNs with `aws:PrincipalOrgID`; `aws:SourceAccount` on service roles | A listed principal whose credentials are compromised can call the MCP tools until the credentials are revoked |
| **Tampering** | Someone modifies processed records, prompt templates or the member-role template | Least-privilege roles (only Update Case Metadata writes processed records); versioned buckets; templates and the member-role template are deployed from source control through the CDK; read-only SQL allowlist and a read-only MCP role | Administrators of the management account can change anything; protect it with SCPs and change control |
| **Repudiation** | A user denies having queried or exported case data | API Gateway access logs record the caller's ARN; S3 server access logs; Athena query history in the workgroup; CloudTrail (if enabled in the account) | CloudTrail data events for S3 aren't turned on by this solution |
| **Information disclosure** | Case content is exposed through public buckets, logs, traces, MCP results or exports | Block Public Access, TLS-only policies, KMS encryption everywhere; Step Functions logs omit execution data; API execution logs omit request data; restricted MCP principals; WAF | Data returned through MCP, Athena or CSV leaves the solution's controls; X-Ray metadata includes function responses (see [above](#x-ray-trace-metadata)) |
| **Denial of service** | Flooding the MCP API, expensive Athena scans, or a backlog that exhausts Bedrock quotas | WAF rate limit, stage throttling, body size limit, reserved concurrency; Athena bytes-scanned cutoff; `bedrockMaxConcurrency` caps; SQS buffering with DLQs; Step Functions retries with back-off | A listed principal can still use up the stage throttle and delay other MCP users |
| **Elevation of privilege** | Using a pipeline role to reach other member-account resources, or an SQL statement to modify the catalog | Member role allows only two Support read actions; the pipeline can only assume a role with one fixed name in the Organization; SQL allowlist; deny statements for unapproved Bedrock models and marketplace subscriptions | The bootstrap CloudFormation execution role has `AdministratorAccess` unless you narrow it (see [permissions.md](permissions.md#cdk-execution-role)) |

## Logging and audit

| Source | Location | Notes |
|--------|----------|-------|
| Lambda logs (Powertools JSON) | `/aws/lambda/Lambda-<Name>-<uniqueId>` | Identifiers, counts and errors; events are not logged (`log_event=False`) |
| Step Functions | `/aws/vendedlogs/states/CaseAnalysis-<uniqueId>` | Level `ALL`, without execution data |
| API Gateway access logs | `/aws/apigateway/CaseInsights-Mcp-<uniqueId>/access` | Caller identity, source IP, status, error type |
| API Gateway execution logs | `API-Gateway-Execution-Logs_<api-id>/v1` | `ERROR` level, no data trace |
| Glue crawler | `/aws-glue/crawlers-role/CaseInsights-PartitionCrawler-<uniqueId>-case-insights-<uniqueId>` | Crawler runs |
| S3 server access logs | Access-logs bucket, one prefix per bucket | All requests to the data buckets |
| AWS CloudTrail | Your organisation or account trail | Not created by the solution. Records management events such as `AssumeRole`, `StartQueryExecution` and `InvokeModel`. |

See [logging.md](logging.md) for log fields and CloudWatch Logs Insights queries, and [monitoring.md](monitoring.md) for alarms.

## cdk-nag findings and suppressions

`AwsSolutionsChecks` runs on every synth. `npm run synth` fails on any unsuppressed finding, and the reports are written to `cdk.out/<env>/AwsSolutions-*-NagReport.csv`. Every suppression is applied to a specific resource with a written reason, and IAM5 suppressions are limited with `appliesTo` to the specific wildcard.

| Rule | Where | Reason |
|------|-------|--------|
| `AwsSolutions-L1` (latest runtime) | All 12 Lambda functions | Python 3.12 is the runtime required by the solution; it is a supported Lambda runtime. |
| `AwsSolutions-IAM5` (standard wildcards) | Lambda function roles | Wildcards are limited to log streams in the function's own log group, `kms:GenerateDataKey*` and `kms:ReEncrypt*` on the solution key, object keys inside the solution's own buckets, and X-Ray `PutTraceSegments` and `PutTelemetryRecords`, which only accept `Resource: "*"`. |
| `AwsSolutions-IAM5` (member role) | Case Retrieval and Case Annotation roles | Member account IDs are discovered at run time, so the role ARN uses an account wildcard. The role name is fixed and `aws:ResourceOrgID` limits it to the Organization. |
| `AwsSolutions-IAM5` (`organizations:ListAccounts`) | Account Lookup role | The action doesn't support resource-level permissions and requires `Resource: "*"`. |
| `AwsSolutions-IAM5` (schedule roles) | Account lookup and cleanup schedule roles | The scheduler target grants `lambda:InvokeFunction` on the target function and its versions (`<arn>:*`). |
| `AwsSolutions-IAM5` (state machine) | State machine role | Step Functions log delivery and X-Ray require `Resource: "*"`; Lambda invoke permissions use the `:*` version suffix the CDK generates; KMS data-key actions are limited to the solution key. |
| `AwsSolutions-IAM5` (Bedrock marketplace) | Bedrock-calling roles | `aws-marketplace:Subscribe` and `ViewSubscriptions` don't support resource-level permissions; the Allow is limited to the approved product IDs and to calls made by Bedrock. |
| `AwsSolutions-IAM5` (crawler) | Partition crawler role | The crawler reads every object in the processed bucket and writes to its own log group, and `glue:GetSecurityConfiguration` doesn't support resource-level permissions. |
| `AwsSolutions-IAM5` (Glue table partitions) | MCP server role | Athena reads every partition of the `case_summary` table in the solution database only. |
| `AwsSolutions-COG4` (Cognito authoriser) | MCP API method | The API uses IAM (SigV4) authorisation, limited to the Organization by the resource policy, instead of Cognito. |
| `AwsSolutions-IAM4` (AWS managed policy) | API Gateway CloudWatch Logs role | The account-level role uses the AWS managed `AmazonAPIGatewayPushToCloudWatchLogs` policy, as API Gateway requires. |
| `AwsSolutions-S1` (server access logs) | Access-logs bucket | It is the access log destination; logging it to itself would loop. |
| `AwsSolutions-SQS3` (DLQ) | `CaseInsights-Invocation-DLQ-<uniqueId>` | This queue is itself the dead-letter queue for EventBridge Scheduler and EventBridge rule targets. |

To review the current results, run `npm run synth` and open the CSV reports; the `Compliance` column shows `Compliant`, `Non-Compliant` or `Suppressed`, with the reason. [development.md](development.md) explains how to handle a new finding.

## Environment variable inventory

No environment variable contains a secret, credential or case content. All Lambda environment variables are encrypted at rest with the solution key. Every function also gets `POWERTOOLS_SERVICE_NAME`, `POWERTOOLS_METRICS_NAMESPACE` (`CaseInsights/<uniqueId>`), `POWERTOOLS_LOG_LEVEL` (`INFO`), `POWERTOOLS_TRACER_CAPTURE_RESPONSE` (`false`) and `TEMPLATES_DIR` (`/opt/templates`).

| Function | Variables | Values |
|----------|-----------|--------|
| `Lambda-AccountLookup-<uniqueId>` | `ACCOUNT_LIST_BUCKET`, `MANAGEMENT_ACCOUNT_ID` | Bucket name; account ID to exclude |
| `Lambda-AccountReader-<uniqueId>` | `ACTIVE_ACCOUNTS_QUEUE_URL` | Queue URL |
| `Lambda-CaseRetrieval-<uniqueId>` | `RAW_BUCKET`, `PROCESSED_BUCKET`, `ANNOTATION_QUEUE_URL`, `LOOKBACK_MONTHS`, `MEMBER_ROLE_NAME`, `SUPPORT_API_REGION`, `IDEMPOTENCY_TABLE` | Bucket names, queue URL, `lookbackMonths`, `memberRoleName`, `supportApiRegion`, table name |
| `Lambda-CaseAnnotation-<uniqueId>` | `RAW_BUCKET`, `SUMMARY_QUEUE_URL`, `MEMBER_ROLE_NAME`, `SUPPORT_API_REGION`, `IDEMPOTENCY_TABLE` | As above |
| `Lambda-CaseCleanup-<uniqueId>` | `RAW_BUCKET`, `PROCESSED_BUCKET`, `STALE_AFTER_HOURS`, `FAILED_RETENTION_DAYS` | Bucket names, `cleanupStaleAfterHours`, `failedRetentionDays` |
| `Lambda-StartStepFunction-<uniqueId>` | `STATE_MACHINE_ARN`, `IDEMPOTENCY_TABLE` | State machine ARN, table name |
| `Lambda-CaseSummary-<uniqueId>` | `BEDROCK_MODEL_ID`, `BEDROCK_MAX_TOKENS`, `RAW_BUCKET` | `bedrockModelId`, `bedrockMaxTokens`, bucket name |
| `Lambda-RCAAnalysis-<uniqueId>`, `Lambda-LifecycleAnalysis-<uniqueId>` | `BEDROCK_MODEL_ID`, `BEDROCK_MAX_TOKENS` | `bedrockModelId`, `bedrockMaxTokens` |
| `Lambda-UpdateCaseMetadata-<uniqueId>` | `RAW_BUCKET`, `PROCESSED_BUCKET` | Bucket names |
| `Lambda-HandleFailure-<uniqueId>` | `RAW_BUCKET`, `FAILED_CASES_QUEUE_URL` | Bucket name, summary DLQ URL |
| `Lambda-McpServer-<uniqueId>` | `ATHENA_WORKGROUP`, `GLUE_DATABASE`, `GLUE_TABLE`, `BEDROCK_MODEL_ID`, `BEDROCK_MAX_TOKENS` | Workgroup, database and table names, model settings |

The Lambda runtime also sets `AWS_REGION` and the temporary credentials of the function's role; the code doesn't read any other credentials.

## Security review checklist

Before deploying to production, confirm that:

- [ ] Your security, privacy and legal teams accept processing support case content with Amazon Bedrock, including global cross-Region inference.
- [ ] `rawRetentionDays`, `logRetentionDays` and the handling of processed records (which never expire) match your retention policy.
- [ ] `mcpAllowedPrincipals` lists only roles whose users may see case content, and those users understand that MCP results go to their MCP client's model.
- [ ] `alarmEmail` goes to a monitored mailbox, and someone owns the [runbook](runbook.md).
- [ ] CloudTrail is enabled for the management account, ideally as an organisation trail.
- [ ] You have decided whether to narrow the CDK bootstrap execution role.
- [ ] You have reviewed the X-Ray trace metadata and encryption settings.
- [ ] `npm run verify` passes, and you have reviewed the cdk-nag reports and the `cdk diff` IAM changes.

## Reporting a security issue

If you discover a potential security issue in this project, notify AWS Security through the [vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/). Do not create a public GitHub issue.
