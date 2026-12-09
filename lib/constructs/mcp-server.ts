import { Aws, Duration, RemovalPolicy } from 'aws-cdk-lib';
import * as apigw from 'aws-cdk-lib/aws-apigateway';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as wafv2 from 'aws-cdk-lib/aws-wafv2';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { Names } from '../naming';
import { suppress } from '../nag';
import { grantBedrockInvoke } from './bedrock-access';
import { CaseInsightsFunction, CaseInsightsLayers } from './python-function';

export interface McpServerProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly layers: CaseInsightsLayers;
  readonly processedBucketName: string;
  readonly athenaResultsBucketName: string;
  readonly databaseName: string;
  readonly tableName: string;
  readonly workgroupName: string;
}

export const MCP_RESERVED_CONCURRENCY = 20;
export const MCP_MAX_BODY_BYTES = 32 * 1024;

/**
 * API Gateway REST API (`/v1/mcp`) in front of the MCP Lambda. Controls: IAM (SigV4) auth, a
 * resource policy limited to the Organization and the allowed principals, AWS WAF (rate limit,
 * 32 KB body cap, AWS managed common rules), stage throttling, a JSON-RPC request model, access
 * logging, X-Ray tracing, reserved concurrency and no CORS.
 */
export class McpServer extends Construct {
  readonly api: apigw.RestApi;
  readonly function: CaseInsightsFunction;
  readonly webAcl: wafv2.CfnWebACL;
  readonly endpointUrl: string;

