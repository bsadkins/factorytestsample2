import { Match } from 'aws-cdk-lib/assertions';
import { APPROVED_MODELS, ApprovedModelId } from '../../lib/config';
import { MEMBER_ROLE_ACTIONS } from '../../lib/constructs/member-role-template';
import {
  asArray,
  ENVIRONMENTS,
  Json,
  parseJoinedJson,
  refId,
  renderString,
  resolveRef,
  resources,
  resourcesAcross,
  roleStatements,
  solutionFunctions,
  templateOf,
  usesSolutionKey,
} from './helpers';

const CORE_FUNCTIONS = [
  'AccountLookup',
  'AccountReader',
  'CaseRetrieval',
  'CaseAnnotation',
  'CaseCleanup',
  'StartStepFunction',
  'CaseSummary',
  'RCAAnalysis',
  'LifecycleAnalysis',
  'UpdateCaseMetadata',
  'HandleFailure',
];
const BEDROCK_FUNCTIONS = ['CaseSummary', 'RCAAnalysis', 'LifecycleAnalysis', 'McpServer'];

/** Logical ID of the role whose RoleName is `name`. */
function roleIdByName(stack: Parameters<typeof resources>[0], name: string): string {
  const match = Object.entries(resources(stack, 'AWS::IAM::Role')).find(([, r]) => r.Properties.RoleName === name);
  if (!match) throw new Error(`role ${name} not found in ${stack.stackName}`);
  return match[0];
}

