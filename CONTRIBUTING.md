# Contributing guidelines

Thank you for your interest in contributing to Case Insights. Whether it's a bug report, a new feature, a correction or additional documentation, we value feedback and contributions from the community.

Read this document before you submit an issue or a pull request, so that we have all the information we need to respond effectively.

## Reporting bugs and requesting features

Use the GitHub issue tracker to report bugs or suggest features. Before you open an issue, check the existing open and recently closed issues to make sure somebody else hasn't already reported it.

Include as much of the following as you can:

- A reproducible test case or series of steps.
- The version of the code you are using (the commit ID or release tag).
- Any modifications you've made that are relevant to the bug.
- The relevant parts of the configuration file, with account IDs, Organization IDs, email addresses and principal ARNs replaced by `<placeholders>`.
- Anything unusual about your environment or deployment, such as the Region, OU layout or Support plans.
- The error output, for example from `npm run verify`, `npx cdk deploy` or the CloudWatch Logs of the failing function.

Never paste support case content, case summaries or other customer data into an issue. Case content can contain personal data.

## Contributing through pull requests

Contributions through pull requests are much appreciated. Before you send a pull request, make sure that:

1. You are working against the latest source on the `main` branch.
2. You have checked the existing open and recently merged pull requests, to make sure somebody else hasn't already addressed the problem.
3. You have opened an issue to discuss any significant work. We would hate for your time to be wasted.

To send a pull request:

1. Fork the repository and create a branch from `main` (see [Branch naming](#branch-naming)).
2. Set up your environment as described in [docs/development.md](docs/development.md).
3. Make your change. Focus on the specific change you are contributing; if you also reformat all the code, it is hard for us to focus on your change.
4. Add or update tests: pytest unit tests for Python changes, CDK assertion tests for infrastructure changes, and prompt regression fixtures for template changes.
5. Update the documentation in `docs/` and the `Unreleased` section of [CHANGELOG.md](CHANGELOG.md).
6. Run `npm run verify` and make sure it passes (see [Before you request a review](#before-you-request-a-review)).
7. Commit using [Conventional Commits](#commit-messages) and push to your fork.
8. Open a pull request into `main`, and describe what changed, why, and how you tested it.
9. Pay attention to the automated CI checks and stay involved in the conversation.

GitHub provides additional documentation on [forking a repository](https://help.github.com/articles/fork-a-repo/) and [creating a pull request](https://help.github.com/articles/creating-a-pull-request/).

### Branch naming

Create one branch per change, named after the type of change:

| Prefix | Use for | Example |
|--------|---------|---------|
| `feature/` | New functionality | `feature/mcp-account-filter` |
| `fix/` | Bug fixes | `fix/cleanup-stale-threshold` |
| `docs/` | Documentation-only changes | `docs/runbook-throttling` |
| `chore/` | Dependency updates, tooling and other maintenance | `chore/bump-aws-cdk-lib` |

Never push directly to `main`.

### Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):

```text
<type>(<optional scope>): <short summary in the imperative mood>

<optional body explaining what and why>

<optional footer, for example BREAKING CHANGE: or Refs: #123>
```

Common types are `feat`, `fix`, `docs`, `test`, `refactor`, `perf`, `build`, `ci` and `chore`. Useful scopes include `core`, `analytics`, `mcp`, `stackset`, `lambda`, `prompts`, `config` and `docs`. For example:

```text
feat(mcp): add account filter to get_service_trends
fix(lambda): skip accounts that return SubscriptionRequiredException
docs(runbook): describe Bedrock quota increase procedure
```

Mark breaking changes, such as a renamed configuration field or a change to the processed record schema, with `!` after the type or a `BREAKING CHANGE:` footer.

### Before you request a review

`npm run verify` must pass before a pull request is reviewed. It runs, in order:

1. `npm run lint`: ESLint for TypeScript, and `ruff check` and `ruff format --check` for Python.
2. `npm run typecheck`: `tsc --noEmit` and `mypy`.
3. `npm run test:py`: pytest unit tests for every Lambda function and script, with a minimum of 80% coverage.
4. `npm run test:cdk`: Jest CDK assertion and snapshot tests.
5. `npm run synth`: `cdk synth` for every environment in `config/`, failing on any unsuppressed cdk-nag finding.

The same target runs in CI on every pull request. If you change a prompt template, also bump the version in `src/templates/manifest.json` and, if you have Bedrock access, run `npm run test:prompts:live`. If you add a cdk-nag suppression, give it a written reason that explains why the finding does not apply.

## Finding contributions to work on

Looking at the existing issues is a great way to find something to contribute to. Issues labelled `help wanted` are a good place to start.

## Code of conduct

This project has adopted the [Amazon Open Source Code of Conduct](https://aws.github.io/code-of-conduct). For more information see the [Code of Conduct FAQ](https://aws.github.io/code-of-conduct-faq) or contact opensource-codeofconduct@amazon.com with any additional questions or comments. See also [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## Security issue notifications

If you discover a potential security issue in this project, we ask that you notify AWS Security through the [vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/). Do **not** create a public GitHub issue.

## Licensing

See the [LICENSE](LICENSE) file for this project's licensing. We will ask you to confirm the licensing of your contribution.