  constructor(scope: Construct, id: string, props: McpServerProps) {
    super(scope, id);
    const { config, key } = props;
    const names = new Names(config);

    this.function = new CaseInsightsFunction(this, 'McpServer', {
      config,
      key,
      layers: props.layers,
      name: 'McpServer',
      codeDir: 'mcp_server',
      service: 'mcp-server',
      description: 'MCP JSON-RPC server for Case Insights analytics',
      timeout: Duration.seconds(30),
      memorySize: 512,
      reservedConcurrentExecutions: MCP_RESERVED_CONCURRENCY,
      environment: {
        ATHENA_WORKGROUP: props.workgroupName,
        GLUE_DATABASE: props.databaseName,
        GLUE_TABLE: props.tableName,
        BEDROCK_MODEL_ID: config.bedrockModelId,
        BEDROCK_MAX_TOKENS: String(config.bedrockMaxTokens),
      },
    });
    const fn = this.function;
    const glueArn = (resource: string): string => `arn:${Aws.PARTITION}:glue:${Aws.REGION}:${Aws.ACCOUNT_ID}:${resource}`;
    fn.role.addToPolicy(
      new iam.PolicyStatement({
        sid: 'RunQueriesInWorkgroup',
        actions: ['athena:StartQueryExecution', 'athena:GetQueryExecution', 'athena:GetQueryResults', 'athena:StopQueryExecution'],
        resources: [`arn:${Aws.PARTITION}:athena:${Aws.REGION}:${Aws.ACCOUNT_ID}:workgroup/${props.workgroupName}`],
      }),
    );
    fn.role.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ReadCatalog',
        actions: ['glue:GetDatabase', 'glue:GetDatabases', 'glue:GetTable', 'glue:GetTables', 'glue:GetPartition', 'glue:GetPartitions', 'glue:BatchGetPartition'],
        resources: [
          glueArn('catalog'),
          glueArn(`database/${props.databaseName}`),
          glueArn(`table/${props.databaseName}/*`),
        ],
      }),
    );
    fn.allowList(props.processedBucketName).allowRead(props.processedBucketName);
    fn.allowList(props.athenaResultsBucketName).allowRead(props.athenaResultsBucketName).allowWrite(props.athenaResultsBucketName);
    fn.role.addToPolicy(
      new iam.PolicyStatement({
        sid: 'AthenaResultsMultipart',
        actions: ['s3:GetBucketLocation', 's3:AbortMultipartUpload', 's3:ListMultipartUploadParts'],
        resources: [
          `arn:${Aws.PARTITION}:s3:::${props.athenaResultsBucketName}`,
          `arn:${Aws.PARTITION}:s3:::${props.athenaResultsBucketName}/*`,
        ],
      }),
    );
    grantBedrockInvoke(fn.role, config);
    suppress(fn.role, [
      {
        id: 'AwsSolutions-IAM5',
        reason: 'Athena reads every partition of the case_summary table in the solution database only.',
        appliesTo: [{ regex: '/^Resource::arn:<AWS::Partition>:glue:.*:table\\/case_insights_[a-z0-9]+\\/\\*$/g' }],
      },
    ]);

    const accessLogs = new logs.LogGroup(this, 'AccessLogs', {
      logGroupName: `/aws/apigateway/${names.mcpApi}/access`,
      retention: config.logRetentionDays as logs.RetentionDays,
      encryptionKey: key,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const policy = new iam.PolicyDocument({
      statements: [
        new iam.PolicyStatement({
          sid: 'AllowListedPrincipals',
          principals: config.mcpAllowedPrincipals.map((arn) => new iam.ArnPrincipal(arn)),
          actions: ['execute-api:Invoke'],
          resources: ['execute-api:/*'],
        }),
        new iam.PolicyStatement({
          sid: 'DenyUnlistedPrincipals',
          effect: iam.Effect.DENY,
          principals: [new iam.AnyPrincipal()],
          actions: ['execute-api:Invoke'],
          resources: ['execute-api:/*'],
          conditions: { ArnNotLike: { 'aws:PrincipalArn': config.mcpAllowedPrincipals } },
        }),
        new iam.PolicyStatement({
          sid: 'DenyOutsideOrganization',
          effect: iam.Effect.DENY,
          principals: [new iam.AnyPrincipal()],
          actions: ['execute-api:Invoke'],
          resources: ['execute-api:/*'],
          conditions: { StringNotEquals: { 'aws:PrincipalOrgID': config.orgId } },
        }),
      ],
    });

    this.api = new apigw.RestApi(this, 'Api', {
      restApiName: names.mcpApi,
      description: 'Case Insights MCP server (IAM auth)',
      endpointConfiguration: { types: [apigw.EndpointType.REGIONAL] },
      policy,
      cloudWatchRole: true,
      cloudWatchRoleRemovalPolicy: RemovalPolicy.RETAIN,
      deployOptions: {
        stageName: 'v1',
        tracingEnabled: true,
        metricsEnabled: true,
        loggingLevel: apigw.MethodLoggingLevel.ERROR,
        dataTraceEnabled: false,
        throttlingRateLimit: config.mcpThrottleRateLimit,
        throttlingBurstLimit: config.mcpThrottleBurstLimit,
        accessLogDestination: new apigw.LogGroupLogDestination(accessLogs),
        accessLogFormat: apigw.AccessLogFormat.custom(
          JSON.stringify({
            requestId: '$context.requestId',
            requestTime: '$context.requestTime',
            httpMethod: '$context.httpMethod',
            resourcePath: '$context.resourcePath',
            status: '$context.status',
            responseLength: '$context.responseLength',
            integrationLatency: '$context.integrationLatency',
            caller: '$context.identity.caller',
            userArn: '$context.identity.userArn',
            accountId: '$context.identity.accountId',
            sourceIp: '$context.identity.sourceIp',
            errorType: '$context.error.responseType',
            errorMessage: '$context.error.message',
            wafStatus: '$context.waf.status',
          }),
        ),
      },
    });

    const executionLogs = new logs.LogGroup(this, 'ExecutionLogs', {
      logGroupName: `API-Gateway-Execution-Logs_${this.api.restApiId}/v1`,
      retention: config.logRetentionDays as logs.RetentionDays,
      encryptionKey: key,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    this.api.deploymentStage.node.addDependency(executionLogs);

    const model = this.api.addModel('JsonRpcRequest', {
      contentType: 'application/json',
      modelName: 'JsonRpcRequest',
      schema: {
        schema: apigw.JsonSchemaVersion.DRAFT4,
        type: apigw.JsonSchemaType.OBJECT,
        required: ['jsonrpc', 'method'],
        properties: {
          jsonrpc: { type: apigw.JsonSchemaType.STRING, enum: ['2.0'] },
          method: { type: apigw.JsonSchemaType.STRING, maxLength: 128 },
          id: { type: [apigw.JsonSchemaType.STRING, apigw.JsonSchemaType.INTEGER, apigw.JsonSchemaType.NULL] },
          params: { type: apigw.JsonSchemaType.OBJECT },
        },
      },
    });
    const validator = this.api.addRequestValidator('BodyValidator', {
      requestValidatorName: 'json-rpc-body',
      validateRequestBody: true,
      validateRequestParameters: true,
    });
    this.api.root.addResource('mcp').addMethod('POST', new apigw.LambdaIntegration(fn.function, { timeout: Duration.seconds(29) }), {
      authorizationType: apigw.AuthorizationType.IAM,
      requestValidator: validator,
      requestModels: { 'application/json': model },
    });

    new logs.MetricFilter(this, 'AuthFailureFilter', {
      logGroup: accessLogs,
      metricNamespace: names.metricNamespace,
      metricName: 'McpAuthFailures',
      metricValue: '1',
      filterPattern: logs.FilterPattern.any(
        logs.FilterPattern.stringValue('$.errorType', '=', 'ACCESS_DENIED'),
        logs.FilterPattern.stringValue('$.errorType', '=', 'MISSING_AUTHENTICATION_TOKEN'),
        logs.FilterPattern.stringValue('$.errorType', '=', 'INVALID_SIGNATURE'),
        logs.FilterPattern.stringValue('$.errorType', '=', 'EXPIRED_TOKEN'),
        logs.FilterPattern.stringValue('$.errorType', '=', 'UNAUTHORIZED'),
      ),
    });

    const visibility = (metricName: string): wafv2.CfnWebACL.VisibilityConfigProperty => ({
      cloudWatchMetricsEnabled: true,
      metricName: `${names.mcpApi}-${metricName}`,
      sampledRequestsEnabled: true,
    });
    this.webAcl = new wafv2.CfnWebACL(this, 'WebAcl', {
      name: `${names.mcpApi}-waf`,
      description: 'Rate limit, 32 KB body cap and AWS managed common rules for the MCP API',
      scope: 'REGIONAL',
      defaultAction: { allow: {} },
      visibilityConfig: visibility('webacl'),
      associationConfig: { requestBody: { API_GATEWAY: { defaultSizeInspectionLimit: 'KB_32' } } },
      rules: [
        {
          name: 'RateLimitPerIp',
          priority: 0,
          action: { block: {} },
          statement: { rateBasedStatement: { limit: config.mcpWafRateLimit, aggregateKeyType: 'IP' } },
          visibilityConfig: visibility('rate-limit'),
        },
        {
          name: 'BodyLargerThan32KB',
          priority: 1,
          action: { block: {} },
          statement: {
            sizeConstraintStatement: {
              fieldToMatch: { body: { oversizeHandling: 'MATCH' } },
              comparisonOperator: 'GT',
              size: MCP_MAX_BODY_BYTES,
              textTransformations: [{ priority: 0, type: 'NONE' }],
            },
          },
          visibilityConfig: visibility('body-size'),
        },
        {
          name: 'AWSManagedRulesCommonRuleSet',
          priority: 2,
          overrideAction: { none: {} },
          statement: {
            managedRuleGroupStatement: {
              vendorName: 'AWS',
              name: 'AWSManagedRulesCommonRuleSet',
              // The group's 8 KB body rule would block valid MCP calls; the 32 KB rule above applies instead.
              ruleActionOverrides: [{ name: 'SizeRestrictions_BODY', actionToUse: { count: {} } }],
            },
          },
          visibilityConfig: visibility('common-rules'),
        },
      ],
    });
    new wafv2.CfnWebACLAssociation(this, 'WebAclAssociation', {
      resourceArn: this.api.deploymentStage.stageArn,
      webAclArn: this.webAcl.attrArn,
    });

    this.endpointUrl = `${this.api.url}mcp`;

    suppress(this.api, [
      {
        id: 'AwsSolutions-COG4',
        reason: 'The MCP API uses IAM (SigV4) authorization, limited to the Organization by the resource policy, instead of Cognito.',
      },
      {
        id: 'AwsSolutions-IAM4',
        reason: 'The account-level API Gateway CloudWatch Logs role uses the AWS managed AmazonAPIGatewayPushToCloudWatchLogs policy, as API Gateway requires.',
        appliesTo: ['Policy::arn:<AWS::Partition>:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs'],
      },
    ]);
  }
}