describe.each(ENVIRONMENTS)('%s security', (_env, make) => {
  const built = make();
  const { config, names, stacks } = built;
  const { core } = stacks;
  const mcp = stacks.mcp!;
  const analytics = stacks.analytics!;

  describe('KMS', () => {
    test('one customer-managed key, in the core stack, with rotation on', () => {
      const keys = resourcesAcross(built.all, 'AWS::KMS::Key');
      expect(keys).toHaveLength(1);
      expect(keys[0].stack).toBe(core);
      expect(keys[0].resource.Properties.EnableKeyRotation).toBe(true);
    });
  });

  describe('S3', () => {
    const buckets = resourcesAcross(built.all, 'AWS::S3::Bucket');
    const accessLogsName = names.bucketName('accesslogs');
    const accessLogs = buckets.find((b) => b.resource.Properties.BucketName === accessLogsName)!;

    test('the solution creates exactly the expected buckets', () => {
      expect(buckets.map((b) => b.resource.Properties.BucketName).sort()).toEqual(
        ['accesslogs', 'acctlist', 'raw', 'processed', 'athena'].map((p) => names.bucketName(p)).sort(),
      );
      expect(accessLogs.stack).toBe(core);
    });

    describe.each(buckets.map((b) => [b.resource.Properties.BucketName as string, b] as const))('%s', (bucketName, bucket) => {
      const props = bucket.resource.Properties;
      const isAccessLogs = bucketName === accessLogsName;

      test('blocks all public access', () => {
        expect(props.PublicAccessBlockConfiguration).toEqual({
          BlockPublicAcls: true,
          BlockPublicPolicy: true,
          IgnorePublicAcls: true,
          RestrictPublicBuckets: true,
        });
      });

      test('is versioned', () => {
        expect(props.VersioningConfiguration).toEqual({ Status: 'Enabled' });
      });

      test('has a bucket policy that denies non-TLS requests', () => {
        const policies = Object.values(resources(bucket.stack, 'AWS::S3::BucketPolicy')).filter(
          (p) => refId(p.Properties.Bucket) === bucket.id,
        );
        expect(policies).toHaveLength(1);
        expect(policies[0].Properties.PolicyDocument.Statement).toContainEqual(
          expect.objectContaining({
            Effect: 'Deny',
            Action: 's3:*',
            Principal: { AWS: '*' },
            Condition: { Bool: { 'aws:SecureTransport': 'false' } },
          }),
        );
      });

      if (isAccessLogs) {
        test('uses SSE-S3, because S3 server access logging cannot deliver to SSE-KMS buckets', () => {
          expect(props.BucketEncryption.ServerSideEncryptionConfiguration).toEqual([
            { ServerSideEncryptionByDefault: { SSEAlgorithm: 'AES256' } },
          ]);
        });

        test('does not log to itself', () => {
          expect(props.LoggingConfiguration).toBeUndefined();
        });

        test('accepts log delivery only from this account', () => {
          const policy = Object.values(resources(core, 'AWS::S3::BucketPolicy')).find((p) => refId(p.Properties.Bucket) === bucket.id)!;
          const delivery = (policy.Properties.PolicyDocument.Statement as Json[]).filter(
            (s) => s.Effect === 'Allow' && s.Principal?.Service === 'logging.s3.amazonaws.com',
          );
          expect(delivery.length).toBeGreaterThan(0);
          for (const statement of delivery) {
            expect(statement.Action).toBe('s3:PutObject');
            expect([config.managementAccountId, '${AWS::AccountId}']).toContain(
              renderString(statement.Condition.StringEquals['aws:SourceAccount']),
            );
          }
        });
      } else {
        test('is encrypted with the customer-managed KMS key', () => {
          const [rule] = props.BucketEncryption.ServerSideEncryptionConfiguration;
          expect(rule.ServerSideEncryptionByDefault.SSEAlgorithm).toBe('aws:kms');
          expect(usesSolutionKey(built, bucket.stack, rule.ServerSideEncryptionByDefault.KMSMasterKeyID)).toBe(true);
        });

        test('sends server access logs to the access-logs bucket', () => {
          expect(props.LoggingConfiguration.LogFilePrefix).toMatch(/^[a-z]+\/$/);
          expect(resolveRef(built, bucket.stack, props.LoggingConfiguration.DestinationBucketName)).toEqual({
            stack: core,
            id: accessLogs.id,
          });
        });
      }

      test('has lifecycle rules', () => {
        expect(props.LifecycleConfiguration.Rules.length).toBeGreaterThan(0);
        for (const rule of props.LifecycleConfiguration.Rules) expect(rule.Status).toBe('Enabled');
      });
    });

    test('raw data expires after rawRetentionDays and processed data moves to Infrequent Access', () => {
      const byName = (purpose: string): Json =>
        buckets.find((b) => b.resource.Properties.BucketName === names.bucketName(purpose))!.resource.Properties.LifecycleConfiguration.Rules;
      expect(byName('raw')).toContainEqual(expect.objectContaining({ ExpirationInDays: config.rawRetentionDays }));
      expect(byName('processed')).toContainEqual(
        expect.objectContaining({
          Transitions: [{ StorageClass: 'STANDARD_IA', TransitionInDays: config.processedIaTransitionDays }],
        }),
      );
    });
  });

  describe('SQS and SNS', () => {
    const queues = resourcesAcross(built.all, 'AWS::SQS::Queue');

    test('every queue is KMS-encrypted with the solution key and denies non-TLS access', () => {
      expect(queues.length).toBeGreaterThan(0);
      const policies = resourcesAcross(built.all, 'AWS::SQS::QueuePolicy');
      for (const queue of queues) {
        expect([queue.id, usesSolutionKey(built, queue.stack, queue.resource.Properties.KmsMasterKeyId)]).toEqual([queue.id, true]);
        const policy = policies.find((p) => p.resource.Properties.Queues.some((q: unknown) => refId(q) === queue.id));
        expect(policy?.resource.Properties.PolicyDocument.Statement).toContainEqual(
          expect.objectContaining({ Effect: 'Deny', Condition: { Bool: { 'aws:SecureTransport': 'false' } } }),
        );
      }
    });

    test('the alarm topic is KMS-encrypted and denies non-TLS publishing', () => {
      const topics = resourcesAcross(built.all, 'AWS::SNS::Topic');
      expect(topics).toHaveLength(1);
      expect(usesSolutionKey(built, topics[0].stack, topics[0].resource.Properties.KmsMasterKeyId)).toBe(true);
      templateOf(core).hasResourceProperties('AWS::SNS::TopicPolicy', {
        Topics: [{ Ref: topics[0].id }],
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({ Effect: 'Deny', Condition: { Bool: { 'aws:SecureTransport': 'false' } } }),
          ]),
        },
      });
    });
  });

  describe('CloudWatch Logs', () => {
    test('every log group has the configured retention and is encrypted with the solution key', () => {
      const logGroups = resourcesAcross(built.all, 'AWS::Logs::LogGroup');
      expect(logGroups.length).toBeGreaterThanOrEqual(CORE_FUNCTIONS.length + 1);
      for (const { stack, id, resource } of logGroups) {
        expect([id, resource.Properties.RetentionInDays]).toEqual([id, config.logRetentionDays]);
        expect([id, usesSolutionKey(built, stack, resource.Properties.KmsKeyId)]).toEqual([id, true]);
      }
    });
  });

  describe('Lambda', () => {
    const functions = solutionFunctions(built);

    test('the solution functions are exactly the expected set', () => {
      expect(functions.map((f) => f.resource.Properties.FunctionName).sort()).toEqual(
        [...CORE_FUNCTIONS, 'McpServer'].map((n) => names.functionName(n)).sort(),
      );
    });

    test('the only other function is the CDK-managed S3 auto-delete provider, and only in dev', () => {
      const others = resourcesAcross(built.all, 'AWS::Lambda::Function').filter(
        (f) => !functions.some((s) => s.stack === f.stack && s.id === f.id),
      );
      for (const other of others) expect(other.id).toMatch(/^CustomS3AutoDeleteObjectsCustomResourceProvider/);
      expect(others.length > 0).toBe(config.environment === 'dev');
    });

    describe.each(functions.map((f) => [f.resource.Properties.FunctionName as string, f] as const))('%s', (functionName, fn) => {
      const props = fn.resource.Properties;

      test('runs Python 3.12 with active X-Ray tracing', () => {
        expect(props.Runtime).toBe('python3.12');
        expect(props.TracingConfig).toEqual({ Mode: 'Active' });
      });

      test('has its own role, assumable only by Lambda', () => {
        const roleId = refId(props.Role)!;
        const sharing = functions.filter((other) => other !== fn && other.stack === fn.stack && refId(other.resource.Properties.Role) === roleId);
        expect(sharing).toEqual([]);
        const role = resources(fn.stack, 'AWS::IAM::Role')[roleId];
        expect(role.Properties.AssumeRolePolicyDocument.Statement).toEqual([
          { Action: 'sts:AssumeRole', Effect: 'Allow', Principal: { Service: 'lambda.amazonaws.com' } },
        ]);
        expect(role.Properties.ManagedPolicyArns).toBeUndefined();
      });

      test('logs to its own log group', () => {
        const logGroup = resources(fn.stack, 'AWS::Logs::LogGroup')[refId(props.LoggingConfig.LogGroup)!];
        expect(logGroup.Properties.LogGroupName).toBe(`/aws/lambda/${functionName}`);
      });

      test('encrypts its environment with the solution key and holds no secrets', () => {
        expect(usesSolutionKey(built, fn.stack, props.KmsKeyArn)).toBe(true);
        const variables = props.Environment.Variables as Record<string, unknown>;
        expect(Object.keys(variables).filter((v) => /SECRET|PASSWORD|PASSWD|_TOKEN$|CREDENTIAL|ACCESS_KEY|API_KEY|PRIVATE_KEY/i.test(v))).toEqual([]);
        expect(Object.values(variables).filter((v) => /\b(AKIA|ASIA)[0-9A-Z]{16}\b/.test(JSON.stringify(v)))).toEqual([]);
      });
    });

    test('no role grants a whole-service or global wildcard action', () => {
      for (const stack of built.all) {
        for (const roleId of Object.keys(resources(stack, 'AWS::IAM::Role'))) {
          for (const statement of roleStatements(stack, roleId).filter((s) => s.Effect === 'Allow')) {
            const wildcards = asArray<string>(statement.Action).filter((a) => a === '*' || a.endsWith(':*'));
            expect([roleId, wildcards]).toEqual([roleId, []]);
          }
        }
      }
    });
  });

  describe('Bedrock IAM', () => {
    const approvedIds = Object.keys(APPROVED_MODELS) as ApprovedModelId[];
    const model = APPROVED_MODELS[config.bedrockModelId];
    const profile = (id: string): string => `arn:\${AWS::Partition}:bedrock:\${AWS::Region}:\${AWS::AccountId}:inference-profile/${id}`;
    const bedrockRoles = BEDROCK_FUNCTIONS.map((name) => {
      const stack = name === 'McpServer' ? mcp : core;
      return { name, stack, id: roleIdByName(stack, names.roleName(name)) };
    });

    test('only the three analysis functions and the MCP server can call Bedrock', () => {
      const withBedrock = built.all.flatMap((stack) =>
        Object.keys(resources(stack, 'AWS::IAM::Role')).filter((roleId) =>
          roleStatements(stack, roleId).some((s) => s.Effect === 'Allow' && asArray<string>(s.Action).some((a) => a.startsWith('bedrock:'))),
        ),
      );
      expect(withBedrock.sort()).toEqual(bedrockRoles.map((r) => r.id).sort());
    });

    describe.each(bedrockRoles.map((r) => [r.name, r] as const))('%s role', (_name, role) => {
      const statements = roleStatements(role.stack, role.id);

      test('may invoke only the configured model through its global inference profile', () => {
        const allows = statements.filter((s) => s.Effect === 'Allow' && asArray<string>(s.Action).some((a) => a.startsWith('bedrock:')));
        expect(allows.flatMap((s) => asArray<string>(s.Action))).toEqual(['bedrock:InvokeModel', 'bedrock:InvokeModel', 'bedrock:InvokeModel']);
        expect(allows.flatMap((s) => asArray(s.Resource).map(renderString)).sort()).toEqual(
          [
            profile(config.bedrockModelId),
            `arn:\${AWS::Partition}:bedrock:\${AWS::Region}::foundation-model/${model.foundationModelId}`,
            `arn:\${AWS::Partition}:bedrock:::foundation-model/${model.foundationModelId}`,
          ].sort(),
        );
        for (const allow of allows.filter((s) => renderString(s.Resource).includes('foundation-model'))) {
          expect(renderString(allow.Condition.StringEquals['bedrock:InferenceProfileArn'])).toBe(profile(config.bedrockModelId));
        }
      });

      test('explicitly denies every model that is not approved', () => {
        const deny = statements.find((s) => s.Effect === 'Deny' && asArray<string>(s.Action).includes('bedrock:InvokeModel'));
        expect(deny).toBeDefined();
        expect(asArray<string>(deny.Action).sort()).toEqual(
          ['bedrock:Converse', 'bedrock:ConverseStream', 'bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'].sort(),
        );
        expect(deny.Resource).toBeUndefined();
        expect(asArray(deny.NotResource).map(renderString).sort()).toEqual(
          approvedIds
            .flatMap((id) => [
              profile(id),
              `arn:\${AWS::Partition}:bedrock:*::foundation-model/${APPROVED_MODELS[id].foundationModelId}`,
              `arn:\${AWS::Partition}:bedrock:::foundation-model/${APPROVED_MODELS[id].foundationModelId}`,
            ])
            .sort(),
        );
      });

      test('may subscribe to approved model products only, and is denied any other subscription', () => {
        const productIds = approvedIds.map((id) => APPROVED_MODELS[id].marketplaceProductId).sort();
        const allow = statements.find((s) => s.Effect === 'Allow' && asArray<string>(s.Action).includes('aws-marketplace:Subscribe'));
        expect(asArray<string>(allow.Action).sort()).toEqual(['aws-marketplace:Subscribe', 'aws-marketplace:ViewSubscriptions']);
        expect([...allow.Condition['ForAllValues:StringEquals']['aws-marketplace:ProductId']].sort()).toEqual(productIds);
        const deny = statements.find((s) => s.Effect === 'Deny' && asArray<string>(s.Action).includes('aws-marketplace:Subscribe'));
        expect([...deny.Condition['ForAnyValue:StringNotEquals']['aws-marketplace:ProductId']].sort()).toEqual(productIds);
      });
    });
  });

  describe('member-account role (StackSet)', () => {
    const [stackSet] = Object.values(resources(stacks.memberRole, 'AWS::CloudFormation::StackSet'));
    const body = parseJoinedJson(stackSet.Properties.TemplateBody);
    const memberResources = Object.values(body.Resources) as Json[];
    const role = memberResources[0];

    test('is a service-managed StackSet with auto-deployment to the configured targets', () => {
      expect(stackSet.Properties).toMatchObject({
        StackSetName: names.stackSet,
        PermissionModel: 'SERVICE_MANAGED',
        AutoDeployment: { Enabled: true },
        Capabilities: ['CAPABILITY_NAMED_IAM'],
        StackInstancesGroup: [{ DeploymentTargets: { OrganizationalUnitIds: config.memberRoleTargets }, Regions: [config.region] }],
      });
    });

    test('deploys only the member role, with the configured name', () => {
      expect(memberResources).toHaveLength(1);
      expect(role.Type).toBe('AWS::IAM::Role');
      expect(role.Properties.RoleName).toBe(config.memberRoleName);
      expect(role.Properties.ManagedPolicyArns).toBeUndefined();
    });

    test('is trusted only by the Case Retrieval and Case Annotation roles, from inside the Organization', () => {
      const trust = role.Properties.AssumeRolePolicyDocument.Statement;
      expect(trust).toHaveLength(1);
      expect(trust[0]).toMatchObject({
        Effect: 'Allow',
        Action: 'sts:AssumeRole',
        Condition: { StringEquals: { 'aws:PrincipalOrgID': config.orgId } },
      });
      expect(Object.keys(trust[0].Principal)).toEqual(['AWS']);
      const trusted = asArray(trust[0].Principal.AWS).map((principal) => {
        const resolved = resolveRef(built, stacks.memberRole, principal);
        expect(resolved?.stack).toBe(core);
        return resolved!.id;
      });
      expect(trusted.sort()).toEqual(
        [roleIdByName(core, names.roleName('CaseRetrieval')), roleIdByName(core, names.roleName('CaseAnnotation'))].sort(),
      );
    });

    test('grants only support:DescribeCases and support:DescribeCommunications', () => {
      expect(MEMBER_ROLE_ACTIONS).toEqual(['support:DescribeCases', 'support:DescribeCommunications']);
      const statements = (role.Properties.Policies as Json[]).flatMap((p) => p.PolicyDocument.Statement);
      expect(statements).toEqual([
        expect.objectContaining({ Effect: 'Allow', Action: ['support:DescribeCases', 'support:DescribeCommunications'], Resource: '*' }),
      ]);
    });

    test('only the two trusted roles may assume it, and only inside the Organization', () => {
      const assumers = Object.keys(resources(core, 'AWS::IAM::Role')).filter((roleId) =>
        roleStatements(core, roleId).some((s) => asArray<string>(s.Action).includes('sts:AssumeRole') && s.Effect === 'Allow'),
      );
      expect(assumers.sort()).toEqual(
        [roleIdByName(core, names.roleName('CaseRetrieval')), roleIdByName(core, names.roleName('CaseAnnotation'))].sort(),
      );
      for (const roleId of assumers) {
        const statement = roleStatements(core, roleId).find((s) => s.Action === 'sts:AssumeRole');
        expect(renderString(statement.Resource)).toBe(`arn:\${AWS::Partition}:iam::*:role/${config.memberRoleName}`);
        expect(statement.Condition).toEqual({ StringEquals: { 'aws:ResourceOrgID': config.orgId } });
      }
    });
  });

  describe('MCP API', () => {
    const template = templateOf(mcp);

    test('every method uses IAM (SigV4) authorization and CORS is off', () => {
      const methods = Object.values(resources(mcp, 'AWS::ApiGateway::Method'));
      expect(methods).toHaveLength(1);
      for (const method of methods) {
        expect(method.Properties.AuthorizationType).toBe('AWS_IAM');
        expect(method.Properties.HttpMethod).toBe('POST');
        expect(method.Properties.RequestValidatorId).toBeDefined();
      }
    });

    test('the resource policy allows only listed principals and denies callers outside the Organization', () => {
      const [api] = Object.values(resources(mcp, 'AWS::ApiGateway::RestApi'));
      expect(api.Properties.Name).toBe(names.mcpApi);
      const statements = api.Properties.Policy.Statement as Json[];
      expect(statements).toContainEqual(
        expect.objectContaining({
          Effect: 'Deny',
          Principal: { AWS: '*' },
          Action: 'execute-api:Invoke',
          Condition: { StringNotEquals: { 'aws:PrincipalOrgID': config.orgId } },
        }),
      );
      expect(statements).toContainEqual(
        expect.objectContaining({
          Effect: 'Deny',
          Principal: { AWS: '*' },
          Condition: { ArnNotLike: { 'aws:PrincipalArn': config.mcpAllowedPrincipals } },
        }),
      );
      const allows = statements.filter((s) => s.Effect === 'Allow');
      expect(allows).toHaveLength(1);
      expect(asArray(allows[0].Principal.AWS)).toEqual(config.mcpAllowedPrincipals);
    });

    test('the v1 stage has throttling, access logging and tracing', () => {
      template.hasResourceProperties('AWS::ApiGateway::Stage', {
        StageName: 'v1',
        TracingEnabled: true,
        MethodSettings: Match.arrayWith([
          Match.objectLike({
            HttpMethod: '*',
            ResourcePath: '/*',
            ThrottlingRateLimit: config.mcpThrottleRateLimit,
            ThrottlingBurstLimit: config.mcpThrottleBurstLimit,
            DataTraceEnabled: false,
          }),
        ]),
      });
      const [stage] = Object.values(resources(mcp, 'AWS::ApiGateway::Stage'));
      const logGroup = resources(mcp, 'AWS::Logs::LogGroup')[refId(stage.Properties.AccessLogSetting.DestinationArn)!];
      expect(logGroup.Properties.LogGroupName).toBe(`/aws/apigateway/${names.mcpApi}/access`);
      expect(JSON.parse(stage.Properties.AccessLogSetting.Format)).toMatchObject({
        userArn: '$context.identity.userArn',
        errorType: '$context.error.responseType',
      });
    });

    test('a WAF web ACL with a rate limit, a 32 KB body cap and the AWS common rule set is attached to the stage', () => {
      const acls = Object.entries(resources(mcp, 'AWS::WAFv2::WebACL'));
      expect(acls).toHaveLength(1);
      const [aclId, acl] = acls[0];
      expect(acl.Properties.Scope).toBe('REGIONAL');
      const rules = acl.Properties.Rules as Json[];
      expect(rules).toContainEqual(
        expect.objectContaining({
          Action: { Block: {} },
          Statement: { RateBasedStatement: { Limit: config.mcpWafRateLimit, AggregateKeyType: 'IP' } },
        }),
      );
      expect(rules).toContainEqual(
        expect.objectContaining({
          OverrideAction: { None: {} },
          Statement: {
            ManagedRuleGroupStatement: expect.objectContaining({ VendorName: 'AWS', Name: 'AWSManagedRulesCommonRuleSet' }),
          },
        }),
      );
      expect(rules).toContainEqual(
        expect.objectContaining({
          Action: { Block: {} },
          Statement: { SizeConstraintStatement: expect.objectContaining({ ComparisonOperator: 'GT', Size: 32 * 1024 }) },
        }),
      );

      const [association] = Object.values(resources(mcp, 'AWS::WAFv2::WebACLAssociation'));
      expect(association.Properties.WebACLArn).toEqual({ 'Fn::GetAtt': [aclId, 'Arn'] });
      const [apiId] = Object.keys(resources(mcp, 'AWS::ApiGateway::RestApi'));
      const [stageId] = Object.keys(resources(mcp, 'AWS::ApiGateway::Stage'));
      expect(renderString(association.Properties.ResourceArn)).toMatch(new RegExp(`/restapis/\\$\\{${apiId}\\}/stages/\\$\\{${stageId}\\}$`));
    });

    test('the MCP function has reserved concurrency of 20', () => {
      template.hasResourceProperties('AWS::Lambda::Function', {
        FunctionName: names.functionName('McpServer'),
        ReservedConcurrentExecutions: 20,
      });
    });

    test('the MCP function can query only the solution workgroup', () => {
      const roleId = roleIdByName(mcp, names.roleName('McpServer'));
      const athena = roleStatements(mcp, roleId).filter((s) => asArray<string>(s.Action).some((a) => a.startsWith('athena:')));
      expect(athena.flatMap((s) => asArray(s.Resource).map(renderString))).toEqual([
        `arn:\${AWS::Partition}:athena:\${AWS::Region}:\${AWS::AccountId}:workgroup/${names.athenaWorkgroup}`,
      ]);
      expect(analytics).toBeDefined();
    });
  });
});
