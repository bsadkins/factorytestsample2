import { CfnOutput, Duration, Stack, StackProps } from 'aws-cdk-lib';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { Names } from '../naming';
import { suppress } from '../nag';
import { AccountDiscovery } from '../constructs/account-discovery';
import { CaseAnalysis } from '../constructs/case-analysis';
import { CaseCollection } from '../constructs/case-collection';
import { DataStores } from '../constructs/data-stores';
import { Observability } from '../constructs/observability';
import { CaseInsightsLayers } from '../constructs/python-function';

export interface CaseInsightsCoreStackProps extends StackProps {
  readonly config: CaseInsightsConfig;
}

/** Pipeline, storage and observability. */
export class CaseInsightsCoreStack extends Stack {
  readonly dataStores: DataStores;
  readonly discovery: AccountDiscovery;
  readonly collection: CaseCollection;
  readonly analysis: CaseAnalysis;
  readonly observability: Observability;
  /** Management-account roles the member role trusts. */
  readonly memberRoleTrustedRoleArns: string[];

  constructor(scope: Construct, id: string, props: CaseInsightsCoreStackProps) {
    super(scope, id, props);
    const { config } = props;
    const names = new Names(config);

    this.dataStores = new DataStores(this, 'DataStores', { config });
    const { key } = this.dataStores;
    const layers = new CaseInsightsLayers(this, 'Layers', { config });

    const invocationDlq = new sqs.Queue(this, 'InvocationDlq', {
      queueName: names.dlqName('Invocation'),
      encryption: sqs.QueueEncryption.KMS,
      encryptionMasterKey: key,
      enforceSSL: true,
      retentionPeriod: Duration.days(14),
    });
    suppress(invocationDlq, [
      {
        id: 'AwsSolutions-SQS3',
        reason: 'This queue is itself the dead-letter queue for EventBridge Scheduler and EventBridge rule targets.',
      },
    ]);

    this.discovery = new AccountDiscovery(this, 'AccountDiscovery', {
      config,
      key,
      layers,
      accountListBucketName: this.dataStores.accountListBucket.bucketName,
      invocationDlq,
    });
    this.collection = new CaseCollection(this, 'CaseCollection', {
      config,
      key,
      layers,
      rawBucketName: this.dataStores.rawBucket.bucketName,
      processedBucketName: this.dataStores.processedBucket.bucketName,
      idempotencyTable: this.dataStores.idempotencyTable,
      activeAccountsQueue: this.discovery.activeAccounts.queue,
      invocationDlq,
    });
    this.analysis = new CaseAnalysis(this, 'CaseAnalysis', {
      config,
      key,
      layers,
      rawBucketName: this.dataStores.rawBucket.bucketName,
      processedBucketName: this.dataStores.processedBucket.bucketName,
      idempotencyTable: this.dataStores.idempotencyTable,
      summaryQueue: this.collection.summary.queue,
      failedCasesQueue: this.collection.summary.dlq,
    });

    const functions = [
      this.discovery.accountLookup,
      this.discovery.accountReader,
      this.collection.caseRetrieval,
      this.collection.caseAnnotation,
      this.analysis.startStepFunction,
      this.analysis.caseSummary,
      this.analysis.rcaAnalysis,
      this.analysis.lifecycleAnalysis,
      this.analysis.updateCaseMetadata,
      this.analysis.handleFailure,
      this.collection.caseCleanup,
    ];
    this.observability = new Observability(this, 'Observability', {
      config,
      key,
      functions,
      stateMachine: this.analysis.stateMachine,
      deadLetterQueues: [
        { label: 'ActiveAccounts', queue: this.discovery.activeAccounts.dlq },
        { label: 'Annotation', queue: this.collection.annotation.dlq },
        { label: 'FailedCases', queue: this.collection.summary.dlq },
        { label: 'Invocation', queue: invocationDlq },
      ],
    });

    this.memberRoleTrustedRoleArns = [this.collection.caseRetrieval.role.roleArn, this.collection.caseAnnotation.role.roleArn];

    const output = (name: string, value: string, description: string): CfnOutput =>
      new CfnOutput(this, name, { value, description });
    output('AccountListBucketName', this.dataStores.accountListBucket.bucketName, 'Account-list bucket');
    output('RawBucketName', this.dataStores.rawBucket.bucketName, 'Raw case bucket');
    output('ProcessedBucketName', this.dataStores.processedBucket.bucketName, 'Processed (enriched) case bucket');
    output('AccessLogsBucketName', this.dataStores.accessLogsBucket.bucketName, 'S3 server access log bucket');
    output('KmsKeyArn', key.keyArn, 'Customer-managed KMS key');
    output('SummaryQueueUrl', this.collection.summary.queue.queueUrl, 'Summary queue (Start Step Function input)');
    output('FailedCasesDlqUrl', this.collection.summary.dlq.queueUrl, 'Failed-cases DLQ (redrive to the summary queue)');
    output('StateMachineArn', this.analysis.stateMachine.stateMachineArn, 'CaseAnalysis state machine');
    output('AccountLookupFunctionName', this.discovery.accountLookup.function.functionName, 'Run this to start a run by hand');
    output('AlarmTopicArn', this.observability.topic.topicArn, 'SNS topic for alarms');
    output(
      'DashboardUrl',
      `https://${this.region}.console.aws.amazon.com/cloudwatch/home?region=${this.region}#dashboards:name=${names.dashboard}`,
      'CloudWatch dashboard',
    );
  }
}
