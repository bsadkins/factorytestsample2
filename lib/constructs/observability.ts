import { Duration } from 'aws-cdk-lib';
import * as cw from 'aws-cdk-lib/aws-cloudwatch';
import * as cwActions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subscriptions from 'aws-cdk-lib/aws-sns-subscriptions';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as sfn from 'aws-cdk-lib/aws-stepfunctions';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { Names } from '../naming';
import { CaseInsightsFunction } from './python-function';

export interface MonitoredQueue {
  readonly label: string;
  readonly queue: sqs.IQueue;
}

export interface ObservabilityProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly functions: CaseInsightsFunction[];
  readonly stateMachine: sfn.IStateMachine;
  readonly deadLetterQueues: MonitoredQueue[];
}

const FIVE_MINUTES = Duration.minutes(5);

/**
 * The alarm topic, the CloudWatch dashboard and every alarm. MCP widgets and alarms refer to the
 * MCP stack's resources by their deterministic names, so the core stack does not depend on it.
 */
export class Observability extends Construct {
  readonly topic: sns.Topic;
  readonly dashboard: cw.Dashboard;
  readonly alarms: cw.Alarm[] = [];
  private readonly names: Names;
  private readonly namespace: string;

  constructor(scope: Construct, id: string, props: ObservabilityProps) {
    super(scope, id);
    const { config } = props;
    this.names = new Names(config);
    this.namespace = this.names.metricNamespace;

    this.topic = new sns.Topic(this, 'AlarmTopic', {
      topicName: `CaseInsights-Alarms-${config.uniqueId}`,
      displayName: `Case Insights alarms (${config.uniqueId})`,
      masterKey: props.key,
      enforceSSL: true,
    });
    if (config.alarmEmail) this.topic.addSubscription(new subscriptions.EmailSubscription(config.alarmEmail));

    // Alarms
    for (const fn of props.functions) {
      this.alarm(`${fn.displayName}Errors`, {
        metric: fn.function.metricErrors({ period: FIVE_MINUTES, statistic: 'Sum' }),
        threshold: 0,
        description: `${fn.displayName} reported errors. See docs/runbook.md#lambda-errors.`,
      });
    }
    this.alarm('StateMachineFailures', {
      metric: new cw.MathExpression({
        expression: 'failed + timedOut + aborted',
        usingMetrics: {
          failed: props.stateMachine.metricFailed({ period: FIVE_MINUTES, statistic: 'Sum' }),
          timedOut: props.stateMachine.metricTimedOut({ period: FIVE_MINUTES, statistic: 'Sum' }),
          aborted: props.stateMachine.metricAborted({ period: FIVE_MINUTES, statistic: 'Sum' }),
        },
        period: FIVE_MINUTES,
        label: 'Failed, timed out or aborted executions',
      }),
      threshold: 0,
      description: 'CaseAnalysis executions failed, timed out or were aborted. See docs/runbook.md#step-functions-failures.',
    });
    for (const { label, queue } of props.deadLetterQueues) {
      this.alarm(`${label}DlqNotEmpty`, {
        metric: queue.metricApproximateNumberOfMessagesVisible({ period: FIVE_MINUTES, statistic: 'Maximum' }),
        threshold: 0,
        description: `Messages are waiting in the ${label} dead-letter queue. See docs/runbook.md#dlq-messages.`,
      });
    }
    this.alarm('CleanupErrors', {
      metric: this.metric('CleanupErrors', 'case-cleanup', 'Sum', Duration.hours(1)),
      threshold: 0,
      description: 'Case Cleanup could not delete one or more stale case folders. See docs/runbook.md#cleanup-errors.',
    });
    this.alarm('DailyRunMissing', {
      metric: this.metric('DailyRunHeartbeat', 'account-reader', 'Sum', Duration.hours(1)),
      threshold: 1,
      comparisonOperator: cw.ComparisonOperator.LESS_THAN_THRESHOLD,
      evaluationPeriods: 24,
      datapointsToAlarm: 24,
      treatMissingData: cw.TreatMissingData.BREACHING,
      description: 'No daily run heartbeat in the last 24 hours. See docs/runbook.md#daily-run-missing.',
    });

    if (config.enableMcp) {
      const api = { ApiName: this.names.mcpApi, Stage: 'v1' };
      this.alarm('McpAuthFailures', {
        metric: new cw.Metric({ namespace: this.namespace, metricName: 'McpAuthFailures', statistic: 'Sum', period: FIVE_MINUTES }),
        threshold: config.mcpAuthFailureAlarmThreshold - 1,
        description: `At least ${config.mcpAuthFailureAlarmThreshold} rejected MCP requests in 5 minutes. See docs/runbook.md#mcp-auth-failures.`,
      });
      this.alarm('Mcp5xxErrors', {
        metric: new cw.Metric({ namespace: 'AWS/ApiGateway', metricName: '5XXError', dimensionsMap: api, statistic: 'Sum', period: FIVE_MINUTES }),
        threshold: 0,
        description: 'The MCP API returned 5xx responses. See docs/runbook.md#mcp-5xx-errors.',
      });
      this.alarm('McpServerErrors', {
        metric: new cw.Metric({
          namespace: 'AWS/Lambda',
          metricName: 'Errors',
          dimensionsMap: { FunctionName: this.names.functionName('McpServer') },
          statistic: 'Sum',
          period: FIVE_MINUTES,
        }),
        threshold: 0,
        description: 'The MCP server function reported errors. See docs/runbook.md#lambda-errors.',
      });
    }

    // Dashboard
    this.dashboard = new cw.Dashboard(this, 'Dashboard', {
      dashboardName: this.names.dashboard,
      defaultInterval: Duration.days(7),
    });
    const daily = Duration.days(1);
    const graph = (title: string, left: cw.IMetric[], options: Partial<cw.GraphWidgetProps> = {}): cw.GraphWidget =>
      new cw.GraphWidget({ title, left, width: 12, height: 6, ...options });

    this.dashboard.addWidgets(
      new cw.TextWidget({
        markdown: `# Case Insights (${config.uniqueId})\nDaily pipeline health. Alarms go to SNS topic \`${this.topic.node.id}\`. Runbook: \`docs/runbook.md\`.`,
        width: 24,
        height: 2,
      }),
    );
    this.dashboard.addWidgets(
      graph('Accounts discovered and skipped', [
        this.metric('AccountsDiscovered', 'account-lookup', 'Sum', daily),
        this.metric('AccountsExcluded', 'account-lookup', 'Sum', daily),
        this.metric('AccountsQueued', 'account-reader', 'Sum', daily),
        this.metric('AccountsSkipped', 'case-retrieval', 'Sum', daily),
        this.metric('AccountsSkippedNoRole', 'case-retrieval', 'Sum', daily),
        this.metric('AccountsSkippedNoSupportPlan', 'case-retrieval', 'Sum', daily),
      ], { view: cw.GraphWidgetView.BAR }),
      graph('Cases retrieved, processed and failed', [
        this.metric('CasesRetrieved', 'case-retrieval', 'Sum', daily),
        this.metric('CasesAlreadyProcessed', 'case-retrieval', 'Sum', daily),
        this.metric('CasesAnnotated', 'case-annotation', 'Sum', daily),
        this.metric('ExecutionsStarted', 'start-step-function', 'Sum', daily),
        this.metric('CasesProcessed', 'update-case-metadata', 'Sum', daily),
        this.metric('CasesFailed', 'handle-failure', 'Sum', daily),
        this.metric('CasesUnclassified', 'case-analysis', 'Sum', daily),
      ], { view: cw.GraphWidgetView.BAR }),
    );
    this.dashboard.addWidgets(
      graph('Bedrock latency (ms)', [
        this.metric('BedrockLatency', 'case-analysis', 'Average'),
        this.metric('BedrockLatency', 'case-analysis', 'p90'),
      ]),
      graph('Bedrock tokens and throttles', [
        this.metric('BedrockInputTokens', 'case-analysis', 'Sum'),
        this.metric('BedrockOutputTokens', 'case-analysis', 'Sum'),
      ], { right: [this.metric('BedrockThrottles', 'case-analysis', 'Sum'), this.metric('ClassificationRetries', 'case-analysis', 'Sum')] }),
    );
    this.dashboard.addWidgets(
      graph('Step Functions success rate (%)', [
        new cw.MathExpression({
          expression: 'IF(succeeded + failed > 0, 100 * succeeded / (succeeded + failed), 100)',
          usingMetrics: {
            succeeded: props.stateMachine.metricSucceeded({ period: Duration.hours(1), statistic: 'Sum' }),
            failed: props.stateMachine.metricFailed({ period: Duration.hours(1), statistic: 'Sum' }),
          },
          label: 'Success rate',
          period: Duration.hours(1),
        }),
      ], { leftYAxis: { min: 0, max: 100 } }),
      graph(
        'DLQ depth',
        props.deadLetterQueues.map(({ label, queue }) =>
          queue.metricApproximateNumberOfMessagesVisible({ period: FIVE_MINUTES, statistic: 'Maximum', label }),
        ),
      ),
    );
    this.dashboard.addWidgets(
      graph(
        'Lambda errors',
        props.functions.map((fn) => fn.function.metricErrors({ period: FIVE_MINUTES, statistic: 'Sum', label: fn.displayName })),
      ),
      graph('Cleanup', [
        this.metric('StaleCasesFound', 'case-cleanup', 'Sum', daily),
        this.metric('StaleCasesDeleted', 'case-cleanup', 'Sum', daily),
        this.metric('CleanupErrors', 'case-cleanup', 'Sum', daily),
      ], { view: cw.GraphWidgetView.BAR }),
    );
    if (config.enableMcp) {
      const api = { ApiName: this.names.mcpApi, Stage: 'v1' };
      const apiMetric = (metricName: string, statistic = 'Sum'): cw.Metric =>
        new cw.Metric({ namespace: 'AWS/ApiGateway', metricName, dimensionsMap: api, statistic, period: FIVE_MINUTES });
      this.dashboard.addWidgets(
        graph('MCP requests and errors', [apiMetric('Count'), apiMetric('4XXError'), apiMetric('5XXError')], {
          right: [apiMetric('Latency', 'p90')],
        }),
        graph('MCP auth failures and tool calls', [
          new cw.Metric({ namespace: this.namespace, metricName: 'McpAuthFailures', statistic: 'Sum', period: FIVE_MINUTES }),
          this.metric('McpToolCalls', 'mcp-server', 'Sum'),
          this.metric('McpToolErrors', 'mcp-server', 'Sum'),
          this.metric('McpSqlRejected', 'mcp-server', 'Sum'),
        ]),
      );
    }
    this.dashboard.addWidgets(new cw.AlarmStatusWidget({ title: 'Alarms', alarms: this.alarms, width: 24, height: 4 }));
  }

