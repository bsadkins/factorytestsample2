import * as path from 'path';
import { Aws, Duration, RemovalPolicy } from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';
import { LAMBDA_ARCHITECTURE, LAMBDA_RUNTIME, REPO_ROOT, codeInSubdir, pipLayerCode } from '../bundling';
import { CaseInsightsConfig } from '../config';
import { Names } from '../naming';
import { RUNTIME_SUPPRESSION, STANDARD_IAM5_SUPPRESSION, suppress } from '../nag';

export interface CaseInsightsLayersProps {
  readonly config: CaseInsightsConfig;
}

/**
 * The three Lambda layers. Each stack builds its own copy from the same assets, so a layer change
 * never has to update a cross-stack export that another stack is importing.
 */
export class CaseInsightsLayers extends Construct {
  /** Pinned Powertools, boto3 and their dependencies (`/opt/python`). */
  readonly dependencies: lambda.LayerVersion;
  /** Shared helpers from `src/lambda/common` (`/opt/python/common`). */
  readonly common: lambda.LayerVersion;
  /** Prompt templates from `src/templates` (`/opt/templates`). A template change rolls a new version. */
  readonly templates: lambda.LayerVersion;

  constructor(scope: Construct, id: string, props: CaseInsightsLayersProps) {
    super(scope, id);
    const uid = props.config.uniqueId;
    const shared = { compatibleRuntimes: [LAMBDA_RUNTIME], compatibleArchitectures: [LAMBDA_ARCHITECTURE] };
    this.dependencies = new lambda.LayerVersion(this, 'Dependencies', {
      ...shared,
      layerVersionName: `CaseInsights-Dependencies-${uid}`,
      description: 'Pinned, hash-checked runtime dependencies (Powertools for AWS Lambda, boto3)',
      code: pipLayerCode(path.join(REPO_ROOT, 'src', 'layers', 'dependencies')),
    });
    this.common = new lambda.LayerVersion(this, 'Common', {
      ...shared,
      layerVersionName: `CaseInsights-Common-${uid}`,
      description: 'Case Insights shared helpers (src/lambda/common)',
      code: codeInSubdir(path.join(REPO_ROOT, 'src', 'lambda', 'common'), 'python/common'),
    });
    this.templates = new lambda.LayerVersion(this, 'Templates', {
      ...shared,
      layerVersionName: `CaseInsights-Templates-${uid}`,
      description: 'Case Insights prompt templates (src/templates)',
      code: codeInSubdir(path.join(REPO_ROOT, 'src', 'templates'), 'templates'),
    });
  }
}

export interface CaseInsightsFunctionProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly layers: CaseInsightsLayers;
  /** PascalCase name used in `Lambda-<name>-<id>` and `CaseInsights-<name>-<id>`. */
  readonly name: string;
  /** Directory under `src/lambda/` that holds `app.py`. */
  readonly codeDir: string;
  /** Powertools service name; it becomes the `service` metric dimension. */
  readonly service: string;
  readonly description: string;
  readonly timeout: Duration;
  readonly memorySize?: number;
  readonly environment?: Record<string, string>;
  readonly reservedConcurrentExecutions?: number;
  readonly includeTemplates?: boolean;
}

/**
 * A Python 3.12 function with its own least-privilege role, its own KMS-encrypted log group with
 * retention, Powertools configuration, X-Ray tracing and the shared layers.
 */
export class CaseInsightsFunction extends Construct {
  readonly function: lambda.Function;
  readonly role: iam.Role;
  readonly logGroup: logs.LogGroup;
  readonly displayName: string;
  private readonly key: kms.IKey;

