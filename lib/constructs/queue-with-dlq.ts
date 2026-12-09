import { Duration } from 'aws-cdk-lib';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { Names } from '../naming';

export interface QueueWithDlqProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  /** PascalCase queue purpose, for example `ActiveAccounts`. */
  readonly name: string;
  /** Timeout of the consuming function; the visibility timeout is six times this. */
  readonly consumerTimeout: Duration;
}

/** A KMS-encrypted, SSL-only queue with its own dead-letter queue. */
export class QueueWithDlq extends Construct {
  readonly queue: sqs.Queue;
  readonly dlq: sqs.Queue;

  constructor(scope: Construct, id: string, props: QueueWithDlqProps) {
    super(scope, id);
    const names = new Names(props.config);
    this.dlq = new sqs.Queue(this, 'Dlq', {
      queueName: names.dlqName(props.name),
      encryption: sqs.QueueEncryption.KMS,
      encryptionMasterKey: props.key,
      enforceSSL: true,
      retentionPeriod: Duration.days(14),
    });
    this.queue = new sqs.Queue(this, 'Queue', {
      queueName: names.queueName(props.name),
      encryption: sqs.QueueEncryption.KMS,
      encryptionMasterKey: props.key,
      enforceSSL: true,
      visibilityTimeout: Duration.seconds(props.consumerTimeout.toSeconds() * 6),
      retentionPeriod: Duration.days(4),
      deadLetterQueue: { queue: this.dlq, maxReceiveCount: props.config.dlqMaxReceiveCount },
    });
  }
}
