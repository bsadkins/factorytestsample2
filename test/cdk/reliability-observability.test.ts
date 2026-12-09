import { TRANSIENT_BEDROCK_ERRORS } from '../../lib/constructs/case-analysis';
import {
  asArray,
  ENVIRONMENTS,
  Json,
  Located,
  parseJoinedJson,
  refId,
  renderString,
  resources,
  solutionFunctions,
} from './helpers';

const TASK_STATES = ['CaseSummary', 'RCAAnalysis', 'LifecycleAnalysis', 'UpdateCaseMetadata'];

describe.each(ENVIRONMENTS)('%s reliability and observability', (_env, make) => {
  const built = make();
  const { config, names, stacks } = built;
  const { core } = stacks;
  const queues = resources(core, 'AWS::SQS::Queue');
  const functions = resources(core, 'AWS::Lambda::Function');
  const mappings = Object.values(resources(core, 'AWS::Lambda::EventSourceMapping'));
  const fnByName = (name: string): Located => solutionFunctions(built).find((f) => f.resource.Properties.FunctionName === names.functionName(name))!;

  /** Queues used as a dead-letter target by a redrive policy, a schedule or an EventBridge rule. */
  const deadLetterQueueIds = new Set<string>([
    ...Object.values(queues).flatMap((q) => asArray(refId(q.Properties.RedrivePolicy?.deadLetterTargetArn))),
    ...Object.values(resources(core, 'AWS::Scheduler::Schedule')).flatMap((s) => asArray(refId(s.Properties.Target.DeadLetterConfig?.Arn))),
    ...Object.values(resources(core, 'AWS::Events::Rule')).flatMap((r) =>
      (r.Properties.Targets as Json[]).flatMap((t) => asArray(refId(t.DeadLetterConfig?.Arn))),
    ),
  ]);

  describe('SQS stages', () => {
    test('three queues feed Lambda: active accounts, annotation and summary', () => {
      const pairs = mappings.map((m) => [queues[refId(m.Properties.EventSourceArn)!].Properties.QueueName, functions[refId(m.Properties.FunctionName)!].Properties.FunctionName]);
      expect(pairs.sort()).toEqual(
        [
          [names.queueName('ActiveAccounts'), names.functionName('CaseRetrieval')],
          [names.queueName('Annotation'), names.functionName('CaseAnnotation')],
          [names.queueName('Summary'), names.functionName('StartStepFunction')],
        ].sort(),
      );
    });

    describe.each(mappings.map((m) => [queues[refId(m.Properties.EventSourceArn)!].Properties.QueueName as string, m] as const))(
      '%s',
      (_queueName, mapping) => {
        const queue = queues[refId(mapping.Properties.EventSourceArn)!];
        const consumer = functions[refId(mapping.Properties.FunctionName)!];

        test('has a DLQ with the configured maxReceiveCount', () => {
          const dlqId = refId(queue.Properties.RedrivePolicy.deadLetterTargetArn)!;
          expect(queue.Properties.RedrivePolicy).toEqual({
            deadLetterTargetArn: { 'Fn::GetAtt': [dlqId, 'Arn'] },
            maxReceiveCount: config.dlqMaxReceiveCount,
          });
          expect(queues[dlqId].Properties.MessageRetentionPeriod).toBe(14 * 24 * 3600);
        });

        test('visibility timeout is at least 6x the consumer timeout', () => {
          expect(consumer.Properties.Timeout).toBeGreaterThan(0);
          expect(queue.Properties.VisibilityTimeout).toBeGreaterThanOrEqual(6 * consumer.Properties.Timeout);
        });

        test('the consumer reports batch item failures', () => {
          expect(mapping.Properties.FunctionResponseTypes).toEqual(['ReportBatchItemFailures']);
        });

        test('the consumer is idempotent through the DynamoDB idempotency table', () => {
          const [tableId] = Object.keys(resources(core, 'AWS::DynamoDB::Table'));
          expect(consumer.Properties.Environment.Variables.IDEMPOTENCY_TABLE).toEqual({ Ref: tableId });
        });
      },
    );

    test('every queue either has a DLQ or is a DLQ', () => {
      for (const [id, queue] of Object.entries(queues)) {
        const isDlq = deadLetterQueueIds.has(id);
        expect([id, isDlq || queue.Properties.RedrivePolicy !== undefined]).toEqual([id, true]);
        if (isDlq) expect([id, queue.Properties.RedrivePolicy]).toEqual([id, undefined]);
      }
      expect(deadLetterQueueIds.size).toBe(4);
    });

    test('the summary DLQ receives failed cases from HandleFailure for redrive', () => {
      const summary = Object.values(queues).find((q) => q.Properties.QueueName === names.queueName('Summary'))!;
      const dlqId = refId(summary.Properties.RedrivePolicy.deadLetterTargetArn);
      expect(refId(fnByName('HandleFailure').resource.Properties.Environment.Variables.FAILED_CASES_QUEUE_URL)).toBe(dlqId);
    });
  });

  describe('concurrency', () => {
    test.each(['CaseSummary', 'RCAAnalysis', 'LifecycleAnalysis'])('%s reserved concurrency is bedrockMaxConcurrency', (name) => {
      expect(fnByName(name).resource.Properties.ReservedConcurrentExecutions).toBe(config.bedrockMaxConcurrency);
    });

    test('the Start Step Function trigger has a maximum concurrency', () => {
      const startId = fnByName('StartStepFunction').id;
      const mapping = mappings.find((m) => refId(m.Properties.FunctionName) === startId)!;
      expect(mapping.Properties.ScalingConfig).toEqual({ MaximumConcurrency: Math.max(2, config.bedrockMaxConcurrency) });
    });
  });

  describe('state machine', () => {
    const [[smId, stateMachine]] = Object.entries(resources(core, 'AWS::StepFunctions::StateMachine'));
    const definition = parseJoinedJson(stateMachine.Properties.DefinitionString);
    const states = definition.States as Record<string, Json>;

    test('is a STANDARD workflow named CaseAnalysis-<id> with logging ALL, tracing and KMS encryption', () => {
      expect(stateMachine.Properties).toMatchObject({
        StateMachineName: names.stateMachine,
        StateMachineType: 'STANDARD',
        TracingConfiguration: { Enabled: true },
        LoggingConfiguration: { Level: 'ALL', IncludeExecutionData: false },
        EncryptionConfiguration: { Type: 'CUSTOMER_MANAGED_KMS_KEY' },
      });
      const logGroupId = refId(stateMachine.Properties.LoggingConfiguration.Destinations[0].CloudWatchLogsLogGroup.LogGroupArn)!;
      expect(resources(core, 'AWS::Logs::LogGroup')[logGroupId]).toBeDefined();
    });

    test('runs CaseSummary, RCAAnalysis, LifecycleAnalysis and UpdateCaseMetadata in order', () => {
      expect(definition.StartAt).toBe('CaseSummary');
      const order: string[] = [];
      for (let name: string | undefined = definition.StartAt; name && states[name].Type === 'Task'; name = states[name].Next) order.push(name);
      expect(order).toEqual(TASK_STATES);
      expect(states[states.UpdateCaseMetadata.Next].Type).toBe('Succeed');
    });

    test.each(TASK_STATES)('%s retries Bedrock throttling and unavailability with backoff, and catches into HandleFailure', (name) => {
      const state = states[name];
      const transient = (state.Retry as Json[]).find((r) => r.ErrorEquals.includes('ThrottlingException'));
      expect(transient).toBeDefined();
      expect(transient.ErrorEquals).toEqual(expect.arrayContaining(['ThrottlingException', 'ServiceUnavailableException']));
      expect(transient.BackoffRate).toBeGreaterThan(1);
      expect(transient.MaxAttempts).toBeGreaterThanOrEqual(3);
      expect(state.Catch).toEqual([expect.objectContaining({ ErrorEquals: ['States.ALL'], Next: 'HandleFailure' })]);
      expect(state.TimeoutSeconds).toBeGreaterThan(0);
    });

    test('retries cover the errors the Python helpers raise', () => {
      expect(TRANSIENT_BEDROCK_ERRORS).toEqual(expect.arrayContaining(['ThrottlingException', 'ServiceUnavailableException']));
    });

    test('HandleFailure invokes the failure handler with retries, then fails the execution', () => {
      const handler = states.HandleFailure;
      expect(handler.Type).toBe('Task');
      expect(handler.Retry).toContainEqual(expect.objectContaining({ ErrorEquals: ['States.ALL'] }));
      expect(states[handler.Next].Type).toBe('Fail');
      expect(refId(handler.Parameters?.FunctionName ?? handler.Resource)).toBe(fnByName('HandleFailure').id);
    });

    test('the Start Step Function function may only start executions of this state machine', () => {
      expect(refId(fnByName('StartStepFunction').resource.Properties.Environment.Variables.STATE_MACHINE_ARN)).toBe(smId);
    });
  });

  describe('alarms', () => {
    const alarms = Object.values(resources(core, 'AWS::CloudWatch::Alarm'));
    const [topicId] = Object.keys(resources(core, 'AWS::SNS::Topic'));
    const byName = (purpose: string): Json => {
      const alarm = alarms.find((a) => a.Properties.AlarmName === names.alarmName(purpose));
      if (!alarm) throw new Error(`alarm ${names.alarmName(purpose)} not found`);
      return alarm.Properties;
    };

    test('every alarm notifies the SNS topic', () => {
      expect(alarms.length).toBeGreaterThan(0);
      for (const alarm of alarms) {
        expect([alarm.Properties.AlarmName, alarm.Properties.AlarmActions]).toEqual([alarm.Properties.AlarmName, [{ Ref: topicId }]]);
      }
    });

    test('every core Lambda function has an errors alarm', () => {
      for (const fn of solutionFunctions(built).filter((f) => f.stack === core)) {
        const alarm = alarms.find(
          (a) => a.Properties.MetricName === 'Errors' && a.Properties.Dimensions?.[0]?.Value?.Ref === fn.id,
        );
        expect([fn.resource.Properties.FunctionName, alarm?.Properties]).toEqual([
          fn.resource.Properties.FunctionName,
          expect.objectContaining({ Namespace: 'AWS/Lambda', Threshold: 0, ComparisonOperator: 'GreaterThanThreshold' }),
        ]);
      }
    });

    test('the MCP server function has an errors alarm', () => {
      expect(byName('McpServerErrors')).toMatchObject({
        Namespace: 'AWS/Lambda',
        MetricName: 'Errors',
        Dimensions: [{ Name: 'FunctionName', Value: names.functionName('McpServer') }],
      });
    });

    test('Step Functions failures, timeouts and aborts alarm', () => {
      const metrics = byName('StateMachineFailures').Metrics as Json[];
      const metricNames = metrics.filter((m) => m.MetricStat).map((m) => m.MetricStat.Metric.MetricName);
      expect(metricNames.sort()).toEqual(['ExecutionsAborted', 'ExecutionsFailed', 'ExecutionsTimedOut']);
      for (const m of metrics.filter((x) => x.MetricStat)) {
        expect(refId(m.MetricStat.Metric.Dimensions[0].Value)).toBe(Object.keys(resources(core, 'AWS::StepFunctions::StateMachine'))[0]);
      }
    });

    test('every DLQ alarms when it holds any message', () => {
      for (const dlqId of deadLetterQueueIds) {
        const alarm = alarms.find((a) => a.Properties.Dimensions?.[0]?.Value?.['Fn::GetAtt']?.[0] === dlqId);
        expect([dlqId, alarm?.Properties]).toEqual([
          dlqId,
          expect.objectContaining({
            Namespace: 'AWS/SQS',
            MetricName: 'ApproximateNumberOfMessagesVisible',
            Threshold: 0,
            ComparisonOperator: 'GreaterThanThreshold',
          }),
        ]);
      }
    });

    test('cleanup errors alarm', () => {
      expect(byName('CleanupErrors')).toMatchObject({
        Namespace: names.metricNamespace,
        MetricName: 'CleanupErrors',
        Dimensions: [{ Name: 'service', Value: 'case-cleanup' }],
        Threshold: 0,
        ComparisonOperator: 'GreaterThanThreshold',
      });
    });

    test('a missing daily-run heartbeat alarms (missing data is breaching)', () => {
      expect(byName('DailyRunMissing')).toMatchObject({
        Namespace: names.metricNamespace,
        MetricName: 'DailyRunHeartbeat',
        ComparisonOperator: 'LessThanThreshold',
        Threshold: 1,
        TreatMissingData: 'breaching',
      });
    });

    test('MCP auth failures alarm on the metric the MCP access-log filter publishes', () => {
      expect(byName('McpAuthFailures')).toMatchObject({
        Namespace: names.metricNamespace,
        MetricName: 'McpAuthFailures',
        Threshold: config.mcpAuthFailureAlarmThreshold - 1,
        ComparisonOperator: 'GreaterThanThreshold',
      });
      const filters = Object.values(resources(stacks.mcp!, 'AWS::Logs::MetricFilter'));
      expect(filters.map((f) => f.Properties.MetricTransformations)).toEqual([
        [expect.objectContaining({ MetricName: 'McpAuthFailures', MetricNamespace: names.metricNamespace, MetricValue: '1' })],
      ]);
      const accessLogs = resources(stacks.mcp!, 'AWS::Logs::LogGroup')[refId(filters[0].Properties.LogGroupName)!];
      expect(accessLogs.Properties.LogGroupName).toBe(`/aws/apigateway/${names.mcpApi}/access`);
    });

    test('MCP 5xx responses alarm on the MCP API stage', () => {
      expect(byName('Mcp5xxErrors')).toMatchObject({
        Namespace: 'AWS/ApiGateway',
        MetricName: '5XXError',
        Threshold: 0,
        ComparisonOperator: 'GreaterThanThreshold',
      });
      expect(byName('Mcp5xxErrors').Dimensions).toEqual(
        expect.arrayContaining([
          { Name: 'ApiName', Value: names.mcpApi },
          { Name: 'Stage', Value: 'v1' },
        ]),
      );
    });
  });

  describe('dashboard', () => {
    test('covers accounts, cases, Bedrock, Step Functions, DLQs and MCP', () => {
      const dashboards = Object.values(resources(core, 'AWS::CloudWatch::Dashboard'));
      expect(dashboards).toHaveLength(1);
      expect(dashboards[0].Properties.DashboardName).toBe(names.dashboard);
      const body = renderString(dashboards[0].Properties.DashboardBody);
      for (const title of [
        'Accounts discovered and skipped',
        'Cases retrieved, processed and failed',
        'Bedrock latency',
        'Bedrock tokens and throttles',
        'Step Functions success rate',
        'DLQ depth',
        'MCP requests and errors',
        'MCP auth failures',
      ]) {
        expect(body).toContain(title);
      }
      for (const metric of ['AccountsSkipped', 'CasesRetrieved', 'CasesProcessed', 'CasesFailed', 'BedrockLatency', 'BedrockThrottles', 'BedrockInputTokens']) {
        expect(body).toContain(`"${metric}"`);
      }
    });
  });

  describe('schedules', () => {
    test('account lookup and cleanup run on the configured UTC schedules, with a DLQ and retries', () => {
      const schedules = Object.values(resources(core, 'AWS::Scheduler::Schedule'));
      const byName = (name: string): Json => schedules.find((s) => s.Properties.Name === name)!.Properties;
      for (const [name, expression, target] of [
        [`CaseInsights-AccountLookup-${config.uniqueId}`, config.schedules.accountLookup, 'AccountLookup'],
        [`CaseInsights-CaseCleanup-${config.uniqueId}`, config.schedules.cleanup, 'CaseCleanup'],
      ]) {
        const schedule = byName(name);
        expect(schedule).toMatchObject({ ScheduleExpression: expression, ScheduleExpressionTimezone: 'Etc/UTC', State: 'ENABLED' });
        expect(refId(schedule.Target.Arn)).toBe(fnByName(target).id);
        expect(schedule.Target.DeadLetterConfig.Arn).toBeDefined();
        expect(schedule.Target.RetryPolicy.MaximumRetryAttempts).toBeGreaterThan(0);
      }
    });
  });
});
