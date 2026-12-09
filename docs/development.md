# Development guide

This guide is for people changing the solution: setting up a workstation, finding your way around the repository, running the tests and checks, working with cdk-nag, adding a Lambda function or an MCP tool, updating dependencies, and understanding the CI pipeline. How to raise issues and pull requests is in [CONTRIBUTING.md](../CONTRIBUTING.md).

## Contents

- [Prerequisites](#prerequisites)
- [Setting up](#setting-up)
- [Repository layout](#repository-layout)
- [Everyday commands](#everyday-commands)
- [Running tests](#running-tests)
- [Linting and type checks](#linting-and-type-checks)
- [Synthesising](#synthesising)
- [cdk-nag](#cdk-nag)
- [Adding a Lambda function](#adding-a-lambda-function)
- [Adding an MCP tool](#adding-an-mcp-tool)
- [Updating Python dependencies](#updating-python-dependencies)
- [Updating Node.js dependencies](#updating-nodejs-dependencies)
- [CI pipeline](#ci-pipeline)

## Prerequisites

| Tool | Version | Notes |
|------|---------|-------|
| Node.js | 20 or later (CI uses 22) | |
| Python | 3.12 | The Lambda runtime. Tests, linting and bundling all use it. |
| Git | Any recent version | |
| Docker or Finch | Optional for development | Lambda code and layers are bundled locally without containers. The CDK falls back to the SAM build image only if local bundling fails, for example when `pip` cannot download the Linux arm64 wheels. |
| AWS CLI v2 | Only for deploying | See [installation.md](installation.md). |

The AWS CDK CLI is a pinned development dependency; always run it as `npx cdk` so the repository's version is used.

## Setting up

```bash
git clone https://github.com/bsadkins/factorytestsample2.git && cd factorytestsample2
npm ci
python3 -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r requirements-dev.txt
npm run verify
```

`requirements-dev.txt` contains everything the Lambda functions, the operator scripts and the tests need, pinned with hashes. If your `python3` is not 3.12, create the virtual environment with `python3.12 -m venv .venv`.

Lambda layer bundling runs `python3 -m pip install --platform manylinux2014_aarch64 ...` to fetch Linux arm64 wheels. To use a different interpreter for this, set `CASE_INSIGHTS_PYTHON`, for example `export CASE_INSIGHTS_PYTHON=$(pwd)/.venv/bin/python`.

No AWS credentials are needed for any of the checks: the tests mock AWS with `moto` and stubs, and synth uses the committed configs in `config/`.

## Repository layout

```text
bin/case-insights.ts            CDK app entry point; reads -c env=<env> (default dev)
lib/
  app.ts                        Adds every stack and applies cdk-nag
  config.ts                     Config loading, defaults and validation
  naming.ts                     Every resource name, in one place
  nag.ts                        Shared cdk-nag suppressions and the suppress() helper
  bundling.ts                   Local (no Docker) bundling of Lambda code and layers
  stacks/                       Core, member-role StackSet, analytics and MCP stacks
  constructs/                   One construct per part of the pipeline
    python-function.ts          CaseInsightsFunction and the three shared layers
    account-discovery.ts        Account Lookup, Account Reader, schedule and trigger
    case-collection.ts          Case Retrieval, Case Annotation and Case Cleanup
    case-analysis.ts            Start Step Function, the state machine and its tasks
    data-stores.ts              KMS key, buckets and the idempotency table
    queue-with-dlq.ts           Queue plus DLQ pairs
    observability.ts            Alarms, SNS topic and dashboard
    analytics.ts                Glue database, table, crawler and Athena workgroup
    mcp-server.ts               MCP API, WAF and function
    member-role-template.ts     The member-account role deployed by the StackSet
    bedrock-access.ts           Bedrock and Marketplace permissions
    lambda-schedule.ts          EventBridge Scheduler helper
config/
  schema.json                   JSON schema for config files (editor completion)
  example.json                  Starting point for your own config
  dev.json, prod.json           Committed configs, synthesised by npm run synth
src/
  lambda/<function>/app.py      One directory per function; handler is <function>.app.handler
  lambda/common/                Shared helpers, shipped as the common layer
  lambda/mcp_server/            MCP server: JSON-RPC handling, tools, SQL guard, validation
  layers/dependencies/          Pinned runtime dependencies for the dependencies layer
  templates/                    Prompt templates and their manifest (templates layer)
scripts/
  synth-all.mjs                 Synthesises every config and fails on cdk-nag errors
  generate_csv_insights.py      CSV export
  reprocess-cases.py            Reprocess historical cases
  redrive-dlq.sh                DLQ redrive
  mcp_aws_client.py             SigV4 stdio bridge for MCP clients
  generate_taxonomy_docs.py     Regenerates the taxonomy tables in docs/prompts.md
test/
  cdk/                          Jest tests: assertions, snapshots, cdk-nag, config validation
  lambda/                       pytest unit tests for every function and common module
  prompts/                      Template checks, offline prompt regression and live Bedrock tests
  scripts/                      pytest tests for the operator scripts
docs/                           This documentation
.github/workflows/ci.yml        CI pipeline
.kiro/settings/mcp.json.example Example Kiro MCP configuration
```

## Everyday commands

| Command | What it does |
|---------|--------------|
| `npm run verify` | Everything CI runs: lint, type checks, Python tests, CDK tests and synth with cdk-nag. Must pass before review. |
| `npm run lint` | `eslint` for TypeScript, `ruff check` and `ruff format --check` for Python. |
| `npm run typecheck` | `tsc --noEmit` and `mypy`. |
| `npm run test:py` | pytest over `test/lambda`, `test/prompts` and `test/scripts`, with coverage. |
| `npm run test:cdk` | Jest over `test/cdk`. |
| `npm test` | `test:py` then `test:cdk`. |
| `npm run test:prompts:live` | Prompt tests against the real Bedrock model. Needs AWS credentials. |
| `npm run synth` | `cdk synth` for every config in `config/`, failing on any cdk-nag error. |
| `npx cdk diff --all -c env=<env>` | Compare with what is deployed. Needs AWS credentials. |

## Running tests

### Python unit tests

```bash
npm run test:py

# One file, one test, or by keyword, without the coverage gate
python3 -m pytest test/lambda/test_case_retrieval.py --no-cov
python3 -m pytest test/lambda/test_mcp_sql_guard.py -k forbidden --no-cov

# Coverage report as HTML in htmlcov/
python3 -m pytest --cov-report=html
```

The settings are in `pyproject.toml`: `src/lambda` and `scripts` are on the import path, and the run fails if branch coverage of `src/lambda` is below 80%. AWS calls are mocked with `moto` or stubbed clients, so no credentials are used and nothing leaves your machine. Shared fixtures are in `test/lambda/conftest.py` and `test/scripts/conftest.py`.

### CDK tests

```bash
npm run test:cdk

# One file
npx jest test/cdk/security.test.ts
```

The CDK tests build the app from in-memory fixture configs and check the synthesised templates: security settings, reliability and observability, analytics, optional stacks, config validation, layers, cdk-nag and per-stack snapshots.

Snapshots normalise asset hashes, so editing Lambda code or templates does not change them; only infrastructure changes do. When you change infrastructure on purpose, review the snapshot diff like any other change and accept it with:

```bash
npx jest -u test/cdk/snapshot.test.ts
```

### Prompt tests

The static template checks and the offline regression tests in `test/prompts/` run as part of `npm run test:py`. The live tests call Bedrock and run only on request:

```bash
AWS_PROFILE=<profile> AWS_REGION=<region> npm run test:prompts:live
```

How these tests work, and when to run the live ones, is described in [prompts.md](prompts.md#prompt-regression-tests).

## Linting and type checks

```bash
npm run lint
npm run typecheck
```

To fix most Python lint findings and reformat automatically:

```bash
python3 -m ruff check --fix .
python3 -m ruff format .
```

- **Python** uses `ruff` (line length 120, rules `E`, `F`, `W`, `I`, `B`, `UP`, `S`, `SIM` and `RUF`) and `mypy` with `disallow_untyped_defs`, over `src/lambda` and `scripts`. Every function needs type annotations.
- **TypeScript** uses `eslint` with the recommended and `typescript-eslint` rules, plus `eqeqeq`, and `tsc --noEmit`.

Security rules (`S`, from Bandit) are on for production code. If a finding is a false positive, add a targeted `# noqa: <rule> - <reason>` on the line rather than a file-wide ignore.

## Synthesising

```bash
# Every committed config
npm run synth

# Only some environments
node scripts/synth-all.mjs dev
```

`scripts/synth-all.mjs` runs `npx cdk synth --quiet -c env=<env> --output cdk.out/<env>` for each `config/<env>.json` except `schema.json` and `example.json`, and fails if synth fails or prints any `AwsSolutions` error. Your own config files in `config/` are synthesised too, so a broken config fails `npm run verify` early.

Config validation runs at synth time and lists every problem at once, for example:

```text
Invalid Case Insights configuration (prod):
  - mcpAllowedPrincipals must list at least one principal when enableMcp is true
```

See [configuration.md](configuration.md) for every field.

## cdk-nag

The [cdk-nag](https://github.com/cdklabs/cdk-nag) `AwsSolutions` rule pack is applied to every stack in `lib/app.ts`. Each rule finding is an error unless it is suppressed with a written reason, and `npm run synth` and the CDK tests fail on unsuppressed errors.

### Reading the findings

Synth prints each finding with the rule ID and the construct path, for example:

```text
[Error at /CaseInsightsCoreStack-cidev/CaseCollection/CaseRetrieval/Role/DefaultPolicy/Resource] AwsSolutions-IAM5: The IAM entity contains wildcard permissions ...
```

It also writes a CSV report per stack to `cdk.out/<env>/AwsSolutions--<StackName>-NagReport.csv`, with the columns `Rule ID`, `Resource ID`, `Compliance`, `Exception Reason`, `Rule Level` and `Rule Info`. Every rule checked against every resource has a row. The `Compliance` column is `Compliant`, `Non-Compliant` (an error that fails synth) or `Suppressed` (an accepted finding, with its reason in `Exception Reason`). CI uploads these reports as the `cdk-nag-reports` artefact.

### Fixing or suppressing

Fix the finding where you can: tighten the policy, enable the encryption, add the logging. Suppress only when the finding does not apply or the alternative is worse, and say why in terms a security reviewer can check.

Use the `suppress()` helper from `lib/nag.ts` on the narrowest construct, and limit `AwsSolutions-IAM5` suppressions with `appliesTo` so they cover only the wildcard you mean:

```typescript
import { suppress } from '../nag';

suppress(myRole, [
  {
    id: 'AwsSolutions-IAM5',
    reason: 'The function reads every object under the fixed runs/ prefix of the account-list bucket.',
    appliesTo: [{ regex: '/^Resource::<.*Bucket.*\\.Arn>\\/runs\\/\\*$/g' }],
  },
]);
```

Rules for suppressions:

- Every suppression needs a reason of at least 30 characters; `test/cdk/nag.test.ts` checks this.
- `lib/nag.ts` holds the suppressions every function shares (`RUNTIME_SUPPRESSION` and `STANDARD_IAM5_SUPPRESSION`). Do not widen them for one function; add a local suppression instead.
- The nag tests run against four configurations: dev, prod, dev without MCP, and dev without analytics. Check that a change passes in all of them.
- List new justified suppressions in [security.md](security.md).

## Adding a Lambda function

1. **Write the handler** in `src/lambda/<function_name>/app.py`, next to an empty `__init__.py` as in the other function directories. Follow the existing functions: Powertools `Logger`, `Tracer` and `Metrics` at module level, `@logger.inject_lambda_context(log_event=False)`, `@tracer.capture_lambda_handler` and `@metrics.log_metrics(raise_on_empty_metrics=False)` on the handler, settings read with `require_env` and `int_env` from `common.env`, and SQS batches processed with `process_sqs_batch` from `common.idempotency` so partial failures are reported and duplicates are ignored. Put reusable logic in `src/lambda/common/`.

2. **Write the tests** in `test/lambda/test_<function_name>.py`. Keep total coverage above 80%.

3. **Add the function** in the construct it belongs to, using `CaseInsightsFunction`:

   ```typescript
   this.myFunction = new CaseInsightsFunction(this, 'MyFunction', {
     config,
     key,
     layers: props.layers,
     name: 'MyFunction',          // Lambda-MyFunction-<uniqueId>, role CaseInsights-MyFunction-<uniqueId>
     codeDir: 'my_function',      // src/lambda/my_function, handler my_function.app.handler
     service: 'my-function',      // Powertools service name and metric dimension
     description: 'What the function does',
     timeout: Duration.minutes(1),
     includeTemplates: false,     // true only if it reads the prompt templates
     environment: { RAW_BUCKET: props.rawBucketName },
   });
   this.myFunction.allowList(props.rawBucketName).allowRead(props.rawBucketName);
   ```

   `CaseInsightsFunction` gives the function the Python 3.12 arm64 runtime, its own role, its own KMS-encrypted log group with `logRetentionDays`, X-Ray tracing, encrypted environment variables, the dependencies and common layers, and the shared cdk-nag suppressions. Grant permissions with the helpers (`allowList`, `allowRead`, `allowWrite`, `allowDelete`, `allowKms`, `allowIdempotency`, `allowAssumeMemberRole`) or with `fn.role.addToPolicy(...)` for anything else, always scoped to specific resources.

4. **Add it to monitoring** by adding it to the `functions` list in `lib/stacks/core-stack.ts`, which gives it an errors alarm and a line on the dashboard's Lambda errors widget. Add custom metrics to [monitoring.md](monitoring.md) and the runbook if they need an alarm.

5. **Check** with `npm run verify`, accept any intended snapshot change, and update [architecture.md](architecture.md), [resources.md](resources.md) and [permissions.md](permissions.md).

## Adding an MCP tool

1. **Implement the tool** in `src/lambda/mcp_server/tools.py` as a function `(args, ctx) -> dict`. Build SQL only from validated arguments: use `build_where(args)` for the common filters, `sql_literal()` for any other string value, and `table_reference()` for the table name. Run queries with `_query(sql, ctx)`, which stops the query before the API Gateway timeout. Raise `ToolError` for failures the caller should see.

2. **Register it** in the `TOOLS` dictionary with a name, a description that tells the model when to use it (include an example question), and an input schema built with `_schema(...)`. Reuse `FILTER_PROPERTIES`, `RCA_ENUM` and `LIFECYCLE_ENUM` where they fit. The validator in `src/lambda/mcp_server/validation.py` supports `type`, `enum`, `pattern` (matched against the whole value), `minLength`, `maxLength`, `minimum`, `maximum`, `default` and `required`, and `_schema` rejects unknown arguments.

3. **Keep within the limits**: a request must finish in 29 seconds, the response comes back through API Gateway, and every query runs in the workgroup with its scan cutoff. Prefer aggregates over raw rows, and cap row counts.

4. **Test it** in `test/lambda/test_mcp_tools.py`: argument validation, the generated SQL, and the shaping of the result. If it calls Bedrock, stub the call as the existing tests do.

5. **Grant permissions** in `lib/constructs/mcp-server.ts` if the tool needs anything new. Athena, Glue, the processed bucket, the results bucket and the configured Bedrock model are already granted.

6. **Document it** in the [tool reference](mcp-server-deployment.md#tool-reference) and the README's tool list. The acceptance check that Kiro lists all eight tools needs updating too.

## Updating Python dependencies

There are three sets of Python requirements. Each has a `.in` file with the direct dependencies and a `.txt` file compiled from it with exact versions and hashes:

| File | Used by |
|------|---------|
| `src/layers/dependencies/requirements.in` | The dependencies Lambda layer (Powertools and `boto3`). |
| `scripts/requirements.in` | The operator scripts (`boto3` and `pandas`). |
| `requirements-dev.in` | Development and CI. Includes the other two with `-r`, plus the test and lint tools. |

To change a version:

1. Make sure the development environment is installed (`pip install -r requirements-dev.txt`); it includes `pip-tools`, which provides `pip-compile`.

2. Edit the pinned version in the relevant `.in` file. Keep `boto3` at the same version in all three files: the layer's comment explains why its `botocore` must match.

3. Recompile, in this order, because `requirements-dev.in` includes the other two:

   ```bash
   pip-compile --generate-hashes --strip-extras -o src/layers/dependencies/requirements.txt src/layers/dependencies/requirements.in
   pip-compile --generate-hashes --strip-extras -o scripts/requirements.txt scripts/requirements.in
   pip-compile --generate-hashes --strip-extras --allow-unsafe -o requirements-dev.txt requirements-dev.in
   ```

   These match the commands recorded in the headers of the committed `.txt` files. Run them with Python 3.12, so the resolution matches the Lambda runtime.

4. Reinstall and verify:

   ```bash
   pip install --require-hashes -r requirements-dev.txt
   npm run verify
   ```

The layer is built for Python 3.12 on Linux arm64 with `--only-binary=:all:`, so every runtime dependency must publish a `manylinux2014_aarch64` (or compatible) wheel. If synth falls back to Docker or fails while building the dependencies layer, a dependency probably has no such wheel.

## Updating Node.js dependencies

Versions in `package.json` are exact. To update one:

```bash
npm install --save-exact aws-cdk-lib@<version>
npm run verify
```

Update `aws-cdk-lib` and the `aws-cdk` CLI together, and read the CDK release notes for new feature flags before adding them to `cdk.json`. Commit `package-lock.json` with the change.

## CI pipeline

`.github/workflows/ci.yml` runs on every pull request, on pushes to `main`, and on demand. It has one job, `npm run verify`, on `ubuntu-latest`:

1. Checks out the code without keeping the Git credentials.
2. Sets up Node.js 22 and Python 3.12, with npm and pip caching.
3. Installs dependencies with `npm ci` and `pip install --require-hashes -r requirements-dev.txt`.
4. Runs `npm run verify`: lint, type checks, Python tests with the 80% coverage gate, CDK tests, and synth with cdk-nag.
5. Uploads the cdk-nag CSV reports as the `cdk-nag-reports` artefact for 14 days, even when an earlier step failed.

The workflow has read-only repository permissions and needs no AWS credentials or secrets. Third-party actions are pinned to commit SHAs. A newer push to the same pull request or branch cancels the run in progress. The job times out after 30 minutes.

The live prompt tests do not run in CI because they need AWS credentials. Run them yourself when you change prompts, categories or the model, and say so in the pull request.