  /** A custom EMF metric published by Powertools with the `service` dimension. */
  metric(metricName: string, service: string, statistic = 'Sum', period = FIVE_MINUTES): cw.Metric {
    return new cw.Metric({ namespace: this.namespace, metricName, dimensionsMap: { service }, statistic, period });
  }

  private alarm(
    purpose: string,
    options: {
      metric: cw.IMetric;
      threshold: number;
      description: string;
      comparisonOperator?: cw.ComparisonOperator;
      evaluationPeriods?: number;
      datapointsToAlarm?: number;
      treatMissingData?: cw.TreatMissingData;
    },
  ): cw.Alarm {
    const alarm = new cw.Alarm(this, `${purpose}Alarm`, {
      alarmName: this.names.alarmName(purpose),
      alarmDescription: options.description,
      metric: options.metric,
      threshold: options.threshold,
      comparisonOperator: options.comparisonOperator ?? cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
      evaluationPeriods: options.evaluationPeriods ?? 1,
      datapointsToAlarm: options.datapointsToAlarm,
      treatMissingData: options.treatMissingData ?? cw.TreatMissingData.NOT_BREACHING,
    });
    alarm.addAlarmAction(new cwActions.SnsAction(this.topic));
    alarm.addOkAction(new cwActions.SnsAction(this.topic));
    this.alarms.push(alarm);
    return alarm;
  }
}
