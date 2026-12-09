import { Aws, Duration, RemovalPolicy } from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { Names } from '../naming';
import { suppress } from '../nag';

export interface DataStoresProps {
  readonly config: CaseInsightsConfig;
}

/** Removal behaviour by environment: keep data in prod, clean up fully in dev. */
export function dataRemoval(config: CaseInsightsConfig): { removalPolicy: RemovalPolicy; autoDeleteObjects: boolean } {
  return config.environment === 'prod'
    ? { removalPolicy: RemovalPolicy.RETAIN, autoDeleteObjects: false }
    : { removalPolicy: RemovalPolicy.DESTROY, autoDeleteObjects: true };
}

/** The customer-managed KMS key, the S3 buckets and the idempotency table. */
export class DataStores extends Construct {
  readonly key: kms.Key;
  readonly accessLogsBucket: s3.Bucket;
  readonly accountListBucket: s3.Bucket;
  readonly rawBucket: s3.Bucket;
  readonly processedBucket: s3.Bucket;
  readonly idempotencyTable: dynamodb.Table;

  constructor(scope: Construct, id: string, props: DataStoresProps) {
    super(scope, id);
    const { config } = props;
    const names = new Names(config);
    const removal = dataRemoval(config);

    this.key = new kms.Key(this, 'Key', {
      alias: `alias/case-insights-${config.uniqueId}`,
      description: `Case Insights (${config.uniqueId}) data, queues, logs and topic encryption`,
      enableKeyRotation: true,
      removalPolicy: removal.removalPolicy,
      pendingWindow: Duration.days(config.environment === 'prod' ? 30 : 7),
    });
    this.key.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowCloudWatchLogs',
        principals: [new iam.ServicePrincipal(`logs.${Aws.REGION}.amazonaws.com`)],
        actions: ['kms:Encrypt*', 'kms:Decrypt*', 'kms:ReEncrypt*', 'kms:GenerateDataKey*', 'kms:Describe*'],
        resources: ['*'],
        conditions: {
          ArnLike: { 'kms:EncryptionContext:aws:logs:arn': `arn:${Aws.PARTITION}:logs:${Aws.REGION}:${Aws.ACCOUNT_ID}:log-group:*` },
        },
      }),
    );
    this.key.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowAlarmAndEventDelivery',
        principals: [
          new iam.ServicePrincipal('cloudwatch.amazonaws.com'),
          new iam.ServicePrincipal('events.amazonaws.com'),
        ],
        actions: ['kms:Decrypt', 'kms:GenerateDataKey*'],
        resources: ['*'],
        conditions: { StringEquals: { 'aws:SourceAccount': Aws.ACCOUNT_ID } },
      }),
    );

    // S3 server access logging cannot deliver to SSE-KMS buckets, so this bucket alone uses SSE-S3.
    this.accessLogsBucket = new s3.Bucket(this, 'AccessLogsBucket', {
      ...removal,
      bucketName: names.bucketName('accesslogs'),
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: true,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      lifecycleRules: [
        { id: 'ExpireAccessLogs', expiration: Duration.days(365), noncurrentVersionExpiration: Duration.days(30) },
      ],
    });
    // Account-wide delivery grant so buckets in the Analytics stack can log here without a cross-stack cycle.
    this.accessLogsBucket.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'S3ServerAccessLogsPolicy',
        principals: [new iam.ServicePrincipal('logging.s3.amazonaws.com')],
        actions: ['s3:PutObject'],
        resources: [this.accessLogsBucket.arnForObjects('*')],
        conditions: { StringEquals: { 'aws:SourceAccount': Aws.ACCOUNT_ID } },
      }),
    );
    suppress(this.accessLogsBucket, [
      { id: 'AwsSolutions-S1', reason: 'This is the access log destination bucket; logging it to itself would loop.' },
    ]);

    const dataBucket = (constructId: string, purpose: string, lifecycleRules: s3.LifecycleRule[]): s3.Bucket =>
      new s3.Bucket(this, constructId, {
        ...removal,
        bucketName: names.bucketName(purpose),
        encryption: s3.BucketEncryption.KMS,
        encryptionKey: this.key,
        bucketKeyEnabled: true,
        blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
        enforceSSL: true,
        versioned: true,
        objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
        serverAccessLogsBucket: this.accessLogsBucket,
        serverAccessLogsPrefix: `${purpose}/`,
        lifecycleRules: [
          ...lifecycleRules,
          { id: 'AbortIncompleteUploads', abortIncompleteMultipartUploadAfter: Duration.days(7) },
        ],
      });

    this.accountListBucket = dataBucket('AccountListBucket', 'acctlist', [
      { id: 'ExpireAccountLists', expiration: Duration.days(30), noncurrentVersionExpiration: Duration.days(7) },
    ]);
    // EventBridge notifications are enabled on the L1 resource to avoid the notifications custom resource.
    (this.accountListBucket.node.defaultChild as s3.CfnBucket).notificationConfiguration = {
      eventBridgeConfiguration: { eventBridgeEnabled: true },
    };

    this.rawBucket = dataBucket('RawBucket', 'raw', [
      {
        id: 'ExpireRawData',
        expiration: Duration.days(config.rawRetentionDays),
        noncurrentVersionExpiration: Duration.days(7),
      },
    ]);

    this.processedBucket = dataBucket('ProcessedBucket', 'processed', [
      {
        id: 'ProcessedToInfrequentAccess',
        transitions: [
          { storageClass: s3.StorageClass.INFREQUENT_ACCESS, transitionAfter: Duration.days(config.processedIaTransitionDays) },
        ],
        noncurrentVersionExpiration: Duration.days(90),
      },
    ]);

    this.idempotencyTable = new dynamodb.Table(this, 'IdempotencyTable', {
      tableName: names.idempotencyTable,
      partitionKey: { name: 'id', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.CUSTOMER_MANAGED,
      encryptionKey: this.key,
      timeToLiveAttribute: 'expiration',
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      deletionProtection: config.environment === 'prod',
      removalPolicy: removal.removalPolicy,
    });
  }
}
