import { CaseInsightsConfig } from './config';

/** Every physical resource name is derived here so the solution can be deployed more than once per account. */
export class Names {
  constructor(private readonly config: CaseInsightsConfig) {}

  get id(): string {
    return this.config.uniqueId;
  }

  get coreStack(): string {
    return `CaseInsightsCoreStack-${this.id}`;
  }

  get analyticsStack(): string {
    return `CaseInsightsAnalyticsStack-${this.id}`;
  }

  get mcpStack(): string {
    return `CaseInsightsMcpStack-${this.id}`;
  }

  get memberRoleStack(): string {
    return `CaseInsightsMemberRoleStackSet-${this.id}`;
  }

  get stackSet(): string {
    return `CaseInsights-MemberRole-${this.id}`;
  }

  get metricNamespace(): string {
    return `CaseInsights/${this.id}`;
  }

  get stateMachine(): string {
    return `CaseAnalysis-${this.id}`;
  }

  get athenaWorkgroup(): string {
    return `CaseInsights-${this.id}`;
  }

  get glueDatabase(): string {
    return `case_insights_${this.id}`;
  }

  get glueTable(): string {
    return 'case_summary';
  }

  get crawler(): string {
    return `case-insights-partition-crawler-${this.id}`;
  }

  get mcpApi(): string {
    return `CaseInsights-Mcp-${this.id}`;
  }

  get dashboard(): string {
    return `CaseInsights-${this.id}`;
  }

  get idempotencyTable(): string {
    return `CaseInsights-Idempotency-${this.id}`;
  }

  /** `Lambda-AccountLookup-<id>` */
  functionName(name: string): string {
    return `Lambda-${name}-${this.id}`;
  }

  /** `CaseInsights-AccountLookup-<id>` */
  roleName(name: string): string {
    return `CaseInsights-${name}-${this.id}`;
  }

  queueName(name: string): string {
    return `CaseInsights-${name}-${this.id}`;
  }

  dlqName(name: string): string {
    return `CaseInsights-${name}-DLQ-${this.id}`;
  }

  /** `ci-<id>-<purpose>-<account>-<region>`: at most 53 characters. */
  bucketName(purpose: string): string {
    return `ci-${this.id}-${purpose}-${this.config.managementAccountId}-${this.config.region}`;
  }

  alarmName(purpose: string): string {
    return `CaseInsights-${this.id}-${purpose}`;
  }
}
