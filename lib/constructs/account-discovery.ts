import { Duration } from 'aws-cdk-lib';
import * as events from 'aws-cdk-lib/aws-events';
import * as eventsTargets from 'aws-cdk-lib/aws-events-targets';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { suppress } from '../nag';
import { CaseInsightsFunction, CaseInsightsLayers } from './python-function';
import { QueueWithDlq } from './queue-with-dlq';
import { LambdaSchedule } from './lambda-schedule';

export interface AccountDiscoveryProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly layers: CaseInsightsLayers;
  readonly accountListBucketName: string;
  /** Receives scheduler and EventBridge invocations that could not be delivered. */
  readonly invocationDlq: sqs.IQueue;
}

/**
 * Stage 1-2: the scheduled Account Lookup writes the active member accounts to S3, and the S3
 * event triggers Account Reader, which fans out one message per account.
 */
export class AccountDiscovery extends Construct {
  readonly accountLookup: CaseInsightsFunction;
  readonly accountReader: CaseInsightsFunction;
  readonly activeAccounts: QueueWithDlq;
  /** Timeout of the consumer of the active-accounts queue (Case Retrieval). */
  static readonly RETRIEVAL_TIMEOUT = Duration.minutes(5);

  constructor(scope: Construct, id: string, props: AccountDiscoveryProps) {
    super(scope, id);
    const { config, key, layers } = props;

    this.activeAccounts = new QueueWithDlq(this, 'ActiveAccounts', {
      config,
      key,
      name: 'ActiveAccounts',
      consumerTimeout: AccountDiscovery.RETRIEVAL_TIMEOUT,
    });

    this.accountLookup = new CaseInsightsFunction(this, 'AccountLookup', {
      config,
      key,
      layers,
      name: 'AccountLookup',
      codeDir: 'account_lookup',
      service: 'account-lookup',
      description: 'Lists ACTIVE member accounts in the Organization and writes them to the account-list bucket',
      timeout: Duration.minutes(2),
      environment: {
        ACCOUNT_LIST_BUCKET: props.accountListBucketName,
        MANAGEMENT_ACCOUNT_ID: config.managementAccountId,
      },
    });
    this.accountLookup.role.addToPolicy(
      new iam.PolicyStatement({ sid: 'ListOrganizationAccounts', actions: ['organizations:ListAccounts'], resources: ['*'] }),
    );
    suppress(this.accountLookup.role, [
      {
        id: 'AwsSolutions-IAM5',
        reason: 'organizations:ListAccounts does not support resource-level permissions and requires Resource "*".',
        appliesTo: ['Resource::*'],
      },
    ]);
    this.accountLookup.allowWrite(props.accountListBucketName, 'runs/*');

    new LambdaSchedule(this, 'AccountLookupSchedule', {
      scheduleName: `CaseInsights-AccountLookup-${config.uniqueId}`,
      description: 'Daily Case Insights run: account lookup',
      expression: config.schedules.accountLookup,
      key,
      target: this.accountLookup.function,
      deadLetterQueue: props.invocationDlq,
    });

    this.accountReader = new CaseInsightsFunction(this, 'AccountReader', {
      config,
      key,
      layers,
      name: 'AccountReader',
      codeDir: 'account_reader',
      service: 'account-reader',
      description: 'Sends one active-accounts message per account in a new account list',
      timeout: Duration.minutes(1),
      environment: { ACTIVE_ACCOUNTS_QUEUE_URL: this.activeAccounts.queue.queueUrl },
    });
    this.accountReader.allowRead(props.accountListBucketName, 'runs/*');
    this.activeAccounts.queue.grantSendMessages(this.accountReader.role);

    new events.Rule(this, 'AccountListCreated', {
      ruleName: `CaseInsights-AccountListCreated-${config.uniqueId}`,
      description: 'Triggers Account Reader when a new account list is written',
      eventPattern: {
        source: ['aws.s3'],
        detailType: ['Object Created'],
        detail: {
          bucket: { name: [props.accountListBucketName] },
          object: { key: [{ prefix: 'runs/' }] },
        },
      },
      targets: [
        new eventsTargets.LambdaFunction(this.accountReader.function, {
          deadLetterQueue: props.invocationDlq,
          retryAttempts: 4,
          maxEventAge: Duration.hours(2),
        }),
      ],
    });
  }
}
