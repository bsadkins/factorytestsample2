# Permissions

This document lists the IAM permissions needed to deploy and operate Case Insights, every role the solution creates, and the permissions analysts need to use the results. Replace `<placeholders>` before you use any policy.

- [Deploying principal](#deploying-principal)
- [Bootstrapping and one-time setup](#bootstrapping)
- [Roles created by the solution](#roles-created-by-the-solution)
- [Member-account role](#member-account-role)
- [Bedrock access](#bedrock-access)
- [Resource-based policies](#resource-based-policies)
- [Querying with Athena](#querying-with-athena)
- [Running the CSV export](#running-the-csv-export)
- [Calling the MCP server](#calling-the-mcp-server)
- [Running the operator scripts](#running-the-operator-scripts)

## Deploying principal

The CDK deploys through the roles created by `cdk bootstrap` (qualifier `hnb659fds`). The person or pipeline that runs `npx cdk diff` and `npx cdk deploy` only needs to assume those roles; CloudFormation then creates the resources with the bootstrap execution role. Add read-only CloudFormation and Organizations permissions for the validation commands in [installation.md](installation.md#validation).

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AssumeCdkBootstrapRoles",
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": "arn:aws:iam::<managementAccountId>:role/cdk-hnb659fds-*"
    },
    {
      "Sid": "ReadCloudFormation",
      "Effect": "Allow",
      "Action": [
        "cloudformation:DescribeStacks",
        "cloudformation:DescribeStackEvents",
        "cloudformation:DescribeStackResources",
        "cloudformation:GetTemplate",
        "cloudformation:ListStacks",
        "cloudformation:ListStackResources",
        "cloudformation:DescribeStackSet",
        "cloudformation:ListStackInstances",
        "cloudformation:ListStackSetOperations",
        "cloudformation:DescribeStackSetOperation"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ReadOrganization",
      "Effect": "Allow",
      "Action": [
        "organizations:DescribeOrganization",
        "organizations:DescribeOrganizationalUnit",
        "organizations:ListRoots",
        "organizations:ListOrganizationalUnitsForParent",
        "organizations:ListAccounts",
        "organizations:ListAWSServiceAccessForOrganization"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ValidateDeployment",
      "Effect": "Allow",
      "Action": ["lambda:InvokeFunction"],
      "Resource": "arn:aws:lambda:<region>:<managementAccountId>:function:Lambda-AccountLookup-<uniqueId>"
    },
    {
      "Sid": "StartCrawler",
      "Effect": "Allow",
      "Action": ["glue:StartCrawler", "glue:GetCrawler"],
      "Resource": "arn:aws:glue:<region>:<managementAccountId>:crawler/case-insights-partition-crawler-<uniqueId>"
    }
  ]
}
```

| Statement | Why it is needed |
|-----------|------------------|
| `AssumeCdkBootstrapRoles` | `cdk diff` and `cdk deploy` use the `cdk-hnb659fds-deploy-role`, `cdk-hnb659fds-file-publishing-role` and `cdk-hnb659fds-lookup-role` roles to read templates, upload Lambda assets and run CloudFormation change sets. |
| `ReadCloudFormation` | Stack status, outputs, events and StackSet instance checks. CloudFormation read actions don't support resource-level permissions. |
| `ReadOrganization` | Looking up the Organization ID, root and OU IDs for the configuration, and checking StackSets trusted access. Organizations read actions don't support resource-level permissions for these calls. |
| `ValidateDeployment`, `StartCrawler` | Starting a run and the crawler by hand during validation. Optional. |

`cdk destroy` also runs through the deploy role, so no extra permissions are needed to tear the stacks down. Deleting retained resources by hand (see [installation.md](installation.md#deleting-retained-resources-by-hand)) needs `s3:ListBucketVersions`, `s3:DeleteObjectVersion` and `s3:DeleteBucket` on the solution buckets, `dynamodb:UpdateTable` and `dynamodb:DeleteTable` on the idempotency table, and `kms:ScheduleKeyDeletion` on the key.

## Bootstrapping

These are one-time actions with broader permissions. Run them with an administrator of the management account.

| Action | Permissions |
|--------|-------------|
| Turn on StackSets trusted access (`aws organizations enable-aws-service-access ...`) | `organizations:EnableAWSServiceAccess`, `organizations:ListAWSServiceAccessForOrganization`, and `iam:CreateServiceLinkedRole` for the StackSets service-linked roles |
| `npx cdk bootstrap` | Create and update the `CDKToolkit` stack: CloudFormation, IAM roles and policies, an S3 bucket, an ECR repository and an SSM parameter. The AWS managed `AdministratorAccess` policy is the usual choice for this one-off step. |

### CDK execution role

By default, the bootstrap execution role (`cdk-hnb659fds-cfn-exec-role-<managementAccountId>-<region>`) has `AdministratorAccess`. If your organisation requires a narrower role, bootstrap with `--cloudformation-execution-policies <policy-arn>`. That policy must let CloudFormation create every resource type in [resources.md](resources.md): IAM roles and policies, Lambda, SQS, S3, DynamoDB, KMS, Step Functions, EventBridge and EventBridge Scheduler, SNS, CloudWatch and CloudWatch Logs, Glue, Athena, API Gateway and WAF. To manage the service-managed StackSet it also needs `cloudformation:*StackSet*`, `cloudformation:*StackInstances*`, `organizations:DescribeOrganization`, `organizations:ListAccountsForParent`, `organizations:ListDelegatedAdministrators` and `organizations:ListOrganizationalUnitsForParent`.

## Roles created by the solution

Each function has its own role named `CaseInsights-<Name>-<uniqueId>`. Every function role also has these common permissions:

| Common permission | Resource | Justification |
|-------------------|----------|---------------|
| `logs:CreateLogStream`, `logs:PutLogEvents` | The function's own log group `/aws/lambda/Lambda-<Name>-<uniqueId>` | Structured logging. The log group is created by CloudFormation, so `logs:CreateLogGroup` is not granted. |
| `kms:Decrypt` | Solution KMS key | Decrypting the function's environment variables, which are encrypted with the solution key. |
| `xray:PutTraceSegments`, `xray:PutTelemetryRecords` | `*` | Active X-Ray tracing. These actions don't support resource-level permissions. |

Function-specific permissions:

| Role | Permissions (besides the common ones) | Justification |
|------|----------------------------------------|---------------|
| `CaseInsights-AccountLookup-<uniqueId>` | `organizations:ListAccounts` on `*`; `s3:PutObject` on `ci-<uniqueId>-acctlist-.../runs/*`; `kms:Encrypt`, `kms:Decrypt`, `kms:GenerateDataKey` on the solution key | Lists accounts in the Organization (the action has no resource-level permissions) and writes the account list. |
| `CaseInsights-AccountReader-<uniqueId>` | `s3:GetObject` on `ci-<uniqueId>-acctlist-.../runs/*`; `sqs:SendMessage`, `sqs:GetQueueAttributes`, `sqs:GetQueueUrl` on the active-accounts queue; KMS data-key actions on the solution key | Reads the account list and queues one message per account. |
| `CaseInsights-CaseRetrieval-<uniqueId>` | `sts:AssumeRole` on `arn:aws:iam::*:role/<memberRoleName>` with `aws:ResourceOrgID = <orgId>`; `s3:ListBucket` on the raw and processed buckets; `s3:PutObject`, `s3:DeleteObject` on `account_number=*` in the raw bucket; DynamoDB `GetItem`, `PutItem`, `UpdateItem`, `DeleteItem` on the idempotency table; receive and delete on the active-accounts queue; send on the annotation queue; KMS data-key actions | Assumes the member role in accounts discovered at run time (hence the account wildcard, limited to the Organization), skips cases already processed, writes case metadata and records idempotency. |
| `CaseInsights-CaseAnnotation-<uniqueId>` | `sts:AssumeRole` on the member role with `aws:ResourceOrgID`; `s3:PutObject` on `account_number=*` in the raw bucket; DynamoDB item actions on the idempotency table; receive and delete on the annotation queue; send on the summary queue; KMS data-key actions | Reads case communications and stores the conversation. |
| `CaseInsights-CaseCleanup-<uniqueId>` | `s3:ListBucket` on the raw and processed buckets; `s3:DeleteObject` on `account_number=*` in the raw bucket | Finds and deletes stale case folders. Listing and deleting need no KMS permission. |
| `CaseInsights-StartStepFunction-<uniqueId>` | `states:StartExecution` on `CaseAnalysis-<uniqueId>`; receive and delete on the summary queue; DynamoDB item actions on the idempotency table; KMS data-key actions | Starts one execution per case. |
| `CaseInsights-CaseSummary-<uniqueId>` | `s3:GetObject` on `account_number=*` in the raw bucket; `kms:Decrypt`; [Bedrock access](#bedrock-access) | Reads the conversation and calls Bedrock. |
| `CaseInsights-RCAAnalysis-<uniqueId>` | [Bedrock access](#bedrock-access) | Classifies the summary, which is passed in the state input. |
| `CaseInsights-LifecycleAnalysis-<uniqueId>` | [Bedrock access](#bedrock-access) | Classifies the summary. |
| `CaseInsights-UpdateCaseMetadata-<uniqueId>` | `s3:GetObject` on `account_number=*` in the raw bucket; `s3:PutObject` on `account_number=*` in the processed bucket; `kms:Encrypt`, `kms:Decrypt`, `kms:GenerateDataKey` | Merges the raw record with the analysis and writes the processed record. |
| `CaseInsights-HandleFailure-<uniqueId>` | `s3:PutObject` on `account_number=*` in the raw bucket; send on the summary DLQ (failed-cases DLQ); KMS data-key actions | Records `failed.json` and sends the case to the DLQ for redrive. |
| `CaseInsights-McpServer-<uniqueId>` | Athena `StartQueryExecution`, `GetQueryExecution`, `GetQueryResults`, `StopQueryExecution` on workgroup `CaseInsights-<uniqueId>`; Glue read actions on the catalog, `case_insights_<uniqueId>` database and its tables; `s3:ListBucket` and `s3:GetObject` on the processed and Athena results buckets; `s3:PutObject` and multipart actions on the Athena results bucket; KMS data-key actions; [Bedrock access](#bedrock-access) | Runs read-only Athena queries and Bedrock analysis for the MCP tools. It has no write access to case data. |

Other roles:

| Role | Trusted by | Permissions | Justification |
|------|------------|-------------|---------------|
| Account lookup schedule role (generated name) | `scheduler.amazonaws.com`, with `aws:SourceAccount = <managementAccountId>` | `lambda:InvokeFunction` on the Account Lookup function and its versions; `sqs:SendMessage` on `CaseInsights-Invocation-DLQ-<uniqueId>`; `kms:Decrypt` | EventBridge Scheduler invokes the function and sends failed invocations to the DLQ. |
| Cleanup schedule role (generated name) | `scheduler.amazonaws.com`, with `aws:SourceAccount` | The same, for the Case Cleanup function | Same as above. |
| State machine role (generated name) | `states.amazonaws.com`, with `aws:SourceAccount` and `aws:SourceArn` | `lambda:InvokeFunction` on the five analysis functions; `kms:Decrypt` and `kms:GenerateDataKey` with the state machine encryption context; `kms:GenerateDataKey` for log delivery; log delivery and X-Ray actions on `*` | Runs the analysis workflow with encrypted state and logs. Log delivery and X-Ray actions don't support resource-level permissions. |
| `CaseInsights-PartitionCrawler-<uniqueId>` | `glue.amazonaws.com` | Glue partition and table actions on the solution database and table; `s3:ListBucket` and `s3:GetObject` on the processed bucket; KMS on the solution key; writes to its own log group; `glue:GetSecurityConfiguration` on `*` | Adds new partitions. `glue:GetSecurityConfiguration` has no resource-level permissions. |
| API Gateway CloudWatch Logs role (generated name, MCP stack) | `apigateway.amazonaws.com` | AWS managed `AmazonAPIGatewayPushToCloudWatchLogs` | Account-level role API Gateway needs to write execution logs. Retained when the stack is deleted. |
| S3 auto-delete provider role (dev only) | `lambda.amazonaws.com` | AWS managed `AWSLambdaBasicExecutionRole`, plus bucket policies that let it delete objects | Empties dev buckets on `cdk destroy`. Not created in prod. |

The EventBridge rule that triggers the Account Reader uses a Lambda resource-based permission, not a role.

## Member-account role

The StackSet `CaseInsights-MemberRole-<uniqueId>` creates this role in every account in `memberRoleTargets`. Its name comes from `memberRoleName` (default `Support-Case-Analysis-Role`), and its maximum session duration is one hour.

Trust policy:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "TrustCaseInsightsPipeline",
      "Effect": "Allow",
      "Principal": {
        "AWS": [
          "arn:aws:iam::<managementAccountId>:role/CaseInsights-CaseRetrieval-<uniqueId>",
          "arn:aws:iam::<managementAccountId>:role/CaseInsights-CaseAnnotation-<uniqueId>"
        ]
      },
      "Action": "sts:AssumeRole",
      "Condition": { "StringEquals": { "aws:PrincipalOrgID": "<orgId>" } }
    }
  ]
}
```

Permissions policy (`ReadSupportCases`):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadSupportCases",
      "Effect": "Allow",
      "Action": ["support:DescribeCases", "support:DescribeCommunications"],
      "Resource": "*"
    }
  ]
}
```

- Only the two Lambda roles that read cases can assume the role, and only while they belong to your Organization.
- The role can't create, update or resolve cases, and has no access to any other service.
- AWS Support actions don't support resource-level permissions, so `Resource` is `*`.
- On the management-account side, the Lambda roles can only assume a role with this exact name, and only in accounts that belong to your Organization (`aws:ResourceOrgID`).

## Bedrock access

The Case Summary, RCA Analysis, Lifecycle Analysis and MCP Server roles get the same Bedrock statements, built for the configured `bedrockModelId`. For the default model:

| Sid | Effect | Action | Resource and conditions |
|-----|--------|--------|-------------------------|
| `InvokeInferenceProfile` | Allow | `bedrock:InvokeModel` | `arn:aws:bedrock:<region>:<managementAccountId>:inference-profile/global.anthropic.claude-haiku-4-5-20251001-v1:0`, when `aws:RequestedRegion` is the deployment Region |
| `InvokeRegionalFoundationModelViaProfile` | Allow | `bedrock:InvokeModel` | `arn:aws:bedrock:<region>::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0`, only through the inference profile (`bedrock:InferenceProfileArn`) |
| `InvokeGlobalFoundationModelViaProfile` | Allow | `bedrock:InvokeModel` | `arn:aws:bedrock:::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0`, only through the inference profile, with `aws:RequestedRegion = unspecified` (global routing) |
| `SubscribeApprovedModelsOnly` | Allow | `aws-marketplace:Subscribe`, `aws-marketplace:ViewSubscriptions` | `*`, only for product IDs `prod-xdkflymybwmvi` (Claude Haiku 4.5) and `prod-mxcfnwvpd6kb4` (Claude Sonnet 4.5), and only when called by Bedrock (`aws:CalledViaLast = bedrock.amazonaws.com`) |
| `DenyUnapprovedMarketplaceSubscriptions` | Deny | `aws-marketplace:Subscribe` | `*` for any other product ID |
| `DenyUnapprovedModels` | Deny | `bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream`, `bedrock:Converse`, `bedrock:ConverseStream` | Every resource except the approved inference profile and foundation model |

The marketplace statements let Bedrock subscribe to the approved model the first time it is called, so nobody has to enable model access in the console. Marketplace actions don't support resource-level permissions, so the Allow uses `*` with product ID conditions. The explicit denies make sure that a later policy change can't widen access to other models.

## Resource-based policies

| Resource | Policy |
|----------|--------|
| All S3 buckets | Deny any request not made over TLS (`aws:SecureTransport = false`). Object ownership is bucket-owner-enforced, so ACLs are off. |
| Access-logs bucket | Allows `logging.s3.amazonaws.com` to write access logs, only for the deployment account (`aws:SourceAccount`). |
| Dev buckets | Allow the auto-delete provider role to list and delete objects when the stack is deleted. |
| All SQS queues | Deny any request not made over TLS. The invocation DLQ also allows `events.amazonaws.com` to send messages, only from the `CaseInsights-AccountListCreated-<uniqueId>` rule (`aws:SourceArn`). EventBridge Scheduler sends to it through the schedule roles. |
| SNS alarm topic | Denies publishing without TLS. |
| KMS key | The account root has full access, so IAM policies control use of the key. CloudWatch Logs in the deployment Region can use the key only for log groups in the account (`kms:EncryptionContext:aws:logs:arn`). CloudWatch and EventBridge can decrypt and generate data keys only for the deployment account (`aws:SourceAccount`), to deliver alarms and events to encrypted targets. |
| MCP API (`CaseInsights-Mcp-<uniqueId>`) | Allows `execute-api:Invoke` for the principals in `mcpAllowedPrincipals`, explicitly denies every other principal (`aws:PrincipalArn`), and explicitly denies any principal outside the Organization (`aws:PrincipalOrgID`). |

## Querying with Athena

An analyst who queries the data in the Athena console or with the CLI needs this policy. It allows queries in the solution workgroup only, and read-only access to the case table.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "UseCaseInsightsWorkgroup",
      "Effect": "Allow",
      "Action": [
        "athena:GetWorkGroup",
        "athena:StartQueryExecution",
        "athena:StopQueryExecution",
        "athena:GetQueryExecution",
        "athena:GetQueryResults",
        "athena:ListQueryExecutions"
      ],
      "Resource": "arn:aws:athena:<region>:<managementAccountId>:workgroup/CaseInsights-<uniqueId>"
    },
    {
      "Sid": "ListWorkgroupsAndCatalogs",
      "Effect": "Allow",
      "Action": ["athena:ListWorkGroups", "athena:ListDataCatalogs"],
      "Resource": "*"
    },
    {
      "Sid": "ReadCatalog",
      "Effect": "Allow",
      "Action": [
        "glue:GetDatabase",
        "glue:GetDatabases",
        "glue:GetTable",
        "glue:GetTables",
        "glue:GetPartition",
        "glue:GetPartitions",
        "glue:BatchGetPartition"
      ],
      "Resource": [
        "arn:aws:glue:<region>:<managementAccountId>:catalog",
        "arn:aws:glue:<region>:<managementAccountId>:database/case_insights_<uniqueId>",
        "arn:aws:glue:<region>:<managementAccountId>:table/case_insights_<uniqueId>/*"
      ]
    },
    {
      "Sid": "ReadProcessedData",
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:GetObject"],
      "Resource": [
        "arn:aws:s3:::ci-<uniqueId>-processed-<managementAccountId>-<region>",
        "arn:aws:s3:::ci-<uniqueId>-processed-<managementAccountId>-<region>/*"
      ]
    },
    {
      "Sid": "WriteQueryResults",
      "Effect": "Allow",
      "Action": [
        "s3:GetBucketLocation",
        "s3:ListBucket",
        "s3:GetObject",
        "s3:PutObject",
        "s3:AbortMultipartUpload",
        "s3:ListMultipartUploadParts"
      ],
      "Resource": [
        "arn:aws:s3:::ci-<uniqueId>-athena-<managementAccountId>-<region>",
        "arn:aws:s3:::ci-<uniqueId>-athena-<managementAccountId>-<region>/*"
      ]
    },
    {
      "Sid": "UseSolutionKey",
      "Effect": "Allow",
      "Action": ["kms:Decrypt", "kms:GenerateDataKey"],
      "Resource": "<kms-key-arn>"
    },
    {
      "Sid": "StartCrawler",
      "Effect": "Allow",
      "Action": ["glue:StartCrawler", "glue:GetCrawler"],
      "Resource": "arn:aws:glue:<region>:<managementAccountId>:crawler/case-insights-partition-crawler-<uniqueId>"
    }
  ]
}
```

The `StartCrawler` statement is optional; include it if analysts should be able to refresh partitions by hand. The workgroup enforces its results location and encryption, so analysts can't send results elsewhere, and its bytes-scanned cutoff applies to every query.

## Running the CSV export

`scripts/generate_csv_insights.py` reads the processed bucket directly, without Athena.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "FindProcessedBucket",
      "Effect": "Allow",
      "Action": "cloudformation:DescribeStacks",
      "Resource": "arn:aws:cloudformation:<region>:<managementAccountId>:stack/CaseInsightsCoreStack-<uniqueId>/*"
    },
    {
      "Sid": "ReadProcessedData",
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:GetObject"],
      "Resource": [
        "arn:aws:s3:::ci-<uniqueId>-processed-<managementAccountId>-<region>",
        "arn:aws:s3:::ci-<uniqueId>-processed-<managementAccountId>-<region>/*"
      ]
    },
    {
      "Sid": "DecryptProcessedData",
      "Effect": "Allow",
      "Action": "kms:Decrypt",
      "Resource": "<kms-key-arn>"
    }
  ]
}
```

`cloudformation:DescribeStacks` is only needed when you pass `--unique-id` or `--stack-name`; with `--bucket` the script doesn't read the stack. See [csv_export.md](csv_export.md).

## Calling the MCP server

The MCP API uses IAM (SigV4) authorisation. A caller needs both of the following:

1. **To be listed in `mcpAllowedPrincipals`.** The API resource policy denies every other principal, and every principal outside the Organization. Use the role ARN (including any path); for an assumed-role session, the policy compares the role ARN.
2. **An identity-based policy that allows `execute-api:Invoke`.** For principals in the management account, the resource policy's Allow is enough on its own, but granting it explicitly is good practice. For principals in other accounts of the Organization, it is required.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "InvokeCaseInsightsMcp",
      "Effect": "Allow",
      "Action": "execute-api:Invoke",
      "Resource": "arn:aws:execute-api:<region>:<managementAccountId>:<api-id>/v1/POST/mcp"
    }
  ]
}
```

`<api-id>` is the `McpApiId` output of `CaseInsightsMcpStack-<uniqueId>`. The caller needs no Athena, S3, KMS or Bedrock permissions; the MCP Lambda function's role does that work. Callers can therefore only run the eight tools, with read-only SQL, and can't reach the raw bucket.

## Running the operator scripts

| Script | Permissions |
|--------|-------------|
| `scripts/redrive-dlq.sh` | `sqs:GetQueueUrl`, `sqs:GetQueueAttributes`, `sqs:ListMessageMoveTasks`, `sqs:StartMessageMoveTask` and `sqs:CancelMessageMoveTask` on the DLQ; `sqs:SendMessage` on the source queue; `sqs:ReceiveMessage`, `sqs:DeleteMessage` and `sqs:GetQueueAttributes` on the DLQ (used by the move task on your behalf); `kms:Decrypt` and `kms:GenerateDataKey` on the solution key |
| `scripts/reprocess-cases.py` | `cloudformation:DescribeStacks` on the core stack (and `cloudformation:ListStacks` when run without `--unique-id` or `--stack-name`); `s3:ListBucket` and `s3:GetObject` on the processed bucket; `s3:ListBucket` and `s3:GetObject` on the raw bucket (and `s3:PutObject` with `--refetch-missing`); `sqs:SendMessage` on the summary queue (and `sqs:GetQueueUrl` and `sqs:SendMessage` on the annotation queue with `--refetch-missing`); `kms:Decrypt` and `kms:GenerateDataKey` on the solution key |

See [runbook.md](runbook.md) and [prompts.md](prompts.md) for how to use them.
