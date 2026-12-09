# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Prompt templates are versioned separately in `src/templates/manifest.json`; that version is stored in every processed record as `Prompt_Version`.

## [Unreleased]

## [1.0.0] - 2026-12-09

Complete rebuild of the solution as an AWS CDK v2 (TypeScript) application. It replaces the previous hand-packaged CloudFormation deployment, so there is no in-place upgrade path; deploy it as a new installation and remove the earlier stacks.

### Added

- CDK app with four stacks: `CaseInsightsCoreStack`, `CaseInsightsAnalyticsStack` (optional), `CaseInsightsMcpStack` (optional, requires analytics) and `CaseInsightsMemberRoleStackSet`, built from the L3 constructs `AccountDiscovery`, `CaseCollection`, `CaseAnalysis`, `Analytics`, `McpServer` and `Observability`.
- Typed configuration in `config/<env>.json`, validated at synth time, with `dev` and `prod` examples. Every resource name includes `uniqueId`, so the solution can be deployed more than once per account.
- Service-managed CloudFormation StackSet with auto-deployment that deploys `Support-Case-Analysis-Role` to the whole Organization or chosen OUs. The role is trusted only by the case retrieval and annotation roles, conditioned on `aws:PrincipalOrgID`, and can only call `support:DescribeCases` and `support:DescribeCommunications`.
- Python 3.12 Lambda functions on ARM64 using Powertools for AWS Lambda for structured logging, EMF metrics, X-Ray tracing, batch item failure reporting and DynamoDB-backed idempotency.
- Standard Step Functions workflow `CaseAnalysis-<uniqueId>` with three Bedrock calls (summary, RCA category, lifecycle category), retries with back-off on Bedrock throttling and service errors, and a failure handler that sends cases to a DLQ for redrive.
- Claude Haiku 4.5 through the global cross-Region inference profile by default, with Claude Sonnet 4.5 as the only alternative. IAM allows Bedrock to subscribe to the approved models only and denies every other model.
- Prompt templates shipped as a Lambda layer from `src/templates/`, with a versioned manifest and a single source of truth for the RCA and lifecycle categories in `src/lambda/common/categories.py`.
- Customer managed KMS key with rotation for S3, SQS, DynamoDB, Step Functions, CloudWatch Logs, SNS, Lambda environment variables and Athena results; private, versioned, SSL-only buckets with server access logging and lifecycle rules.
- Glue database and table over the processed bucket, a daily partition crawler and an Athena workgroup with an enforced results location and bytes-scanned cutoff.
- MCP server on API Gateway (stage `v1`, path `/mcp`) with IAM authorisation, an Organization-scoped resource policy, AWS WAF, stage throttling, a 32 KB body limit, per-tool argument validation, a read-only SQL allowlist and eight tools.
- CloudWatch dashboard, alarms for Lambda errors, Step Functions failures, DLQ depth, cleanup errors, a missing daily-run heartbeat and MCP authentication failures and 5xx responses, delivered to an encrypted SNS topic with an optional email subscription.
- Operator scripts: `scripts/mcp_aws_client.py` (SigV4 stdio bridge for Kiro and Claude Desktop), `scripts/generate_csv_insights.py` (CSV export), `scripts/redrive-dlq.sh` (DLQ redrive) and `scripts/reprocess-cases.py` (opt-in reprocessing for a date range).
- `npm run verify` target covering ESLint, ruff, `tsc`, mypy, pytest (at least 80% coverage), Jest CDK assertion and snapshot tests, synth and cdk-nag; prompt regression tests that call Bedrock only when `RUN_BEDROCK_TESTS=1`.
- Full documentation set in `docs/`, including installation, configuration, permissions, security, monitoring, runbook and cost guides.

### Changed

- The README's revision history moved to this file.

[Unreleased]: https://github.com/bsadkins/factorytestsample2/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/bsadkins/factorytestsample2/releases/tag/v1.0.0
