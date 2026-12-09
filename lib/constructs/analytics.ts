import { Aws, Duration, RemovalPolicy } from 'aws-cdk-lib';
import * as athena from 'aws-cdk-lib/aws-athena';
import * as glue from 'aws-cdk-lib/aws-glue';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';
import processedRecord from '../../src/lambda/common/processed_record_fields.json';
import { CaseInsightsConfig } from '../config';
import { Names } from '../naming';
import { suppress } from '../nag';
import { dataRemoval } from './data-stores';

export interface AnalyticsProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly processedBucketName: string;
  readonly accessLogsBucketName: string;
}

/** Glue column names are lowercase; the OpenX SerDe matches JSON keys case-insensitively. */
export const CASE_SUMMARY_COLUMNS: glue.CfnTable.ColumnProperty[] = processedRecord.fields.map((field: string) => ({
  name: field.toLowerCase(),
  type: 'string',
}));

/**
 * Glue database and `case_summary` table over the processed bucket, a daily partition crawler and
 * an Athena workgroup that enforces its results location, KMS encryption and a bytes-scanned cutoff.
 * The Glue and Athena resources are L1 because aws-cdk-lib has no stable L2 for them.
 */
export class Analytics extends Construct {
  readonly resultsBucket: s3.Bucket;
  readonly databaseName: string;
  readonly tableName: string;
  readonly workgroupName: string;
  readonly crawlerName: string;

