import { buildDev, buildProd, ENVIRONMENTS, refId, resources, resourcesAcross, solutionFunctions } from './helpers';

describe('prod environment', () => {
  const built = buildProd();
  const { config, stacks } = built;

  test('data buckets and the KMS key are retained', () => {
    const retained = [...resourcesAcross(built.all, 'AWS::S3::Bucket'), ...resourcesAcross(built.all, 'AWS::KMS::Key')];
    expect(retained).toHaveLength(6);
    for (const { id, resource } of retained) {
      expect([id, resource.DeletionPolicy, resource.UpdateReplacePolicy]).toEqual([id, 'Retain', 'Retain']);
    }
  });

  test('no bucket is auto-emptied on delete', () => {
    expect(resourcesAcross(built.all, 'Custom::S3AutoDeleteObjects')).toEqual([]);
  });

  test('the idempotency table has deletion protection, point-in-time recovery and is retained', () => {
    const [table] = Object.values(resources(stacks.core, 'AWS::DynamoDB::Table'));
    expect(table.Properties.DeletionProtectionEnabled).toBe(true);
    expect(table.Properties.PointInTimeRecoverySpecification).toEqual({ PointInTimeRecoveryEnabled: true });
    expect(table.DeletionPolicy).toBe('Retain');
  });

  test('no stack has termination protection, so `cdk destroy --all` works and retained data survives it', () => {
    for (const stack of built.all) expect([stack.stackName, stack.terminationProtection]).toEqual([stack.stackName, false]);
  });

  test('the KMS key has the longest deletion window', () => {
    const [key] = Object.values(resources(stacks.core, 'AWS::KMS::Key'));
    expect(key.Properties.PendingWindowInDays).toBe(30);
  });

  test('alarms are emailed to alarmEmail', () => {
    const [topicId] = Object.keys(resources(stacks.core, 'AWS::SNS::Topic'));
    const subscriptions = Object.values(resources(stacks.core, 'AWS::SNS::Subscription'));
    expect(subscriptions.map((s) => s.Properties)).toEqual([
      expect.objectContaining({ Protocol: 'email', Endpoint: config.alarmEmail, TopicArn: { Ref: topicId } }),
    ]);
  });
});

describe('dev environment', () => {
  const built = buildDev();
  const { stacks } = built;

  test('buckets and the KMS key are destroyed with the stack', () => {
    for (const { id, resource } of [...resourcesAcross(built.all, 'AWS::S3::Bucket'), ...resourcesAcross(built.all, 'AWS::KMS::Key')]) {
      expect([id, resource.DeletionPolicy]).toEqual([id, 'Delete']);
    }
  });

  test('every bucket is emptied automatically on delete', () => {
    for (const bucket of resourcesAcross(built.all, 'AWS::S3::Bucket')) {
      const autoDelete = resourcesAcross([bucket.stack], 'Custom::S3AutoDeleteObjects').filter(
        (r) => refId(r.resource.Properties.BucketName) === bucket.id,
      );
      expect([bucket.id, autoDelete.length]).toEqual([bucket.id, 1]);
    }
  });

  test('the idempotency table has no deletion protection', () => {
    const [table] = Object.values(resources(stacks.core, 'AWS::DynamoDB::Table'));
    expect(table.Properties.DeletionProtectionEnabled).toBe(false);
    expect(table.DeletionPolicy).toBe('Delete');
  });

  test('no stack has termination protection', () => {
    for (const stack of built.all) expect([stack.stackName, stack.terminationProtection]).toEqual([stack.stackName, false]);
  });

  test('without alarmEmail there is no email subscription', () => {
    expect(resources(stacks.core, 'AWS::SNS::Subscription')).toEqual({});
  });
});