  constructor(scope: Construct, id: string, props: CaseInsightsFunctionProps) {
    super(scope, id);
    const names = new Names(props.config);
    this.key = props.key;
    this.displayName = props.name;
    const functionName = names.functionName(props.name);

    this.logGroup = new logs.LogGroup(this, 'LogGroup', {
      logGroupName: `/aws/lambda/${functionName}`,
      retention: props.config.logRetentionDays as logs.RetentionDays,
      encryptionKey: props.key,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    this.role = new iam.Role(this, 'Role', {
      roleName: names.roleName(props.name),
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
      description: `Execution role for ${functionName}`,
    });
    this.role.addToPolicy(
      new iam.PolicyStatement({
        sid: 'WriteOwnLogs',
        actions: ['logs:CreateLogStream', 'logs:PutLogEvents'],
        resources: [this.logGroup.logGroupArn],
      }),
    );
    this.role.addToPolicy(
      new iam.PolicyStatement({ sid: 'DecryptEnvironment', actions: ['kms:Decrypt'], resources: [props.key.keyArn] }),
    );

    const layers = [props.layers.dependencies, props.layers.common];
    if (props.includeTemplates) layers.push(props.layers.templates);

    this.function = new lambda.Function(this, 'Function', {
      functionName,
      description: props.description,
      runtime: LAMBDA_RUNTIME,
      architecture: LAMBDA_ARCHITECTURE,
      handler: `${props.codeDir}.app.handler`,
      code: codeInSubdir(path.join(REPO_ROOT, 'src', 'lambda', props.codeDir), props.codeDir),
      role: this.role,
      logGroup: this.logGroup,
      timeout: props.timeout,
      memorySize: props.memorySize ?? 256,
      layers,
      tracing: lambda.Tracing.ACTIVE,
      environmentEncryption: props.key,
      reservedConcurrentExecutions: props.reservedConcurrentExecutions,
      environment: {
        POWERTOOLS_SERVICE_NAME: props.service,
        POWERTOOLS_METRICS_NAMESPACE: names.metricNamespace,
        POWERTOOLS_LOG_LEVEL: 'INFO',
        // Handler results can include case summaries (PII); keep them out of X-Ray trace metadata.
        POWERTOOLS_TRACER_CAPTURE_RESPONSE: 'false',
        TEMPLATES_DIR: '/opt/templates',
        ...props.environment,
      },
    });

    suppress(this, [RUNTIME_SUPPRESSION, STANDARD_IAM5_SUPPRESSION]);
  }

  private bucketArn(bucketName: string): string {
    return `arn:${Aws.PARTITION}:s3:::${bucketName}`;
  }

  /** Allow `s3:ListBucket` on a solution bucket. */
  allowList(bucketName: string): this {
    this.role.addToPolicy(
      new iam.PolicyStatement({ actions: ['s3:ListBucket'], resources: [this.bucketArn(bucketName)] }),
    );
    return this;
  }

  /** Allow reading objects (and decrypting them) under `pattern`. */
  allowRead(bucketName: string, pattern = '*'): this {
    this.role.addToPolicy(
      new iam.PolicyStatement({ actions: ['s3:GetObject'], resources: [`${this.bucketArn(bucketName)}/${pattern}`] }),
    );
    return this.allowKms(false);
  }

  /** Allow writing objects (and encrypting them) under `pattern`. */
  allowWrite(bucketName: string, pattern = '*'): this {
    this.role.addToPolicy(
      new iam.PolicyStatement({ actions: ['s3:PutObject'], resources: [`${this.bucketArn(bucketName)}/${pattern}`] }),
    );
    return this.allowKms(true);
  }

  /** Allow deleting objects under `pattern`. */
  allowDelete(bucketName: string, pattern = '*'): this {
    this.role.addToPolicy(
      new iam.PolicyStatement({ actions: ['s3:DeleteObject'], resources: [`${this.bucketArn(bucketName)}/${pattern}`] }),
    );
    return this;
  }

  /** Allow using the solution key to decrypt, and optionally to encrypt. */
  allowKms(encrypt: boolean): this {
    this.role.addToPolicy(
      new iam.PolicyStatement({
        actions: encrypt ? ['kms:Decrypt', 'kms:Encrypt', 'kms:GenerateDataKey'] : ['kms:Decrypt'],
        resources: [this.key.keyArn],
      }),
    );
    return this;
  }

  /** Allow Powertools idempotency records in the DynamoDB table. */
  allowIdempotency(table: dynamodb.ITable): this {
    this.role.addToPolicy(
      new iam.PolicyStatement({
        actions: ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem', 'dynamodb:DeleteItem'],
        resources: [table.tableArn],
      }),
    );
    this.function.addEnvironment('IDEMPOTENCY_TABLE', table.tableName);
    return this.allowKms(true);
  }

  /**
   * Allow assuming the member-account role in any account of the Organization. The account is
   * only known at run time, so the account segment is a wildcard limited by `aws:ResourceOrgID`.
   */
  allowAssumeMemberRole(config: CaseInsightsConfig): this {
    this.role.addToPolicy(
      new iam.PolicyStatement({
        sid: 'AssumeMemberRoleInOrganization',
        actions: ['sts:AssumeRole'],
        resources: [`arn:${Aws.PARTITION}:iam::*:role/${config.memberRoleName}`],
        conditions: { StringEquals: { 'aws:ResourceOrgID': config.orgId } },
      }),
    );
    suppress(this.role, [
      {
        id: 'AwsSolutions-IAM5',
        reason:
          'Member account IDs are discovered at run time, so the role ARN uses an account wildcard. The role name is fixed and aws:ResourceOrgID limits it to the Organization.',
        appliesTo: [`Resource::arn:<AWS::Partition>:iam::*:role/${config.memberRoleName}`],
      },
    ]);
    return this;
  }
}
