# MCP server deployment and use

The optional MCP server lets Kiro, Claude Desktop and other [Model Context Protocol](https://modelcontextprotocol.io/) clients answer plain-language questions about your support cases, such as "which services drive most of our cases?" or "are incidents clustering on Mondays?". It runs in your management account, reads only the Case Insights data, and is reachable only by the IAM principals you list.

## Contents

- [Architecture](#architecture)
- [Enabling the MCP server](#enabling-the-mcp-server)
- [Security controls](#security-controls)
- [Why a SigV4 client bridge is needed](#why-a-sigv4-client-bridge-is-needed)
- [Setting up the bridge](#setting-up-the-bridge)
- [Configuring Kiro](#configuring-kiro)
- [Configuring Claude Desktop](#configuring-claude-desktop)
- [Tool reference](#tool-reference)
- [Testing](#testing)
- [Limits](#limits)
- [Troubleshooting](#troubleshooting)
- [Disabling the MCP server](#disabling-the-mcp-server)

## Architecture

```mermaid
flowchart LR
  subgraph Workstation
    K[Kiro or Claude Desktop] -- "stdio JSON-RPC" --> B[scripts/mcp_aws_client.py]
  end
  B -- "HTTPS POST, SigV4 signed" --> W[AWS WAF web ACL]
  subgraph Management account
    W --> A["API Gateway REST API<br/>CaseInsights-Mcp-&lt;uniqueId&gt;, stage v1, POST /mcp<br/>IAM auth, resource policy, throttling"]
    A --> L[Lambda-McpServer-&lt;uniqueId&gt;]
    L --> Q[Athena workgroup CaseInsights-&lt;uniqueId&gt;]
    Q --> G[Glue table case_summary]
    Q --> S[(Processed bucket)]
    L --> M[Amazon Bedrock]
  end
```

1. The MCP client starts `scripts/mcp_aws_client.py` as a local subprocess and talks to it over standard input and output, as it would with any local MCP server.
2. The bridge signs each JSON-RPC message with your AWS credentials (Signature Version 4) and posts it to the API.
3. AWS WAF and API Gateway check the request: rate, size, signature, principal and Organization.
4. The `Lambda-McpServer-<uniqueId>` function implements MCP over HTTP with JSON responses (the methods `initialize`, `ping`, `tools/list` and `tools/call`) and runs the eight tools. Tools query Athena in the solution's workgroup, and two of them also call the configured Bedrock model.

The server reports itself as `case-insights` version `1.0.0` and supports MCP protocol versions `2025-06-18`, `2025-03-26` and `2024-11-05`.

The MCP stack depends on the analytics stack, because every tool reads the `case_summary` table.

## Enabling the MCP server

1. Find the IAM role ARN of each person or tool that should use the server. `mcpAllowedPrincipals` takes role or user ARNs, not the session ARN that `aws sts get-caller-identity` prints. To turn a session into a role ARN:

   ```bash
   # Prints arn:aws:sts::<account>:assumed-role/<roleName>/<session>
   aws sts get-caller-identity --query Arn --output text

   # Prints the role ARN, including any path
   aws iam get-role --role-name <roleName> --query 'Role.Arn' --output text
   ```

   Roles created by IAM Identity Center have a path, for example `arn:aws:iam::<managementAccountId>:role/aws-reserved/sso.amazonaws.com/AWSReservedSSO_<PermissionSetName>_<suffix>`. Use the full ARN that `get-role` returns. Wildcards are not accepted.

2. Edit `config/<env>.json`:

   ```json
   {
     "enableAnalytics": true,
     "enableMcp": true,
     "mcpAllowedPrincipals": [
       "arn:aws:iam::<managementAccountId>:role/aws-reserved/sso.amazonaws.com/AWSReservedSSO_<PermissionSetName>_<suffix>",
       "arn:aws:iam::<managementAccountId>:role/<analystRoleName>"
     ]
   }
   ```

   Synth fails if `enableMcp` is `true` while `enableAnalytics` is `false`, or if `mcpAllowedPrincipals` is empty. The other MCP settings and their defaults are:

   | Field | Default | Effect |
   |-------|---------|--------|
   | `mcpThrottleRateLimit` | `10` | Steady-state requests per second for the API stage. |
   | `mcpThrottleBurstLimit` | `20` | Burst capacity for the API stage. |
   | `mcpWafRateLimit` | `300` | Requests per IP address in any 5-minute window before AWS WAF blocks. |
   | `mcpAuthFailureAlarmThreshold` | `10` | Authentication failures in 5 minutes that raise the MCP auth failures alarm. |

   Every field is described in [configuration.md](configuration.md).

3. Check and deploy:

   ```bash
   npm run verify
   npx cdk diff --all -c env=<env>
   npx cdk deploy --all -c env=<env> --require-approval broadening
   ```

4. Read the outputs of `CaseInsightsMcpStack-<uniqueId>`:

   ```bash
   aws cloudformation describe-stacks --stack-name CaseInsightsMcpStack-<uniqueId> --region <region> \
     --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output table
   ```

   | Output | Contents |
   |--------|----------|
   | `McpServerUrl` | The endpoint, `https://<apiId>.execute-api.<region>.amazonaws.com/v1/mcp`. |
   | `McpApiId` | The REST API ID. |
   | `WebAclArn` | The AWS WAF web ACL attached to the stage. |

Principals in the management account need nothing else: the API's resource policy allows them. A principal in another account of the Organization also needs an identity policy that allows `execute-api:Invoke` on the API, because cross-account calls must be allowed on both sides:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "execute-api:Invoke",
      "Resource": "arn:aws:execute-api:<region>:<managementAccountId>:<apiId>/v1/POST/mcp"
    }
  ]
}
```

To add or remove a user later, change `mcpAllowedPrincipals` and deploy again. The caller permissions are also summarised in [permissions.md](permissions.md#calling-the-mcp-server).

## Security controls

| Control | Detail |
|---------|--------|
| IAM authentication | `POST /mcp` uses `AWS_IAM` authorisation. Unsigned or wrongly signed requests are rejected by API Gateway before they reach Lambda. |
| Resource policy | Allows `execute-api:Invoke` only for the principals in `mcpAllowedPrincipals`, explicitly denies every other principal (compared with `aws:PrincipalArn`), and denies any caller outside your Organization (`aws:PrincipalOrgID`). |
| AWS WAF | Web ACL `CaseInsights-Mcp-<uniqueId>-waf` with three rules: `RateLimitPerIp` (blocks an IP address above `mcpWafRateLimit` requests in 5 minutes), `BodyLargerThan32KB`, and the `AWSManagedRulesCommonRuleSet` managed group. The group's own 8 KB body-size rule is set to count only, because the 32 KB rule replaces it. |
| Throttling | Stage-level rate and burst limits from `mcpThrottleRateLimit` and `mcpThrottleBurstLimit`. |
| Request validation | API Gateway rejects bodies that are not a JSON-RPC 2.0 request object (`jsonrpc` must be `"2.0"`, `method` a string of at most 128 characters, `params` an object). The function enforces the 32 KB cap again and rejects batch requests. |
| Argument validation | Every tool checks its arguments against its schema. Unknown arguments are rejected, and filter values must match strict patterns or enums before they are placed in SQL. Table and database names come from the function's environment, never from the caller. |
| Read-only SQL | `query_athena` accepts one `SELECT`, `SHOW`, `DESCRIBE` or `WITH` statement. Keywords that can change data or metadata (for example `INSERT`, `DROP`, `ALTER`, `MSCK`, `UNLOAD`) are rejected anywhere outside string literals and quoted identifiers. |
| Least-privilege role | The function can run queries only in the `CaseInsights-<uniqueId>` workgroup, read only the solution's Glue database, read the processed bucket, write only to the Athena results bucket, and invoke only the configured Bedrock model. |
| Cost and abuse limits | Reserved concurrency of 20, a 30-second function timeout, the workgroup's per-query scan cutoff (`athenaBytesScannedCutoffBytes`), at most 1,000 rows per query and at most 200 cases per Bedrock analysis. |
| Logging and alarms | JSON access logs in `/aws/apigateway/CaseInsights-Mcp-<uniqueId>/access` record the caller ARN, source IP, status and any error or WAF result, but never request bodies. The `McpAuthFailures` metric counts authentication failures and has an alarm. See [monitoring.md](monitoring.md) and [logging.md](logging.md). |
| No CORS | The API does not send CORS headers, so it cannot be called from a web page. |

Answers from the tools can contain case summaries, subjects and the `submittedby` email addresses of requesters, and they appear in your MCP client's conversation history. The data does not leave AWS on the server side, but treat the client conversation as you would the case data. For the wider threat model, see [security.md](security.md).

## Why a SigV4 client bridge is needed

MCP clients such as Kiro and Claude Desktop can either start a local server and talk to it over standard input and output, or call a remote server over HTTP with optional OAuth. They cannot sign requests with AWS Signature Version 4, which IAM authentication requires.

`scripts/mcp_aws_client.py` closes that gap. To the client it is an ordinary local stdio server. For each newline-delimited JSON-RPC message it:

1. Loads your current AWS credentials from the default credential chain or `AWS_PROFILE`. Refreshable credentials such as IAM Identity Center sessions or assumed roles are re-read for every request, so a long editor session keeps working after the credentials rotate.
2. Signs the message for service `execute-api` in the API's Region and posts it to `MCP_SERVER_URL`.
3. Writes the response back on standard output and turns HTTP failures (401, 403, 413, 429, 5xx, timeouts, network errors) into JSON-RPC errors the client can show.

It uses only the Python standard library and `boto3`, logs only to standard error, and sends up to four requests at a time, so a slow Athena query does not hold up other calls. It refuses messages over 32 KB before sending them.

This approach keeps authentication inside IAM: no API keys or long-lived secrets to manage, and access is granted and revoked through `mcpAllowedPrincipals` and your normal credential management.

## Setting up the bridge

You need Python 3.12 or later with `boto3`, and AWS credentials for a principal in `mcpAllowedPrincipals`.

```bash
git clone https://github.com/bsadkins/factorytestsample2.git && cd factorytestsample2
python3 -m venv .venv-mcp && source .venv-mcp/bin/activate
pip install -r scripts/requirements.txt
```

`scripts/requirements.txt` also installs `pandas` for the CSV export. If you only need the bridge, `pip install boto3` is enough.

Note the absolute path of the virtual environment's Python (`$(pwd)/.venv-mcp/bin/python`) and of `scripts/mcp_aws_client.py`; the client configuration needs both. Using the virtual environment's Python, rather than `python3`, makes sure the client finds `boto3`.

The bridge reads these settings. Each environment variable has a matching command-line option.

| Environment variable | Option | Default | Meaning |
|----------------------|--------|---------|---------|
| `MCP_SERVER_URL` | `--url` | None (required) | The `McpServerUrl` stack output. Must be `https://`. |
| `AWS_REGION` | `--region` | `AWS_DEFAULT_REGION`, then the Region in the URL | Signing Region. |
| `AWS_PROFILE` | `--profile` | Default credential chain | Named profile for the credentials. |
| `MCP_TIMEOUT_SECONDS` | `--timeout` | `35` | HTTP timeout in seconds. |
| `MCP_CLIENT_LOG_LEVEL` | `--log-level` | `WARNING` | `DEBUG`, `INFO`, `WARNING` or `ERROR`, written to standard error. |
| | `--workers` | `4` | Maximum concurrent requests. |

If you sign in with IAM Identity Center, run `aws sso login --profile <profile>` before starting the client, and again when the session expires.

## Configuring Kiro

1. Copy the example configuration in the repository:

   ```bash
   cp .kiro/settings/mcp.json.example .kiro/settings/mcp.json
   ```

   `.kiro/settings/mcp.json` is ignored by Git, so your endpoint and profile stay local. To use the server in every workspace, put the same content in your user-level `~/.kiro/settings/mcp.json` instead.

2. Edit `.kiro/settings/mcp.json`:

   ```json
   {
     "mcpServers": {
       "case-insights": {
         "command": "<absolute-path-to-repo>/.venv-mcp/bin/python",
         "args": ["<absolute-path-to-repo>/scripts/mcp_aws_client.py"],
         "env": {
           "MCP_SERVER_URL": "https://<apiId>.execute-api.<region>.amazonaws.com/v1/mcp",
           "AWS_REGION": "<region>",
           "AWS_PROFILE": "<profile>"
         },
         "disabled": false,
         "autoApprove": []
       }
     }
   }
   ```

   Leave out `AWS_PROFILE` to use the default credential chain. The example file uses `python3` as the command, which works when that interpreter has `boto3` installed.

3. Open the Kiro MCP panel and check that `case-insights` is connected and lists eight tools. Kiro asks before each tool call. To skip the prompt for read-only tools you trust, add their names to `autoApprove`, for example `["get_case_summary", "get_temporal_patterns"]`.

4. Ask a question in chat, for example "Using case-insights, what is our top RCA category this quarter?".

## Configuring Claude Desktop

Claude Desktop reads `claude_desktop_config.json`, which you can open from **Settings**, **Developer**, **Edit Config**. It lives at `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS and `%APPDATA%\Claude\claude_desktop_config.json` on Windows. Add the server:

```json
{
  "mcpServers": {
    "case-insights": {
      "command": "<absolute-path-to-repo>/.venv-mcp/bin/python",
      "args": ["<absolute-path-to-repo>/scripts/mcp_aws_client.py"],
      "env": {
        "MCP_SERVER_URL": "https://<apiId>.execute-api.<region>.amazonaws.com/v1/mcp",
        "AWS_REGION": "<region>",
        "AWS_PROFILE": "<profile>"
      }
    }
  }
}
```

On Windows the interpreter is `<absolute-path-to-repo>\\.venv-mcp\\Scripts\\python.exe` (backslashes doubled in JSON). Restart Claude Desktop after saving. The tools appear under the tools icon in the message box.

Claude Desktop starts the bridge without your shell profile, so set every variable the bridge needs in `env`, including `AWS_PROFILE` if you do not use the default credentials.

## Tool reference

All tools return a JSON object, both as text content and as `structuredContent`. When a tool fails at run time, for example because SQL was rejected or a query failed, the result has `isError: true` and an `error` message. Invalid arguments are reported as JSON-RPC error `-32602` with the message `Invalid arguments for <tool>: ...`.

### Common filters

Every tool except `query_athena` and `analyze_with_bedrock` accepts these optional filters. Unknown arguments are rejected.

| Argument | Format | Effect |
|----------|--------|--------|
| `start_date` | `YYYY-MM-DD` | Cases created on or after this date (UTC). |
| `end_date` | `YYYY-MM-DD` | Cases created on or before this date (UTC). |
| `account_id` | 12 digits | One member account. |
| `service_code` | Lower-case letters, digits and hyphens, up to 64 characters | One AWS Support service code, for example `amazon-elastic-compute-cloud-linux`. |
| `severity` | `low`, `normal`, `high`, `urgent` or `critical` | One case severity. |

Where a tool takes `rca_category` or `lifecycle_category`, the value must be one of the categories in [prompts.md](prompts.md#taxonomies), or `Unclassified`.

### query_athena

Runs one read-only SQL statement against the `case_summary` table and returns the rows.

| Argument | Required | Format |
|----------|----------|--------|
| `sql` | Yes | 1 to 10,000 characters. One `SELECT`, `SHOW`, `DESCRIBE` or `WITH` statement. |
| `max_rows` | No | 1 to 1,000, default 100. |

Returns `columns`, `rows`, `row_count`, `truncated` (more rows existed than `max_rows`) and `bytes_scanned`.

The table and column names are in [athena.md](athena.md#table-schema). Unquoted words that the allowlist reserves, such as `start` or `set`, are rejected even as column aliases; quote them (`AS "start"`) or choose another name.

Example prompts:

- "Run a query that counts cases by severity for account 111122223333."
- "Show me the ten most recent cases with RCA category Throttling, with their summaries."

### analyze_with_bedrock

Sends a prompt, with optional supporting data, to the configured Bedrock model and returns its answer. Useful for asking the model to interpret results from another tool.

| Argument | Required | Format |
|----------|----------|--------|
| `prompt` | Yes | 1 to 8,000 characters. |
| `context` | No | Up to 20,000 characters of data to analyse. |

Returns `analysis` and `model_id`.

Example prompt: "Take the RCA distribution you just retrieved and suggest three governance actions for our platform team."

### get_case_summary

The distribution of cases by RCA category.

Arguments: the common filters.

Returns `total_cases` and `rca_distribution`, a list of `rca_category`, `case_count` and `percentage`.

Example prompts:

- "What is our top RCA category this quarter?"
- "How are urgent and critical cases split by root cause since January?"

### analyze_case_summaries

Reads up to `max_cases` case summaries in a date range and asks Bedrock to analyse them.

| Argument | Required | Format |
|----------|----------|--------|
| `start_date`, `end_date` | Yes | `YYYY-MM-DD`. |
| `account_id`, `service_code`, `severity` | No | As in the common filters. |
| `question` | No | Up to 2,000 characters. Default: "Summarise the main themes, recurring root causes, most affected services and the preventive practices worth investing in." |
| `max_cases` | No | 1 to 200, default 100. |

Returns `case_count`, `analysis` and `model_id`. The case data sent to the model is capped at 60,000 characters.

Example prompts:

- "Summarise last month's cases."
- "What themes come up in the RDS cases from the first quarter, and what should the database team change?"

### get_temporal_patterns

Case counts by day of the week, week of the month and month, all in UTC.

Arguments: the common filters, plus an optional `rca_category`.

Returns `total_cases`, `day_of_week`, `week_of_month`, `monthly_trend`, `busiest_day`, `busiest_day_share` and `timezone` (always `UTC`).

Example prompts:

- "Are incidents clustering on Mondays?"
- "Show the monthly trend of Customer Release cases this year."

### get_rca_analysis

RCA categories with counts, percentages and the most affected services.

| Argument | Required | Format |
|----------|----------|--------|
| Common filters | No | |
| `rca_category` | No | One RCA category. |
| `include_examples` | No | `true` to include up to two example reasons per category. Default `false`. |

Returns `rca_categories`, a list of `category`, `case_count`, `percentage` and `top_servicecode` (the three most affected services with their counts, for example `amazon-elastic-compute-cloud-linux (12), amazon-rds (4)`). With `include_examples`, `examples` lists up to two recent cases per category with `displayid`, `servicecode` and the classification `reason`.

Example prompts:

- "Which root causes are most common for EC2 cases, with examples?"
- "Break down Lack Monitoring cases by service."

### get_lifecycle_analysis

Resilience lifecycle categories, the practices that would most likely have prevented the cases, with counts, percentages, top services and top RCA categories.

| Argument | Required | Format |
|----------|----------|--------|
| Common filters | No | |
| `lifecycle_category` | No | One lifecycle category. |
| `include_examples` | No | `true` to include up to two example reasons per category. Default `false`. |

Returns `lifecycle_categories`, a list of `category`, `case_count`, `percentage`, `top_servicecode` and `top_rca_category` (each the top three values with their counts). With `include_examples`, `examples` lists up to two recent cases per category.

Example prompts:

- "Which practices should we invest in to prevent most of our cases?"
- "Show examples of cases where Load Testing would have helped."

### get_service_trends

Case counts by service and period, optionally for one RCA category.

| Argument | Required | Format |
|----------|----------|--------|
| Common filters | No | |
| `rca_category` | No | One RCA category. |
| `granularity` | No | `day`, `week` or `month`, default `month`. |
| `limit` | No | 1 to 1,000 rows, default 500. |

Returns `granularity`, `trends`, `truncated` and `top_services` (the ten services with the most cases, as `service_code` and `case_count`).

Example prompts:

- "Which services drive most of our cases?"
- "How have throttling cases per service changed week by week since March?"

## Testing

### Unsigned requests are rejected

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' \
  https://<apiId>.execute-api.<region>.amazonaws.com/v1/mcp
```

The expected output is `403`.

### Signed requests with awscurl

[awscurl](https://github.com/okigan/awscurl) signs requests with your AWS credentials:

```bash
pip install awscurl

# List the tools (expect eight)
awscurl --service execute-api --region <region> --profile <profile> -X POST \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
  https://<apiId>.execute-api.<region>.amazonaws.com/v1/mcp

# Temporal patterns for the first quarter
awscurl --service execute-api --region <region> --profile <profile> -X POST \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_temporal_patterns","arguments":{"start_date":"2026-01-01","end_date":"2026-03-31"}}}' \
  https://<apiId>.execute-api.<region>.amazonaws.com/v1/mcp

# A non-SELECT statement is rejected: the result has "isError": true and
# "SQL rejected: Only SELECT, SHOW, DESCRIBE and WITH statements are allowed"
awscurl --service execute-api --region <region> --profile <profile> -X POST \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"query_athena","arguments":{"sql":"DROP TABLE case_summary"}}}' \
  https://<apiId>.execute-api.<region>.amazonaws.com/v1/mcp
```

### Testing the bridge locally

Before configuring a client, check that the bridge works with your credentials by piping messages into it. It prints one response per request (in any order) and exits at the end of input.

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"manual-test","version":"1.0"}}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_case_summary","arguments":{}}}' \
| MCP_SERVER_URL=https://<apiId>.execute-api.<region>.amazonaws.com/v1/mcp AWS_REGION=<region> AWS_PROFILE=<profile> \
  python3 scripts/mcp_aws_client.py --log-level INFO
```

To experiment interactively, run the same command without the `printf` part, type one JSON message per line, and press Ctrl+D to finish.

If the output is an error with code `-32001` (`Not authorised`), `-32005` (credentials unavailable) or `-32004` (network), see [Troubleshooting](#troubleshooting).

## Limits

| Limit | Value | Where it comes from |
|-------|-------|---------------------|
| Request size | 32 KB | AWS WAF, the function and the bridge. |
| Time per request | 29 seconds | API Gateway integration timeout. Tools stop Athena queries that would run past it. |
| Concurrent requests | 20 | Function reserved concurrency. |
| Request rate | `mcpThrottleRateLimit` per second (burst `mcpThrottleBurstLimit`), and `mcpWafRateLimit` per IP address in 5 minutes | Stage throttling and AWS WAF. |
| Rows per `query_athena` call | 1,000 | Tool schema. |
| Cases per `analyze_case_summaries` call | 200, with at most 60,000 characters of case data | Tool schema and the function. |
| Data scanned per query | `athenaBytesScannedCutoffBytes` (1 GiB by default) | Athena workgroup. |
| Batch requests | Not supported by the server | The bridge splits client batches into single requests. |

Questions over long periods or many accounts may hit the 29-second limit. Narrow them with `start_date`, `end_date` or `account_id`.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| The client shows the server as failed or lists no tools | `MCP_SERVER_URL` or `AWS_REGION` is missing, Python cannot import `boto3`, or there are no credentials. | Run the bridge by hand as in [Testing the bridge locally](#testing-the-bridge-locally) and read the error on standard error. |
| `Not authorised (HTTP 403)` with `detail` mentioning an explicit deny | Your role is not in `mcpAllowedPrincipals`, you used a session ARN instead of the role ARN, or the caller is outside the Organization. | Add the role ARN from `aws iam get-role` and deploy. |
| `Not authorised (HTTP 403)` with `Missing Authentication Token` | The URL is wrong. | Use `McpServerUrl` exactly, ending in `/v1/mcp`. |
| `Not authorised (HTTP 403)` with `security token ... expired` | Credentials expired. | Run `aws sso login --profile <profile>` and restart the client. |
| `Throttled by the MCP API (HTTP 429)` | Stage throttling. | Slow down, or raise `mcpThrottleRateLimit` and `mcpThrottleBurstLimit`. |
| HTTP 403 `Forbidden` with no detail | AWS WAF blocked the request. | Check the web ACL's sampled requests; see [troubleshooting.md](troubleshooting.md#mcp). |
| `MCP server error (HTTP 504)` | The tool took longer than 29 seconds. | Narrow the question with filters, or lower `max_cases`. |
| Tool results are empty | New cases are not yet in Athena, or the filters exclude everything. | Start the crawler (see [athena.md](athena.md#partitions-and-the-crawler)) or relax the filters. |

The full list of MCP symptoms is in [troubleshooting.md](troubleshooting.md#mcp). For the MCP alarms, see [runbook.md](runbook.md#mcp-auth-failures) and [runbook.md](runbook.md#mcp-5xx-errors).

## Disabling the MCP server

The MCP stack imports values exported by the core and analytics stacks, so remove it before you turn it off in the config. If you set `enableMcp` to `false` first, the next deployment tries to delete exports that the MCP stack still uses, and fails.

1. With `enableMcp` still `true`, destroy the MCP stack:

   ```bash
   npx cdk destroy CaseInsightsMcpStack-<uniqueId> -c env=<env>
   ```

2. Set `"enableMcp": false` in `config/<env>.json` and deploy:

   ```bash
   npx cdk deploy --all -c env=<env>
   ```

The MCP stack holds no data, and its log groups are deleted with it. The account-level API Gateway CloudWatch Logs role is retained.
