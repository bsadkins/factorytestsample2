import { Duration } from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambdaEventSources from 'aws-cdk-lib/aws-lambda-event-sources';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { AccountDiscovery } from './account-discovery';
import { CaseInsightsFunction, CaseInsightsLayers } from './python-function';
import { QueueWithDlq } from './queue-with-dlq';
import { LambdaSchedule } from './lambda-schedule';

export interface CaseCollectionProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly layers: CaseInsightsLayers;
  readonly rawBucketName: string;
  readonly processedBucketName: string;
  readonly idempotencyTable: dynamodb.ITable;
  readonly activeAccountsQueue: sqs.IQueue;
  readonly invocationDlq: sqs.IQueue;
}

/**
 * Stages 3-4 and 7: Case Retrieval and Case Annotation read cases from each member account through
 * the member role, and the daily Case Cleanup removes raw cases that never finished processing.
 */
export class CaseCollection extends Construct {
  readonly caseRetrieval: CaseInsightsFunction;
  readonly caseAnnotation: CaseInsightsFunction;
  readonly caseCleanup: CaseInsightsFunction;
  readonly annotation: QueueWithDlq;
  readonly summary: QueueWithDlq;
  static readonly ANNOTATION_TIMEOUT = Duration.minutes(2);
  static readonly START_TIMEOUT = Duration.seconds(30);

  constructor(scope: Construct, id: string, props: CaseCollectionProps) {
    super(scope, id);
    const { config, key, layers } = props;
    const supportEnv = { MEMBER_ROLE_NAME: config.memberRoleName, SUPPORT_API_REGION: config.supportApiRegion };

    this.annotation = new QueueWithDlq(this, 'Annotation', {
      config,
      key,
      name: 'Annotation',
      consumerTimeout: CaseCollection.ANNOTATION_TIMEOUT,
    });
    this.summary = new QueueWithDlq(this, 'Summary', {
      config,
      key,
      name: 'Summary',
      consumerTimeout: CaseCollection.START_TIMEOUT,
    });

    this.caseRetrieval = new CaseInsightsFunction(this, 'CaseRetrieval', {
      config,
      key,
      layers,
      name: 'CaseRetrieval',
      codeDir: 'case_retrieval',
      service: 'case-retrieval',
      description: 'Reads resolved support cases from one member account and queues new cases',
      timeout: AccountDiscovery.RETRIEVAL_TIMEOUT,
      memorySize: 512,
      environment: {
        ...supportEnv,
        RAW_BUCKET: props.rawBucketName,
        PROCESSED_BUCKET: props.processedBucketName,
        ANNOTATION_QUEUE_URL: this.annotation.queue.queueUrl,
        LOOKBACK_MONTHS: String(config.lookbackMonths),
      },
    });
    this.caseRetrieval
      .allowAssumeMemberRole(config)
      .allowList(props.rawBucketName)
      .allowList(props.processedBucketName)
      .allowWrite(props.rawBucketName, 'account_number=*')
      .allowDelete(props.rawBucketName, 'account_number=*')
      .allowIdempotency(props.idempotencyTable);
    this.annotation.queue.grantSendMessages(this.caseRetrieval.role);
    this.caseRetrieval.function.addEventSource(
      new lambdaEventSources.SqsEventSource(props.activeAccountsQueue, { batchSize: 1, reportBatchItemFailures: true }),
    );

    this.caseAnnotation = new CaseInsightsFunction(this, 'CaseAnnotation', {
      config,
      key,
      layers,
      name: 'CaseAnnotation',
      codeDir: 'case_annotation',
      service: 'case-annotation',
      description: 'Stores the full communication history of one case and queues it for analysis',
      timeout: CaseCollection.ANNOTATION_TIMEOUT,
      environment: {
        ...supportEnv,
        RAW_BUCKET: props.rawBucketName,
        SUMMARY_QUEUE_URL: this.summary.queue.queueUrl,
      },
    });
    this.caseAnnotation
      .allowAssumeMemberRole(config)
      .allowWrite(props.rawBucketName, 'account_number=*')
      .allowIdempotency(props.idempotencyTable);
    this.summary.queue.grantSendMessages(this.caseAnnotation.role);
    this.caseAnnotation.function.addEventSource(
      new lambdaEventSources.SqsEventSource(this.annotation.queue, {
        batchSize: 5,
        maxBatchingWindow: Duration.seconds(5),
        reportBatchItemFailures: true,
      }),
    );

    this.caseCleanup = new CaseInsightsFunction(this, 'CaseCleanup', {
      config,
      key,
      layers,
      name: 'CaseCleanup',
      codeDir: 'case_cleanup',
      service: 'case-cleanup',
      description: 'Removes raw case folders that never reached the processed bucket so they are retried',
      timeout: Duration.minutes(10),
      memorySize: 512,
      environment: {
        RAW_BUCKET: props.rawBucketName,
        PROCESSED_BUCKET: props.processedBucketName,
        STALE_AFTER_HOURS: String(config.cleanupStaleAfterHours),
        FAILED_RETENTION_DAYS: String(config.failedRetentionDays),
      },
    });
    this.caseCleanup
      .allowList(props.rawBucketName)
      .allowList(props.processedBucketName)
      .allowDelete(props.rawBucketName, 'account_number=*');

    new LambdaSchedule(this, 'CleanupSchedule', {
      scheduleName: `CaseInsights-CaseCleanup-${config.uniqueId}`,
      description: 'Daily Case Insights cleanup of half-processed cases',
      expression: config.schedules.cleanup,
      key,
      target: this.caseCleanup.function,
      deadLetterQueue: props.invocationDlq,
    });
  }
}