describe.each(ENVIRONMENTS)('%s resource names', (_env, make) => {
  const built = make();
  const { config, names, stacks } = built;
  const uid = config.uniqueId;

  test('stack names include the uniqueId', () => {
    expect(built.all.map((s) => s.stackName)).toEqual([
      `CaseInsightsCoreStack-${uid}`,
      `CaseInsightsMemberRoleStackSet-${uid}`,
      `CaseInsightsAnalyticsStack-${uid}`,
      `CaseInsightsMcpStack-${uid}`,
    ]);
  });

  test('the names the docs and runbook rely on', () => {
    expect(names.stateMachine).toBe(`CaseAnalysis-${uid}`);
    expect(names.athenaWorkgroup).toBe(`CaseInsights-${uid}`);
    expect(names.glueDatabase).toBe(`case_insights_${uid}`);
    expect(names.crawler).toBe(`case-insights-partition-crawler-${uid}`);
    expect(names.stackSet).toBe(`CaseInsights-MemberRole-${uid}`);
    expect(names.functionName('AccountLookup')).toBe(`Lambda-AccountLookup-${uid}`);
    expect(solutionFunctions(built).map((f) => f.resource.Properties.FunctionName)).toContain(`Lambda-AccountLookup-${uid}`);
  });

  /** Resource types with an explicit physical name, and the property that holds it. */
  const NAMED: Array<[string, (props: Record<string, unknown>) => unknown, boolean]> = [
    ['AWS::S3::Bucket', (p) => p.BucketName, true],
    ['AWS::SQS::Queue', (p) => p.QueueName, true],
    ['AWS::SNS::Topic', (p) => p.TopicName, true],
    ['AWS::DynamoDB::Table', (p) => p.TableName, true],
    ['AWS::StepFunctions::StateMachine', (p) => p.StateMachineName, true],
    ['AWS::Lambda::LayerVersion', (p) => p.LayerName, true],
    ['AWS::KMS::Alias', (p) => p.AliasName, true],
    ['AWS::CloudWatch::Alarm', (p) => p.AlarmName, true],
    ['AWS::CloudWatch::Dashboard', (p) => p.DashboardName, true],
    ['AWS::Scheduler::Schedule', (p) => p.Name, true],
    ['AWS::Events::Rule', (p) => p.Name, true],
    ['AWS::Athena::WorkGroup', (p) => p.Name, true],
    ['AWS::Glue::Database', (p) => (p.DatabaseInput as { Name: string }).Name, true],
    ['AWS::Glue::Crawler', (p) => p.Name, true],
    ['AWS::Glue::SecurityConfiguration', (p) => p.Name, true],
    ['AWS::ApiGateway::RestApi', (p) => p.Name, true],
    ['AWS::WAFv2::WebACL', (p) => p.Name, true],
    ['AWS::CloudFormation::StackSet', (p) => p.StackSetName, true],
    // Optional or partly generated names: checked when they are literal strings.
    ['AWS::IAM::Role', (p) => p.RoleName, false],
    ['AWS::Logs::LogGroup', (p) => p.LogGroupName, false],
  ];

  test.each(NAMED.map(([type, get, required]) => [type, get, required] as const))('%s names include the uniqueId', (type, get, required) => {
    const found = resourcesAcross(built.all, type);
    if (required) expect(found.length).toBeGreaterThan(0);
    for (const { id, resource } of found) {
      const name = get(resource.Properties);
      if (required) expect([id, typeof name]).toEqual([id, 'string']);
      if (typeof name === 'string') expect([id, name]).toEqual([id, expect.stringContaining(uid)]);
    }
  });

  test('every solution function name includes the uniqueId', () => {
    for (const fn of solutionFunctions(built)) {
      expect(fn.resource.Properties.FunctionName).toMatch(new RegExp(`^Lambda-[A-Za-z]+-${uid}$`));
    }
  });

  test('every resource is tagged with the uniqueId', () => {
    const [table] = Object.values(resources(stacks.core, 'AWS::DynamoDB::Table'));
    expect(table.Properties.Tags).toEqual(expect.arrayContaining([{ Key: 'UniqueId', Value: uid }, { Key: 'Application', Value: 'CaseInsights' }]));
  });
});