  constructor(scope: Construct, id: string, props: AnalyticsProps) {
    super(scope, id);
    const { config, key } = props;
    const names = new Names(config);
    this.databaseName = names.glueDatabase;
    this.tableName = names.glueTable;
    this.workgroupName = names.athenaWorkgroup;
    this.crawlerName = names.crawler;

    this.resultsBucket = new s3.Bucket(this, 'AthenaResultsBucket', {
      ...dataRemoval(config),
      bucketName: names.bucketName('athena'),
      encryption: s3.BucketEncryption.KMS,
      encryptionKey: key,
      bucketKeyEnabled: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: true,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      lifecycleRules: [
        { id: 'ExpireQueryResults', expiration: Duration.days(30), noncurrentVersionExpiration: Duration.days(1) },
        { id: 'AbortIncompleteUploads', abortIncompleteMultipartUploadAfter: Duration.days(1) },
      ],
    });
    // Logging is set on the L1 so the core stack's log bucket policy is not modified from this stack.
    (this.resultsBucket.node.defaultChild as s3.CfnBucket).loggingConfiguration = {
      destinationBucketName: props.accessLogsBucketName,
      logFilePrefix: 'athena/',
    };

    const database = new glue.CfnDatabase(this, 'Database', {
      catalogId: Aws.ACCOUNT_ID,
      databaseInput: { name: this.databaseName, description: 'Case Insights processed support cases' },
    });

    const table = new glue.CfnTable(this, 'CaseSummaryTable', {
      catalogId: Aws.ACCOUNT_ID,
      databaseName: this.databaseName,
      tableInput: {
        name: this.tableName,
        description: 'One enriched record per resolved support case',
        tableType: 'EXTERNAL_TABLE',
        parameters: { classification: 'json', EXTERNAL: 'TRUE', 'has_encrypted_data': 'true' },
        partitionKeys: [
          { name: 'account_number', type: 'string' },
          { name: 'case_number', type: 'string' },
        ],
        storageDescriptor: {
          location: `s3://${props.processedBucketName}/`,
          inputFormat: 'org.apache.hadoop.mapred.TextInputFormat',
          outputFormat: 'org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat',
          serdeInfo: {
            serializationLibrary: 'org.openx.data.jsonserde.JsonSerDe',
            parameters: { 'case.insensitive': 'TRUE', 'ignore.malformed.json': 'TRUE', 'dots.in.keys': 'FALSE' },
          },
          columns: CASE_SUMMARY_COLUMNS,
        },
      },
    });
    table.addResourceDependency(database);

    const securityConfiguration = new glue.CfnSecurityConfiguration(this, 'CrawlerSecurityConfiguration', {
      name: `case-insights-${config.uniqueId}`,
      encryptionConfiguration: {
        cloudWatchEncryption: { cloudWatchEncryptionMode: 'SSE-KMS', kmsKeyArn: key.keyArn },
        jobBookmarksEncryption: { jobBookmarksEncryptionMode: 'CSE-KMS', kmsKeyArn: key.keyArn },
        s3Encryptions: [{ s3EncryptionMode: 'SSE-KMS', kmsKeyArn: key.keyArn }],
      },
    });

    const crawlerRoleName = names.roleName('PartitionCrawler');
    // Glue writes crawler logs for a security configuration to this group; creating it sets retention.
    const crawlerLogGroup = new logs.LogGroup(this, 'CrawlerLogs', {
      logGroupName: `/aws-glue/crawlers-role/${crawlerRoleName}-${securityConfiguration.name}`,
      retention: config.logRetentionDays as logs.RetentionDays,
      encryptionKey: key,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const catalogArn = `arn:${Aws.PARTITION}:glue:${Aws.REGION}:${Aws.ACCOUNT_ID}:catalog`;
    const databaseArn = `arn:${Aws.PARTITION}:glue:${Aws.REGION}:${Aws.ACCOUNT_ID}:database/${this.databaseName}`;
    const tableArn = `arn:${Aws.PARTITION}:glue:${Aws.REGION}:${Aws.ACCOUNT_ID}:table/${this.databaseName}/${this.tableName}`;
    const processedArn = `arn:${Aws.PARTITION}:s3:::${props.processedBucketName}`;

    const crawlerRole = new iam.Role(this, 'CrawlerRole', {
      roleName: crawlerRoleName,
      assumedBy: new iam.ServicePrincipal('glue.amazonaws.com'),
      description: 'Adds new case partitions to the case_summary table',
      inlinePolicies: {
        Crawler: new iam.PolicyDocument({
          statements: [
            new iam.PolicyStatement({
              actions: [
                'glue:GetDatabase',
                'glue:GetTable',
                'glue:UpdateTable',
                'glue:GetPartition',
                'glue:GetPartitions',
                'glue:BatchGetPartition',
                'glue:CreatePartition',
                'glue:BatchCreatePartition',
                'glue:UpdatePartition',
                'glue:BatchUpdatePartition',
              ],
              resources: [catalogArn, databaseArn, tableArn],
            }),
            new iam.PolicyStatement({ actions: ['glue:GetSecurityConfiguration'], resources: ['*'] }),
            new iam.PolicyStatement({ actions: ['s3:ListBucket'], resources: [processedArn] }),
            new iam.PolicyStatement({ actions: ['s3:GetObject'], resources: [`${processedArn}/*`] }),
            new iam.PolicyStatement({ actions: ['kms:Decrypt', 'kms:GenerateDataKey', 'kms:Encrypt'], resources: [key.keyArn] }),
            new iam.PolicyStatement({
              actions: ['logs:CreateLogStream', 'logs:PutLogEvents', 'logs:AssociateKmsKey'],
              resources: [crawlerLogGroup.logGroupArn],
            }),
            new iam.PolicyStatement({
              actions: ['logs:CreateLogGroup'],
              resources: [`arn:${Aws.PARTITION}:logs:${Aws.REGION}:${Aws.ACCOUNT_ID}:log-group:/aws-glue/*`],
            }),
          ],
        }),
      },
    });
    suppress(crawlerRole, [
      {
        id: 'AwsSolutions-IAM5',
        reason:
          'The crawler reads every object in the processed bucket, writes to its own log group, and glue:GetSecurityConfiguration does not support resource-level permissions.',
      },
    ]);

    const crawler = new glue.CfnCrawler(this, 'PartitionCrawler', {
      name: this.crawlerName,
      description: 'Adds new account_number/case_number partitions to case_summary',
      role: crawlerRole.roleArn,
      databaseName: this.databaseName,
      targets: { catalogTargets: [{ databaseName: this.databaseName, tables: [this.tableName] }] },
      schemaChangePolicy: { updateBehavior: 'LOG', deleteBehavior: 'LOG' },
      recrawlPolicy: { recrawlBehavior: 'CRAWL_EVERYTHING' },
      configuration: JSON.stringify({
        Version: 1.0,
        CrawlerOutput: { Partitions: { AddOrUpdateBehavior: 'InheritFromTable' } },
        Grouping: { TableGroupingPolicy: 'CombineCompatibleSchemas' },
      }),
      crawlerSecurityConfiguration: securityConfiguration.name,
      schedule: { scheduleExpression: config.schedules.crawler },
    });
    crawler.addResourceDependency(table);
    crawler.addResourceDependency(securityConfiguration);
    crawler.node.addDependency(crawlerLogGroup);

    new athena.CfnWorkGroup(this, 'Workgroup', {
      name: this.workgroupName,
      description: 'Case Insights queries: enforced results location, KMS encryption and scan limit',
      state: 'ENABLED',
      recursiveDeleteOption: true,
      workGroupConfiguration: {
        enforceWorkGroupConfiguration: true,
        publishCloudWatchMetricsEnabled: true,
        bytesScannedCutoffPerQuery: config.athenaBytesScannedCutoffBytes,
        engineVersion: { selectedEngineVersion: 'Athena engine version 3' },
        resultConfiguration: {
          outputLocation: `s3://${this.resultsBucket.bucketName}/results/`,
          expectedBucketOwner: Aws.ACCOUNT_ID,
          encryptionConfiguration: { encryptionOption: 'SSE_KMS', kmsKey: key.keyArn },
        },
      },
    });
  }
}
