import { App, Aspects, Tags } from 'aws-cdk-lib';
import { AwsSolutionsChecks } from 'cdk-nag';
import { CaseInsightsConfig } from './config';
import { Names } from './naming';
import { CaseInsightsAnalyticsStack } from './stacks/analytics-stack';
import { CaseInsightsCoreStack } from './stacks/core-stack';
import { CaseInsightsMcpStack } from './stacks/mcp-stack';
import { CaseInsightsMemberRoleStackSet } from './stacks/member-role-stackset-stack';

export interface CaseInsightsStacks {
  readonly core: CaseInsightsCoreStack;
  readonly memberRole: CaseInsightsMemberRoleStackSet;
  readonly analytics?: CaseInsightsAnalyticsStack;
  readonly mcp?: CaseInsightsMcpStack;
}

/** Add every Case Insights stack to `app` and run cdk-nag over all of them. */
export function buildCaseInsights(app: App, config: CaseInsightsConfig): CaseInsightsStacks {
  const names = new Names(config);
  const env = { account: config.managementAccountId, region: config.region };
  const description = (part: string): string => `AWS Support Case Insights (${config.uniqueId}): ${part}`;

  const core = new CaseInsightsCoreStack(app, names.coreStack, {
    env,
    config,
    description: description('pipeline, storage and observability'),
    // No termination protection: the documented `cdk destroy --all` teardown must work, and prod data
    // survives it because buckets, the KMS key and the idempotency table are retained.
  });

  const memberRole = new CaseInsightsMemberRoleStackSet(app, names.memberRoleStack, {
    env,
    config,
    trustedRoleArns: core.memberRoleTrustedRoleArns,
    description: description('member-account role StackSet'),
  });
  memberRole.addStackDependency(core);

  let analytics: CaseInsightsAnalyticsStack | undefined;
  let mcp: CaseInsightsMcpStack | undefined;
  if (config.enableAnalytics) {
    analytics = new CaseInsightsAnalyticsStack(app, names.analyticsStack, {
      env,
      config,
      key: core.dataStores.key,
      processedBucketName: core.dataStores.processedBucket.bucketName,
      accessLogsBucketName: core.dataStores.accessLogsBucket.bucketName,
      description: description('Glue and Athena analytics'),
    });
    if (config.enableMcp) {
      mcp = new CaseInsightsMcpStack(app, names.mcpStack, {
        env,
        config,
        key: core.dataStores.key,
        processedBucketName: core.dataStores.processedBucket.bucketName,
        athenaResultsBucketName: analytics.analytics.resultsBucket.bucketName,
        databaseName: analytics.analytics.databaseName,
        tableName: analytics.analytics.tableName,
        workgroupName: analytics.analytics.workgroupName,
        description: description('MCP server'),
      });
      mcp.addStackDependency(analytics);
    }
  }

  for (const stack of [core, memberRole, analytics, mcp]) {
    if (!stack) continue;
    Tags.of(stack).add('Application', 'CaseInsights');
    Tags.of(stack).add('Environment', config.environment);
    Tags.of(stack).add('UniqueId', config.uniqueId);
  }
  Aspects.of(app).add(new AwsSolutionsChecks({ verbose: true }));
  return { core, memberRole, analytics, mcp };
}
